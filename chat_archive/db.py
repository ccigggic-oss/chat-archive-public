"""SQLite storage and CJK-aware FTS5 full-text search for chat archives."""

from __future__ import annotations

import calendar
import json
import re
import sqlite3
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta
from math import ceil
from pathlib import Path
from typing import Any, Iterable

from .message_context import attach_context

_CJK_RE = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af])")
_WHITESPACE_RE = re.compile(r"\s+")
_FTS_STRIP_RE = re.compile(r'["\'*():^~]')


def tokenize_cjk(text: str | None) -> str:
    """Insert spaces around CJK characters so SQLite FTS5 unicode61 indexes every CJK char."""
    if not text:
        return ""
    spaced = _CJK_RE.sub(r" \1 ", text)
    return _WHITESPACE_RE.sub(" ", spaced).strip()


def build_fts_query(query: str) -> str:
    """Build a safe FTS5 MATCH expression supporting Chinese phrases and ASCII terms."""
    cleaned = _FTS_STRIP_RE.sub(" ", query or "").strip()
    if not cleaned:
        return ""
    parts: list[str] = []
    for raw_term in cleaned.split():
        if _CJK_RE.search(raw_term):
            tokenized = tokenize_cjk(raw_term)
            if tokenized:
                parts.append(f'"{tokenized}"')
        else:
            parts.append(f'"{raw_term}"*')
    return " AND ".join(parts)


def now_iso() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse_timestamp(value: str | int | float | None) -> tuple[str, int]:
    """Normalize various timestamp strings into ('YYYY-MM-DD HH:MM:SS', epoch_seconds)."""
    if value is None or value == "":
        return ("", 0)

    if isinstance(value, (int, float)):
        ts = int(value / 1000) if value > 10_000_000_000 else int(value)
        dt = datetime.fromtimestamp(ts)
        return (dt.strftime("%Y-%m-%d %H:%M:%S"), ts)

    s = str(value).strip()
    if s.isdigit():
        num = int(s)
        ts = int(num / 1000) if num > 10_000_000_000 else num
        dt = datetime.fromtimestamp(ts)
        return (dt.strftime("%Y-%m-%d %H:%M:%S"), ts)

    # ISO-8601 with Z or offset
    try:
        iso_s = s.replace("Z", "+00:00")
        dt = datetime.fromisoformat(iso_s)
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return (dt.strftime("%Y-%m-%d %H:%M:%S"), int(dt.timestamp()))
    except ValueError:
        pass

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            return (dt.strftime("%Y-%m-%d %H:%M:%S"), int(dt.timestamp()))
        except ValueError:
            continue

    return (s, 0)


# Kept in one place so search drill-down and media use the same criteria as
# the compact dashboard groups. Conversation flags are read live on every miss.
def _sender_noise(alias: str) -> str:
    return f"""({alias}.sender_type IN ('app','robot','bot')
        OR {alias}.sender_name LIKE '%机器人%' OR {alias}.sender_name LIKE '%通知%'
        OR lower({alias}.sender_name) IN ('httpclient','bot'))"""


HUMAN_CHAT_SQL = "COALESCE(c.is_bot_chat,0) <> 1 AND COALESCE(c.name,'') NOT LIKE '%通知群%'"
HUMAN_MESSAGES_SQL = f"NOT {_sender_noise('m')} AND {HUMAN_CHAT_SQL}"


def _visible_chat(alias: str) -> str:
    # The partial index contains only excluded chats. Missing chat metadata stays visible.
    return f"""NOT EXISTS (SELECT 1 FROM conversations c
        WHERE c.platform={alias}.platform AND c.conversation_id={alias}.conversation_id
        AND NOT ({HUMAN_CHAT_SQL}))"""


def _archive_day(alias: str) -> str:
    return f"CASE WHEN {alias}.created_ts > 0 THEN substr({alias}.created_at,1,10) ELSE '' END"


def _message_order_keys(alias: str) -> tuple[str, ...]:
    # Feishu's formatted creation time can stop at the minute. Normal messages
    # have a chat position; replies use a separate position within their thread.
    prefix = f"{alias}." if alias else ""
    pos = f"CAST(json_extract({prefix}raw_json, '$.message_position') AS INTEGER)"
    thread_pos = f"CAST(json_extract({prefix}raw_json, '$.thread_message_position') AS INTEGER)"
    precision = (
        f"CASE {prefix}platform WHEN 'feishu' THEN "
        f"COALESCE(CAST(json_extract({prefix}raw_json, '$.create_time_ms') AS INTEGER) % 1000, 0) "
        f"WHEN 'dingtalk' THEN COALESCE(CAST(json_extract({prefix}raw_json, '$.archive_same_second_order') AS INTEGER), 0) "
        "ELSE 0 END"
    )
    return (f"{prefix}created_ts", precision,
            f"CASE WHEN {prefix}platform='feishu' AND {pos} >= 0 THEN 0 ELSE 1 END",
            f"CASE WHEN {prefix}platform='feishu' THEN COALESCE(NULLIF({pos}, -3), {thread_pos}, 0) ELSE 0 END",
            f"{prefix}id")


def _message_order(alias: str, direction: str) -> str:
    return ", ".join(f"{key} {direction}" for key in _message_order_keys(alias))


def _dashboard_activity(days: dict, start: date, end: date) -> dict:
    daily, weekly, cumulative = [], [], []
    running = 0
    for offset in range((end - start).days + 1):
        day = start + timedelta(days=offset)
        key = day.isoformat()
        counts = days.get(key, {})
        fs, dt = counts.get("feishu", 0), counts.get("dingtalk", 0)
        total = fs + dt
        daily.append(dict(date=key, total=total, feishu=fs, dingtalk=dt))
        running += total
        cumulative.append(dict(date=key, total=running))
        if not weekly or day.weekday() == 0:
            monday = day.toordinal() - day.weekday()
            weekly.append(dict(week_start=date.fromordinal(monday).isoformat(),
                               week_end=date.fromordinal(min(date.max.toordinal(), monday + 6)).isoformat(),
                               total=0, feishu=0, dingtalk=0))
        weekly[-1]["total"] += total
        weekly[-1]["feishu"] += fs
        weekly[-1]["dingtalk"] += dt

    positive = sorted(d["total"] for d in daily if d["total"])
    thresholds = [positive[ceil(len(positive) * p) - 1] if positive else 0
                  for p in (.25, .5, .75, .9)]
    return dict(start_date=start.isoformat(), end_date=end.isoformat(), thresholds=thresholds,
                daily=daily, weekly=weekly, cumulative=cumulative)


def _delta_stats(current: int, previous: int, same_period: bool = False) -> dict[str, Any]:
    delta = current - previous
    pct = round((delta / previous) * 100, 1) if previous > 0 else None
    return dict(prev_total=previous, delta=delta, pct=pct, same_period=same_period)


def _prev_month(year: int, month: int) -> tuple[int, int]:
    return (year - 1, 12) if month == 1 else (year, month - 1)


def _dashboard_comparisons(days: dict, start: date, end: date, today: date) -> dict[str, Any]:
    by_ym: dict[tuple[int, int], dict[int, tuple[int, int]]] = defaultdict(dict)
    by_year: dict[int, dict[tuple[int, int], tuple[int, int]]] = defaultdict(dict)
    years_present: set[int] = set()
    for key, counts in days.items():
        y, m, d = int(key[:4]), int(key[5:7]), int(key[8:10])
        fs, dt = counts.get("feishu", 0), counts.get("dingtalk", 0)
        by_ym[(y, m)][d] = (fs, dt)
        by_year[y][(m, d)] = (fs, dt)
        years_present.add(y)

    def month_sum(y: int, m: int, max_day: int | None = None) -> tuple[int, int, int, int]:
        fs = dt = active = 0
        for d, (c_fs, c_dt) in by_ym.get((y, m), {}).items():
            if max_day is not None and d > max_day:
                continue
            fs += c_fs
            dt += c_dt
            if c_fs + c_dt > 0:
                active += 1
        return fs + dt, fs, dt, active

    def year_sum(y: int, max_md: tuple[int, int] | None = None) -> tuple[int, int, int, int]:
        fs = dt = active = 0
        for md, (c_fs, c_dt) in by_year.get(y, {}).items():
            if max_md is not None and md > max_md:
                continue
            fs += c_fs
            dt += c_dt
            if c_fs + c_dt > 0:
                active += 1
        return fs + dt, fs, dt, active

    def build_month(y: int, m: int) -> dict[str, Any]:
        last_dom = calendar.monthrange(y, m)[1]
        is_partial = y == today.year and m == today.month and today.day < last_dom
        cutoff = today.day if is_partial else last_dom
        total, fs, dt, active = month_sum(y, m, cutoff if is_partial else None)
        py, pm = _prev_month(y, m)
        prev_m_last = calendar.monthrange(py, pm)[1]
        prev_m_total = month_sum(py, pm, min(cutoff, prev_m_last) if is_partial else None)[0]
        prev_y_last = calendar.monthrange(y - 1, m)[1]
        prev_y_total = month_sum(y - 1, m, min(cutoff, prev_y_last) if is_partial else None)[0]
        prev_y_full = month_sum(y - 1, m)[0]
        end_day = date(y, m, cutoff).isoformat()
        return {
            "month": f"{y:04d}-{m:02d}",
            "start_date": f"{y:04d}-{m:02d}-01",
            "end_date": end_day,
            "total": total,
            "feishu": fs,
            "dingtalk": dt,
            "active_days": active,
            "daily_avg": round(total / max(1, cutoff), 1),
            "is_partial": is_partial,
            "cutoff_day": cutoff,
            "mom": _delta_stats(total, prev_m_total, same_period=is_partial),
            "yoy": {**_delta_stats(total, prev_y_total, same_period=is_partial), "prev_full_total": prev_y_full},
        }

    eff_end = min(end, today) if end > today and start <= today else end
    monthly: list[dict[str, Any]] = []
    cy, cm = start.year, start.month
    while (cy, cm) <= (eff_end.year, eff_end.month):
        monthly.append(build_month(cy, cm))
        cy, cm = (cy + 1, 1) if cm == 12 else (cy, cm + 1)

    yearly: list[dict[str, Any]] = []
    if years_present:
        first_year = min(years_present)
        last_year = max(max(years_present), today.year)
        for y in range(first_year, last_year + 1):
            is_partial = y == today.year and (today.month, today.day) < (12, 31)
            cutoff_md = (today.month, today.day) if is_partial else (12, 31)
            total, fs, dt, active = year_sum(y, cutoff_md if is_partial else None)
            prev_same_md = (
                (cutoff_md[0], min(cutoff_md[1], calendar.monthrange(y - 1, cutoff_md[0])[1]))
                if is_partial else None
            )
            prev_same = year_sum(y - 1, prev_same_md)[0]
            prev_full = year_sum(y - 1)[0]
            elapsed_days = (today - date(y, 1, 1)).days + 1 if is_partial else (366 if calendar.isleap(y) else 365)
            elapsed_months = max(1.0, elapsed_days / 30.4375) if is_partial else 12.0
            yearly.append({
                "year": f"{y:04d}",
                "start_date": f"{y:04d}-01-01",
                "end_date": today.isoformat() if is_partial else f"{y:04d}-12-31",
                "total": total,
                "feishu": fs,
                "dingtalk": dt,
                "active_days": active,
                "daily_avg": round(total / max(1, elapsed_days), 1),
                "monthly_avg": round(total / elapsed_months, 1),
                "is_partial": is_partial,
                "as_of": today.isoformat() if is_partial else f"{y:04d}-12-31",
                "months": [month_sum(y, m)[0] for m in range(1, 13)],
                "yoy": {**_delta_stats(total, prev_same, same_period=is_partial), "prev_full_total": prev_full},
            })

    cur_month = build_month(today.year, today.month)
    lfm_y, lfm_m = _prev_month(today.year, today.month)
    last_full_month = build_month(lfm_y, lfm_m)
    cur_year = next((item for item in yearly if item["year"] == f"{today.year:04d}"), None)
    return {
        "as_of": today.isoformat(),
        "summary": {
            "current_month": cur_month,
            "last_full_month": last_full_month,
            "current_year": cur_year,
        },
        "monthly": monthly,
        "yearly": yearly,
    }


def _dashboard_streaks(days: dict, today: date) -> tuple[int, int]:
    longest = current = run = 0
    previous = None
    for key in sorted(days):
        day = date.fromisoformat(key)
        run = run + 1 if previous and (day - previous).days == 1 else 1
        longest = max(longest, run)
        if (today - day).days in (0, 1):
            current = run
        previous = day
    return longest, current


SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA busy_timeout = 30000;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS feishu_thread_checks (
    conversation_id TEXT, thread_id TEXT PRIMARY KEY, checked_ids INTEGER, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS history_forward_checks (
    conversation_id TEXT, until TEXT, checked_ids INTEGER NOT NULL, missing_ids INTEGER NOT NULL,
    updated_at TEXT, PRIMARY KEY(conversation_id, until)
);
CREATE TABLE IF NOT EXISTS history_coverage (
    platform TEXT, conversation_id TEXT, since TEXT, until TEXT, cursor TEXT NOT NULL,
    status TEXT NOT NULL, detail TEXT, updated_at TEXT,
    PRIMARY KEY(platform, conversation_id, since, until)
);
CREATE TABLE IF NOT EXISTS chat_labels (
    platform TEXT, label_id TEXT, name TEXT NOT NULL, PRIMARY KEY(platform,label_id)
);
CREATE TABLE IF NOT EXISTS chat_label_members (
    platform TEXT, label_id TEXT, conversation_id TEXT,
    PRIMARY KEY(platform,label_id,conversation_id)
);
CREATE TABLE IF NOT EXISTS conversations (
    platform TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    name TEXT NOT NULL DEFAULT '',
    chat_type TEXT NOT NULL DEFAULT 'unknown',
    is_bot_chat INTEGER NOT NULL DEFAULT 0,
    external INTEGER NOT NULL DEFAULT 0,
    description TEXT NOT NULL DEFAULT '',
    avatar TEXT NOT NULL DEFAULT '',
    app_link TEXT NOT NULL DEFAULT '',
    last_message_at TEXT NOT NULL DEFAULT '',
    last_message_ts INTEGER NOT NULL DEFAULT 0,
    last_message_preview TEXT NOT NULL DEFAULT '',
    last_synced_at TEXT NOT NULL DEFAULT '',
    message_count INTEGER NOT NULL DEFAULT 0,
    raw_json TEXT NOT NULL DEFAULT '{}',
    updated_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (platform, conversation_id)
);

CREATE INDEX IF NOT EXISTS idx_conversations_last_ts
    ON conversations (last_message_ts DESC, name ASC);

CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    sender_id TEXT NOT NULL DEFAULT '',
    sender_name TEXT NOT NULL DEFAULT '',
    sender_type TEXT NOT NULL DEFAULT '',
    msg_type TEXT NOT NULL DEFAULT 'text',
    content TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT '',
    created_ts INTEGER NOT NULL DEFAULT 0,
    reply_to_id TEXT NOT NULL DEFAULT '',
    thread_id TEXT NOT NULL DEFAULT '',
    app_link TEXT NOT NULL DEFAULT '',
    deleted INTEGER NOT NULL DEFAULT 0,
    updated INTEGER NOT NULL DEFAULT 0,
    raw_json TEXT NOT NULL DEFAULT '{}',
    synced_at TEXT NOT NULL DEFAULT '',
    UNIQUE (platform, message_id)
);

CREATE INDEX IF NOT EXISTS idx_messages_conv_ts
    ON messages (platform, conversation_id, created_ts ASC, id ASC);

CREATE INDEX IF NOT EXISTS idx_messages_created_ts
    ON messages (created_ts DESC);

CREATE INDEX IF NOT EXISTS idx_messages_plat_created
    ON messages (platform, created_ts, created_at);

CREATE INDEX IF NOT EXISTS idx_messages_sender
    ON messages (sender_name);

CREATE INDEX IF NOT EXISTS idx_feishu_sender_id
    ON messages (sender_id, id DESC) WHERE platform='feishu';

CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
    content_tokens,
    sender_tokens,
    conv_tokens,
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS sync_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at TEXT NOT NULL,
    finished_at TEXT NOT NULL DEFAULT '',
    platform TEXT NOT NULL,
    mode TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'running',
    conversations_scanned INTEGER NOT NULL DEFAULT 0,
    messages_fetched INTEGER NOT NULL DEFAULT 0,
    messages_inserted INTEGER NOT NULL DEFAULT 0,
    errors_json TEXT NOT NULL DEFAULT '[]'
);

CREATE TABLE IF NOT EXISTS attachments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    platform TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    message_id TEXT NOT NULL,
    resource_key TEXT NOT NULL,
    resource_type TEXT NOT NULL DEFAULT 'file',
    kind TEXT NOT NULL DEFAULT 'file',
    file_name TEXT NOT NULL DEFAULT '',
    mime_type TEXT NOT NULL DEFAULT '',
    local_path TEXT NOT NULL DEFAULT '',
    size_bytes INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    error TEXT NOT NULL DEFAULT '',
    downloaded_at TEXT NOT NULL DEFAULT '',
    UNIQUE (platform, message_id, resource_key)
);

CREATE INDEX IF NOT EXISTS idx_attachments_msg
    ON attachments (platform, message_id);

CREATE INDEX IF NOT EXISTS idx_attachments_conv
    ON attachments (platform, conversation_id, status);

CREATE INDEX IF NOT EXISTS idx_attachment_local_resource
    ON attachments(platform, resource_key, resource_type) WHERE status='downloaded';

CREATE INDEX IF NOT EXISTS idx_attachments_status
    ON attachments (status, platform);
"""


SCHEMA_SQL += f"""
CREATE INDEX IF NOT EXISTS idx_dashboard_excluded_chats
    ON conversations(platform, conversation_id) WHERE NOT ({HUMAN_CHAT_SQL.replace("c.", "")});
CREATE INDEX IF NOT EXISTS idx_dashboard_human_message
    ON messages(platform, message_id, conversation_id) WHERE NOT {_sender_noise("messages")};
CREATE INDEX IF NOT EXISTS idx_dashboard_human_time
    ON messages(platform, created_at, conversation_id) WHERE created_ts > 0 AND NOT {_sender_noise("messages")};
CREATE INDEX IF NOT EXISTS idx_media_message_totals
    ON attachments(platform, message_id, kind, status, size_bytes);
CREATE INDEX IF NOT EXISTS idx_dashboard_media
    ON attachments(platform, kind, status, size_bytes, message_id);
CREATE INDEX IF NOT EXISTS idx_messages_sender_id
    ON messages(platform, sender_id, created_ts);
CREATE TABLE IF NOT EXISTS contact_links (
    platform TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    contact_key TEXT NOT NULL,
    PRIMARY KEY(platform, sender_id)
);
CREATE TABLE IF NOT EXISTS contact_notes (
    contact_key TEXT PRIMARY KEY,
    display_name TEXT NOT NULL DEFAULT '',
    role TEXT NOT NULL DEFAULT '',
    org TEXT NOT NULL DEFAULT '',
    tags TEXT NOT NULL DEFAULT '',
    note TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL DEFAULT ''
);
CREATE TABLE IF NOT EXISTS contact_analyses (
    contact_key TEXT NOT NULL,
    range_key TEXT NOT NULL,
    scope TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    sample_count INTEGER NOT NULL DEFAULT 0,
    result_json TEXT NOT NULL DEFAULT '{{}}',
    created_at TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (contact_key, range_key, scope)
);
CREATE TABLE IF NOT EXISTS attachment_texts (
    attachment_id INTEGER PRIMARY KEY,
    status TEXT NOT NULL,
    engine TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    chars INTEGER NOT NULL DEFAULT 0,
    error TEXT NOT NULL DEFAULT '',
    extracted_at TEXT NOT NULL DEFAULT ''
);
CREATE VIRTUAL TABLE IF NOT EXISTS attachment_fts USING fts5(
    text_tokens,
    name_tokens,
    tokenize='unicode61'
);
"""


# Message bodies and raw payloads span hundreds of MB. Aggregate only the
# platform/days changed by an importer, including importers outside this process.
_DASHBOARD_SCHEMA = f"""
CREATE INDEX IF NOT EXISTS idx_dashboard_day
    ON messages(platform, CASE WHEN created_ts > 0 THEN substr(created_at,1,10) ELSE '' END);
CREATE TABLE IF NOT EXISTS dashboard_dirty_days (
    platform TEXT, day TEXT, PRIMARY KEY(platform, day)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS dashboard_message_groups (
    platform TEXT, day TEXT, conversation_id TEXT, sender_name TEXT, sender_noise INTEGER,
    n INTEGER NOT NULL, last_at TEXT NOT NULL,
    PRIMARY KEY(platform, day, conversation_id, sender_name, sender_noise)
) WITHOUT ROWID;
CREATE TRIGGER IF NOT EXISTS dashboard_insert AFTER INSERT ON messages BEGIN
    INSERT OR IGNORE INTO dashboard_dirty_days VALUES (NEW.platform, {_archive_day('NEW')});
END;
CREATE TRIGGER IF NOT EXISTS dashboard_delete AFTER DELETE ON messages BEGIN
    INSERT OR IGNORE INTO dashboard_dirty_days VALUES (OLD.platform, {_archive_day('OLD')});
END;
CREATE TRIGGER IF NOT EXISTS dashboard_update AFTER UPDATE OF
    platform, conversation_id, sender_name, sender_type, created_ts, created_at ON messages
WHEN (OLD.platform, OLD.conversation_id, OLD.sender_name, OLD.sender_type, OLD.created_ts, OLD.created_at)
  <> (NEW.platform, NEW.conversation_id, NEW.sender_name, NEW.sender_type, NEW.created_ts, NEW.created_at)
BEGIN
    INSERT OR IGNORE INTO dashboard_dirty_days VALUES (OLD.platform, {_archive_day('OLD')});
    INSERT OR IGNORE INTO dashboard_dirty_days VALUES (NEW.platform, {_archive_day('NEW')});
END;
"""


# Keep sender-filtered media totals by chat so chat renames and bot flags apply immediately.
_HUMAN_MEDIA_SCHEMA = """
CREATE TABLE IF NOT EXISTS dashboard_human_media (
    platform TEXT, conversation_id TEXT, kind TEXT, total INTEGER, downloaded INTEGER,
    pending INTEGER, size_bytes INTEGER, PRIMARY KEY(platform, conversation_id, kind)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS dashboard_dirty_media (platform TEXT PRIMARY KEY) WITHOUT ROWID;
INSERT OR IGNORE INTO dashboard_dirty_media SELECT DISTINCT platform FROM attachments;
"""


def _media_triggers() -> str:
    triggers = []
    for table, fields in (("attachments", "platform,message_id,kind,status,size_bytes"),
                          ("messages", "platform,message_id,conversation_id,sender_name,sender_type")):
        for action, refs in (("INSERT", ["NEW"]), ("DELETE", ["OLD"]), ("UPDATE", ["OLD", "NEW"])):
            change = ""
            event = action
            if action == "UPDATE":
                event += " OF " + fields
                change = "WHEN " + " OR ".join(f"OLD.{col} IS NOT NEW.{col}" for col in fields.split(","))
            statements = []
            for ref in refs:
                condition = "1"
                if table == "messages":
                    condition = (f"EXISTS (SELECT 1 FROM attachments WHERE platform={ref}.platform"
                                 f" AND message_id={ref}.message_id)")
                statements.append(f"""INSERT INTO dashboard_dirty_media SELECT {ref}.platform
                                     WHERE {condition} ON CONFLICT DO NOTHING;""")
            triggers.append(f"""CREATE TRIGGER IF NOT EXISTS dashboard_media_{table}_{action}
                               AFTER {event} ON {table} {change} BEGIN {' '.join(statements)} END;""")
    return "\n".join(triggers)


_DASHBOARD_GROUP_SELECT = f"""
    INSERT OR REPLACE INTO dashboard_message_groups
        (platform, day, conversation_id, sender_name, sender_noise, n, last_at)
    SELECT m.platform, {_archive_day('m')}, m.conversation_id, m.sender_name,
           {_sender_noise('m')}, count(*), max(m.created_at)
    FROM messages m
"""
_DASHBOARD_GROUP_BY = " GROUP BY 1, 2, 3, 4, 5"


SCHEMA_SQL += f"""
CREATE INDEX IF NOT EXISTS idx_messages_source_order
    ON messages(platform, conversation_id, {_message_order('', 'ASC')});
"""


class ArchiveDB:
    def __init__(self, db_path: str | Path, *, initialize: bool = True) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(self.db_path), timeout=30.0, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        if initialize:
            self.init_schema()
        else:
            self.conn.execute("PRAGMA foreign_keys = ON")

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> "ArchiveDB":
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.close()

    def init_schema(self) -> None:
        self.conn.executescript(SCHEMA_SQL)
        if not self.conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='dashboard_message_groups'"
        ).fetchone():
            # One atomic migration, also safe if two servers open a legacy archive.
            self.conn.executescript(
                "BEGIN IMMEDIATE;" + _DASHBOARD_SCHEMA + _DASHBOARD_GROUP_SELECT
                + " NOT INDEXED" + _DASHBOARD_GROUP_BY + "; COMMIT;"
            )

        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE name='dashboard_human_media'").fetchone():
            self.conn.executescript("BEGIN IMMEDIATE;" + _HUMAN_MEDIA_SCHEMA + _media_triggers() + "COMMIT;")

    def _refresh_human_media(self) -> None:
        if not self.conn.execute("SELECT 1 FROM dashboard_dirty_media LIMIT 1").fetchone():
            return
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            for (platform,) in self.conn.execute("SELECT platform FROM dashboard_dirty_media").fetchall():
                self.conn.execute("DELETE FROM dashboard_human_media WHERE platform=?", (platform,))
                self.conn.execute(f"""
                    INSERT INTO dashboard_human_media
                    SELECT a.platform, m.conversation_id, a.kind, count(*), sum(a.status='downloaded'),
                           sum(a.status='pending'), sum(CASE WHEN a.status='downloaded' THEN a.size_bytes ELSE 0 END)
                    FROM attachments a INDEXED BY idx_media_message_totals
                    CROSS JOIN messages m INDEXED BY idx_dashboard_human_message
                        ON m.platform=a.platform AND m.message_id=a.message_id
                    WHERE a.platform=? AND NOT {_sender_noise('m')}
                    GROUP BY a.platform, m.conversation_id, a.kind
                """, (platform,))
            self.conn.execute("DELETE FROM dashboard_dirty_media")

    def _refresh_dashboard_groups(self) -> None:
        if not self.conn.execute("SELECT 1 FROM dashboard_dirty_days LIMIT 1").fetchone():
            return
        with self.conn:
            self.conn.execute("BEGIN IMMEDIATE")
            for platform, day in self.conn.execute("SELECT platform, day FROM dashboard_dirty_days").fetchall():
                self.conn.execute("DELETE FROM dashboard_message_groups WHERE platform=? AND day=?", (platform, day))
                self.conn.execute(
                    _DASHBOARD_GROUP_SELECT + " INDEXED BY idx_dashboard_day"
                    + f" WHERE m.platform=? AND {_archive_day('m')}=?" + _DASHBOARD_GROUP_BY,
                    (platform, day),
                )
            self.conn.execute("DELETE FROM dashboard_dirty_days")

    def upsert_conversation(self, conv: dict[str, Any]) -> None:
        now = now_iso()
        platform = str(conv["platform"])
        cid = str(conv["conversation_id"])
        name = str(conv.get("name") or cid)
        chat_type = str(conv.get("chat_type") or "unknown")
        is_bot = 1 if conv.get("is_bot_chat") else 0
        external = 1 if conv.get("external") else 0
        description = str(conv.get("description") or "")
        avatar = str(conv.get("avatar") or "")
        app_link = str(conv.get("app_link") or "")
        raw_json = json.dumps(conv.get("raw", conv), ensure_ascii=False)

        self.conn.execute(
            """
            INSERT INTO conversations (
                platform, conversation_id, name, chat_type, is_bot_chat,
                external, description, avatar, app_link, raw_json, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(platform, conversation_id) DO UPDATE SET
                name = CASE WHEN excluded.name != '' AND excluded.name != excluded.conversation_id
                            THEN excluded.name ELSE conversations.name END,
                chat_type = CASE WHEN excluded.chat_type != 'unknown'
                            THEN excluded.chat_type ELSE conversations.chat_type END,
                is_bot_chat = MAX(conversations.is_bot_chat, excluded.is_bot_chat),
                external = MAX(conversations.external, excluded.external),
                description = CASE WHEN excluded.description != ''
                            THEN excluded.description ELSE conversations.description END,
                avatar = CASE WHEN excluded.avatar != ''
                            THEN excluded.avatar ELSE conversations.avatar END,
                app_link = CASE WHEN excluded.app_link != ''
                            THEN excluded.app_link ELSE conversations.app_link END,
                raw_json = excluded.raw_json,
                updated_at = excluded.updated_at
            """,
            (
                platform,
                cid,
                name,
                chat_type,
                is_bot,
                external,
                description,
                avatar,
                app_link,
                raw_json,
                now,
            ),
        )
        self.conn.commit()

    def upsert_messages(
        self,
        messages: Iterable[dict[str, Any]],
        conversation_name_map: dict[tuple[str, str], str] | None = None,
    ) -> tuple[int, int]:
        """Insert or update messages and keep FTS5 index + conversation stats in sync.

        Returns (fetched_count, newly_inserted_count).
        """
        fetched = 0
        inserted = 0
        now = now_iso()
        touched_convs: set[tuple[str, str]] = set()
        name_cache = dict(conversation_name_map or {})

        cur = self.conn.cursor()
        for msg in messages:
            fetched += 1
            platform = str(msg["platform"])
            cid = str(msg["conversation_id"])
            mid = str(msg["message_id"])
            sender_id = str(msg.get("sender_id") or "")
            sender_name = str(msg.get("sender_name") or sender_id or "未知用户")
            sender_type = str(msg.get("sender_type") or "")
            msg_type = str(msg.get("msg_type") or "text")
            content = str(msg.get("content") or "")
            created_at, created_ts = parse_timestamp(msg.get("created_at"))
            reply_to_id = str(msg.get("reply_to_id") or "")
            thread_id = str(msg.get("thread_id") or "")
            app_link = str(msg.get("app_link") or "")
            deleted = 1 if msg.get("deleted") else 0
            updated = 1 if msg.get("updated") else 0
            raw = msg.get("raw", msg)

            if (platform, cid) not in name_cache:
                row = cur.execute(
                    "SELECT name FROM conversations WHERE platform=? AND conversation_id=?",
                    (platform, cid),
                ).fetchone()
                if row:
                    name_cache[(platform, cid)] = row["name"]
                else:
                    fallback_name = str(msg.get("conversation_name") or cid)
                    cur.execute(
                        """
                        INSERT OR IGNORE INTO conversations (
                            platform, conversation_id, name, chat_type, updated_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (
                            platform,
                            cid,
                            fallback_name,
                            str(msg.get("chat_type") or "unknown"),
                            now,
                        ),
                    )
                    name_cache[(platform, cid)] = fallback_name

            existing = cur.execute(
                "SELECT id, raw_json, reply_to_id FROM messages WHERE platform=? AND message_id=?",
                (platform, mid),
            ).fetchone()

            # Some sync endpoints omit reply and forward details on subsequent reads.
            if existing is not None:
                previous = json.loads(existing["raw_json"])
                raw = dict(raw)
                order_fields = ("create_time_ms", "message_position", "thread_message_position",
                                "archive_same_second_order")
                for field in order_fields:
                    if field not in raw and field in previous:
                        raw[field] = previous[field]
                if not deleted:
                    for field in ("quotedMessage", "forwarded", "forwardMessages", "reply_to", "reactions"):
                        if field not in raw and field in previous:
                            raw[field] = previous[field]
                    reply_to_id = reply_to_id or existing["reply_to_id"]
            if platform == "feishu" and raw.get("create_time_ms"):
                created_at, created_ts = parse_timestamp(raw["create_time_ms"])
            raw_json = json.dumps(raw, ensure_ascii=False)

            if existing is None:
                cur.execute(
                    """
                    INSERT INTO messages (
                        platform, conversation_id, message_id, sender_id, sender_name,
                        sender_type, msg_type, content, created_at, created_ts,
                        reply_to_id, thread_id, app_link, deleted, updated, raw_json, synced_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        platform,
                        cid,
                        mid,
                        sender_id,
                        sender_name,
                        sender_type,
                        msg_type,
                        content,
                        created_at,
                        created_ts,
                        reply_to_id,
                        thread_id,
                        app_link,
                        deleted,
                        updated,
                        raw_json,
                        now,
                    ),
                )
                rowid = cur.lastrowid
                inserted += 1
            else:
                rowid = int(existing["id"])
                cur.execute(
                    """
                    UPDATE messages SET
                        sender_id=?, sender_name=?, sender_type=?, msg_type=?,
                        content=?, created_at=?, created_ts=?, reply_to_id=?,
                        thread_id=?, app_link=?, deleted=?, updated=?, raw_json=?, synced_at=?
                    WHERE id=?
                    """,
                    (
                        sender_id,
                        sender_name,
                        sender_type,
                        msg_type,
                        content,
                        created_at,
                        created_ts,
                        reply_to_id,
                        thread_id,
                        app_link,
                        deleted,
                        updated,
                        raw_json,
                        now,
                        rowid,
                    ),
                )
                cur.execute("DELETE FROM messages_fts WHERE rowid=?", (rowid,))

            conv_name = name_cache.get((platform, cid), cid)
            cur.execute(
                """
                INSERT INTO messages_fts (rowid, content_tokens, sender_tokens, conv_tokens)
                VALUES (?, ?, ?, ?)
                """,
                (
                    rowid,
                    tokenize_cjk(content),
                    tokenize_cjk(sender_name),
                    tokenize_cjk(conv_name),
                ),
            )
            touched_convs.add((platform, cid))

        for platform, cid in touched_convs:
            self._refresh_conversation_stats(cur, platform, cid, now)

        self.conn.commit()
        return fetched, inserted

    def _refresh_conversation_stats(
        self, cur: sqlite3.Cursor, platform: str, cid: str, synced_at: str
    ) -> None:
        stats = cur.execute(
            """
            SELECT COUNT(*) AS cnt, MAX(created_ts) AS max_ts
            FROM messages
            WHERE platform=? AND conversation_id=?
            """,
            (platform, cid),
        ).fetchone()
        cnt = int(stats["cnt"] or 0)
        latest = cur.execute(
            f"""
            SELECT created_at, created_ts, sender_name, content
            FROM messages
            WHERE platform=? AND conversation_id=?
            ORDER BY {_message_order('messages', 'DESC')}
            LIMIT 1
            """,
            (platform, cid),
        ).fetchone()
        if latest:
            preview_body = " ".join((latest["content"] or "").split())[:120]
            preview = f"{latest['sender_name']}: {preview_body}" if preview_body else latest["sender_name"]
            cur.execute(
                """
                UPDATE conversations
                SET message_count=?, last_message_at=?, last_message_ts=?,
                    last_message_preview=?, last_synced_at=?, updated_at=?
                WHERE platform=? AND conversation_id=?
                """,
                (
                    cnt,
                    latest["created_at"],
                    int(latest["created_ts"] or 0),
                    preview,
                    synced_at,
                    synced_at,
                    platform,
                    cid,
                ),
            )
        else:
            cur.execute(
                """
                UPDATE conversations
                SET message_count=0, last_synced_at=?, updated_at=?
                WHERE platform=? AND conversation_id=?
                """,
                (synced_at, synced_at, platform, cid),
            )

    def mark_conversation_synced(self, platform: str, cid: str) -> None:
        now = now_iso()
        self.conn.execute(
            "UPDATE conversations SET last_synced_at=?, updated_at=? WHERE platform=? AND conversation_id=?",
            (now, now, platform, cid),
        )
        self.conn.commit()

    def get_conversation_last_ts(self, platform: str, cid: str) -> int:
        row = self.conn.execute(
            "SELECT last_message_ts FROM conversations WHERE platform=? AND conversation_id=?",
            (platform, cid),
        ).fetchone()
        return int(row["last_message_ts"] or 0) if row else 0

    def get_platform_last_ts(self, platform: str) -> int:
        row = self.conn.execute(
            "SELECT MAX(created_ts) AS max_ts FROM messages WHERE platform=?",
            (platform,),
        ).fetchone()
        return int(row["max_ts"] or 0) if row and row["max_ts"] else 0

    def start_sync_run(self, platform: str, mode: str) -> int:
        cur = self.conn.execute(
            "INSERT INTO sync_runs (started_at, platform, mode, status) VALUES (?, ?, ?, 'running')",
            (now_iso(), platform, mode),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def finish_sync_run(
        self,
        run_id: int,
        status: str,
        conversations_scanned: int,
        messages_fetched: int,
        messages_inserted: int,
        errors: list[str],
    ) -> None:
        self.conn.execute(
            """
            UPDATE sync_runs
            SET finished_at=?, status=?, conversations_scanned=?,
                messages_fetched=?, messages_inserted=?, errors_json=?
            WHERE id=?
            """,
            (
                now_iso(),
                status,
                conversations_scanned,
                messages_fetched,
                messages_inserted,
                json.dumps(errors, ensure_ascii=False),
                run_id,
            ),
        )
        self.conn.commit()

    def list_conversations(
        self,
        platform: str | None = None,
        chat_type: str | None = None,
        query: str | None = None,
        only_with_messages: bool = False,
        limit: int = 500,
        offset: int = 0,
        label: str = "",
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if platform and platform != "all":
            clauses.append("platform = ?")
            params.append(platform)
        if chat_type and chat_type != "all":
            clauses.append("chat_type = ?")
            params.append(chat_type)
        if query:
            clauses.append("""(name LIKE ? OR conversation_id LIKE ? OR last_message_preview LIKE ?
                OR EXISTS (SELECT 1 FROM chat_label_members lm JOIN chat_labels l USING(platform,label_id)
                    WHERE lm.platform=conversations.platform AND lm.conversation_id=conversations.conversation_id
                    AND l.name LIKE ?))""")
            like = f"%{query}%"
            params.extend([like, like, like, like])
        if label:
            clauses.append("""EXISTS (SELECT 1 FROM chat_label_members lm
                WHERE lm.platform=conversations.platform AND lm.conversation_id=conversations.conversation_id
                AND lm.platform || '/' || lm.label_id=?)""")
            params.append(label)
        if only_with_messages:
            clauses.append("message_count > 0")

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"""
            SELECT platform, conversation_id, name, chat_type, is_bot_chat,
                   external, description, avatar, app_link, last_message_at,
                   last_message_ts, last_message_preview, last_synced_at, message_count,
                   (SELECT status FROM history_coverage h WHERE h.platform=conversations.platform
                     AND h.conversation_id=conversations.conversation_id AND h.since='' AND h.until='') AS history_status,
                   (SELECT json_group_array(name) FROM (
                      SELECT l.name FROM chat_label_members lm JOIN chat_labels l USING(platform,label_id)
                      WHERE lm.platform=conversations.platform AND lm.conversation_id=conversations.conversation_id
                      ORDER BY l.name)) AS labels
            FROM conversations
            {where}
            ORDER BY last_message_ts DESC, message_count DESC, name ASC, platform, conversation_id
            LIMIT ? OFFSET ?
        """
        params.extend([limit, offset])
        rows = self.conn.execute(sql, params).fetchall()
        return [dict(r, labels=json.loads(r["labels"])) for r in rows]

    def get_conversation(self, platform: str, cid: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT platform, conversation_id, name, chat_type, is_bot_chat,
                   external, description, avatar, app_link, last_message_at,
                   last_message_ts, last_message_preview, last_synced_at, message_count,
                   (SELECT status FROM history_coverage h WHERE h.platform=conversations.platform
                     AND h.conversation_id=conversations.conversation_id AND h.since='' AND h.until='') AS history_status
            FROM conversations
            WHERE platform=? AND conversation_id=?
            """,
            (platform, cid),
        ).fetchone()
        return dict(row) if row else None

    def get_messages(
        self,
        platform: str,
        conversation_id: str,
        since: str | None = None,
        until: str | None = None,
        limit: int = 100,
        offset: int = 0,
        order: str = "asc",
        snapshot_id: int | None = None,
        around: str | None = None,
    ) -> dict[str, Any]:
        clauses = ["platform = ?", "conversation_id = ?"]
        params: list[Any] = [platform, conversation_id]

        if snapshot_id is not None:
            clauses.append("id <= ?")
            params.append(snapshot_id)
        if since:
            _, since_ts = parse_timestamp(since)
            if since_ts:
                clauses.append("created_ts >= ?")
                params.append(since_ts)
        if until:
            _, until_ts = parse_timestamp(until)
            if until_ts:
                clauses.append("created_ts <= ?")
                params.append(until_ts)

        where = " AND ".join(clauses)
        total = int(
            self.conn.execute(f"SELECT COUNT(*) FROM messages WHERE {where}", params).fetchone()[0]
        )

        direction = "DESC" if order.lower() == "desc" else "ASC"
        if around:
            keys = _message_order_keys("messages")
            columns = ", ".join(keys)
            target = self.conn.execute(f"SELECT {columns} FROM messages WHERE {where} AND message_id=?",
                                       [*params, around]).fetchone()
            if target is not None:
                cmp = ">" if direction == "DESC" else "<"
                marks = ", ".join("?" for _ in keys)
                ahead = self.conn.execute(f"SELECT COUNT(*) FROM messages WHERE {where} AND ({columns}) {cmp} ({marks})",
                                          [*params, *tuple(target)]).fetchone()[0]
                offset = ahead // max(limit, 1) * max(limit, 1)
        sql = f"""
            SELECT id, platform, conversation_id, message_id, sender_id, sender_name,
                   sender_type, msg_type, content, created_at, created_ts,
                   reply_to_id, thread_id, app_link, deleted, updated, raw_json
            FROM messages
            WHERE {where}
            ORDER BY {_message_order('messages', direction)}
            LIMIT ? OFFSET ?
        """
        rows = self.conn.execute(sql, [*params, limit, offset]).fetchall()
        items = [dict(r) for r in rows]
        attach_context(self.conn, items)
        self._attach_media_to_messages(items)
        return {"total": total, "offset": offset, "items": items}

    def search_messages(
        self,
        query: str,
        platform: str | None = None,
        conversation_id: str | None = None,
        sender: str | None = None,
        since: str | None = None,
        until: str | None = None,
        limit: int = 50,
        offset: int = 0,
        exclude_bots: bool = False,
        exact_sender: bool = False,
        snapshot_id: int | None = None,
        include_attachments: bool = True,
    ) -> dict[str, Any]:
        fts_expr = build_fts_query(query)
        clauses: list[str] = []
        params: list[Any] = []

        if snapshot_id is not None:
            clauses.append("m.id <= ?")
            params.append(snapshot_id)
        if platform and platform != "all":
            clauses.append("m.platform = ?")
            params.append(platform)
        if conversation_id:
            clauses.append("m.conversation_id = ?")
            params.append(conversation_id)
        if exclude_bots:
            clauses.append(HUMAN_MESSAGES_SQL)
        if sender:
            clauses.append("m.sender_name = ?" if exact_sender else "m.sender_name LIKE ?")
            params.append(sender if exact_sender else f"%{sender}%")
        if since:
            _, since_ts = parse_timestamp(since)
            if since_ts:
                clauses.append("m.created_ts >= ?")
                params.append(since_ts)
        if until:
            _, until_ts = parse_timestamp(until)
            if until_ts:
                clauses.append("m.created_ts <= ?")
                params.append(until_ts)

        cte_prefix = ""
        if fts_expr and include_attachments:
            cte_prefix = """
                WITH matched_ids(id) AS (
                    SELECT rowid FROM messages_fts WHERE messages_fts MATCH ?
                    UNION
                    SELECT m2.id
                    FROM attachment_fts af
                    JOIN attachments a ON a.id = af.rowid
                    JOIN messages m2 ON m2.platform = a.platform AND m2.message_id = a.message_id
                    WHERE attachment_fts MATCH ?
                )
            """
            from_clause = """
                FROM matched_ids h
                CROSS JOIN messages m ON m.id = h.id
                LEFT JOIN conversations c
                    ON c.platform = m.platform AND c.conversation_id = m.conversation_id
            """
            params.insert(0, fts_expr)
            params.insert(0, fts_expr)
        elif fts_expr:
            from_clause = """
                FROM messages_fts f
                CROSS JOIN messages m ON m.id = f.rowid
                LEFT JOIN conversations c
                    ON c.platform = m.platform AND c.conversation_id = m.conversation_id
            """
            clauses.insert(0, "messages_fts MATCH ?")
            params.insert(0, fts_expr)
        else:
            from_clause = """
                FROM messages m
                LEFT JOIN conversations c
                    ON c.platform = m.platform AND c.conversation_id = m.conversation_id
            """

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        total = int(self.conn.execute(f"{cte_prefix} SELECT COUNT(*) {from_clause} {where}", params).fetchone()[0])

        sql = f"""
            {cte_prefix}
            SELECT m.id, m.platform, m.conversation_id, m.message_id,
                   m.sender_id, m.sender_name, m.msg_type, m.content,
                   m.created_at, m.created_ts, m.app_link, m.deleted, m.reply_to_id, m.raw_json,
                   COALESCE(c.name, m.conversation_id) AS conversation_name,
                   COALESCE(c.chat_type, 'unknown') AS chat_type
            {from_clause}
            {where}
            ORDER BY {_message_order('m', 'DESC')}
            LIMIT ? OFFSET ?
        """
        rows = self.conn.execute(sql, [*params, limit, offset]).fetchall()
        items = [dict(r) for r in rows]
        attach_context(self.conn, items)
        self._attach_media_to_messages(items)
        for item in items:
            item["attachment_hits"] = []
        if fts_expr and include_attachments and items:
            self._attach_text_hits(items, query, fts_expr)
        return {"total": total, "items": items}

    def _attach_text_hits(self, items: list[dict[str, Any]], query: str, fts_expr: str) -> None:
        terms = [t.lower() for t in (query or "").split() if t.strip()]
        by_plat: dict[str, list[str]] = {}
        for item in items:
            by_plat.setdefault(str(item["platform"]), []).append(str(item["message_id"]))

        hit_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for plat, mids in by_plat.items():
            for start in range(0, len(mids), 400):
                chunk = mids[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = self.conn.execute(
                    f"""
                    SELECT a.id, a.platform, a.message_id, a.kind, a.file_name, a.local_path, t.text
                    FROM attachment_fts af
                    JOIN attachments a ON a.id = af.rowid
                    JOIN attachment_texts t ON t.attachment_id = a.id
                    WHERE attachment_fts MATCH ?
                      AND a.platform = ?
                      AND a.message_id IN ({placeholders})
                    ORDER BY a.id ASC
                    """,
                    [fts_expr, plat, *chunk],
                ).fetchall()
                for r in rows:
                    text = str(r["text"] or "")
                    snippet = self._build_text_snippet(text, terms)
                    hit_map.setdefault((str(r["platform"]), str(r["message_id"])), []).append({
                        "id": int(r["id"]),
                        "kind": str(r["kind"] or "file"),
                        "file_name": str(r["file_name"] or ""),
                        "local_path": str(r["local_path"] or ""),
                        "snippet": snippet,
                    })

        for item in items:
            key = (str(item["platform"]), str(item["message_id"]))
            if key in hit_map:
                item["attachment_hits"] = hit_map[key]

    @staticmethod
    def _build_text_snippet(text: str, terms: list[str]) -> str:
        if not text:
            return ""
        lower = text.lower()
        pos = -1
        for t in terms:
            idx = lower.find(t)
            if idx >= 0 and (pos < 0 or idx < pos):
                pos = idx
        if pos >= 0:
            s = max(0, pos - 50)
            e = min(len(text), pos + 90)
            chunk = _WHITESPACE_RE.sub(" ", text[s:e]).strip()
            prefix = "…" if s > 0 else ""
            suffix = "…" if e < len(text) else ""
            return f"{prefix}{chunk}{suffix}"
        chunk = _WHITESPACE_RE.sub(" ", text[:120]).strip()
        return f"{chunk}…" if len(text) > 120 else chunk

    def _attach_media_to_messages(self, items: list[dict[str, Any]]) -> None:
        if not items:
            return
        by_plat: dict[str, list[str]] = {}
        for item in items:
            item["attachments"] = []
            by_plat.setdefault(str(item["platform"]), []).append(str(item["message_id"]))

        att_map: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for plat, mids in by_plat.items():
            for start in range(0, len(mids), 400):
                chunk = mids[start : start + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = self.conn.execute(
                    f"""
                    SELECT id, platform, conversation_id, message_id, resource_key,
                           resource_type, kind, file_name, mime_type, local_path,
                           size_bytes, status, error, downloaded_at
                    FROM attachments
                    WHERE platform = ? AND message_id IN ({placeholders})
                    ORDER BY id ASC
                    """,
                    [plat, *chunk],
                ).fetchall()
                for r in rows:
                    d = dict(r)
                    att_map.setdefault((d["platform"], d["message_id"]), []).append(d)

        for item in items:
            key = (str(item["platform"]), str(item["message_id"]))
            if key in att_map:
                item["attachments"] = att_map[key]

    def upsert_attachments(self, attachments: Iterable[dict[str, Any]]) -> int:
        """Register discovered attachments idempotently. Returns count of newly inserted rows."""
        inserted = 0
        cur = self.conn.cursor()
        for att in attachments:
            platform = str(att["platform"])
            cid = str(att["conversation_id"])
            mid = str(att["message_id"])
            rkey = str(att["resource_key"])
            rtype = str(att.get("resource_type") or "file")
            kind = str(att.get("kind") or "file")
            fname = str(att.get("file_name") or "")

            existing = cur.execute(
                "SELECT id, file_name, kind FROM attachments WHERE platform=? AND message_id=? AND resource_key=?",
                (platform, mid, rkey),
            ).fetchone()
            if existing is None:
                cur.execute(
                    """
                    INSERT INTO attachments (
                        platform, conversation_id, message_id, resource_key,
                        resource_type, kind, file_name, status
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, 'pending')
                    """,
                    (platform, cid, mid, rkey, rtype, kind, fname),
                )
                inserted += 1
            else:
                new_fname = existing["file_name"] or fname
                new_kind = existing["kind"] if existing["kind"] != "file" else kind
                if new_fname != existing["file_name"] or new_kind != existing["kind"]:
                    cur.execute(
                        "UPDATE attachments SET file_name=?, kind=? WHERE id=?",
                        (new_fname, new_kind, existing["id"]),
                    )
        self.conn.commit()
        return inserted

    def list_messages_for_media_scan(
        self,
        platform: str | None = None,
        conversation_id: str | None = None,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = ["deleted = 0"]
        params: list[Any] = []
        if platform and platform != "all":
            clauses.append("platform = ?")
            params.append(platform)
        if conversation_id:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        where = f"WHERE {' AND '.join(clauses)}"
        rows = self.conn.execute(
            f"""
            SELECT platform, conversation_id, message_id, msg_type, content, raw_json, deleted
            FROM messages
            {where}
            ORDER BY created_ts DESC, id DESC
            """,
            params,
        ).fetchall()
        return [dict(r) for r in rows]

    def list_pending_attachments(
        self,
        platform: str | None = None,
        conversation_id: str | None = None,
        include_failed: bool = False,
        kinds: list[str] | None = None,
        limit: int | None = None,
    ) -> list[dict[str, Any]]:
        statuses = ["pending", "failed"] if include_failed else ["pending"]
        clauses = [f"status IN ({','.join('?' for _ in statuses)})"]
        params: list[Any] = list(statuses)
        if platform and platform != "all":
            clauses.append("platform = ?")
            params.append(platform)
        if conversation_id:
            clauses.append("conversation_id = ?")
            params.append(conversation_id)
        if kinds:
            clauses.append(f"kind IN ({','.join('?' for _ in kinds)})")
            params.extend(kinds)

        sql = f"""
            SELECT id, platform, conversation_id, message_id, resource_key,
                   resource_type, kind, file_name, mime_type, local_path,
                   size_bytes, status, error, downloaded_at
            FROM attachments
            WHERE {' AND '.join(clauses)}
            ORDER BY id ASC
        """
        if limit is not None and limit > 0:
            sql += " LIMIT ?"
            params.append(limit)
        rows = self.conn.execute(sql, params).fetchall()
        return [dict(r) for r in rows]

    def mark_attachment_downloaded(
        self,
        att_id: int,
        local_path: str,
        file_name: str,
        mime_type: str,
        kind: str,
        size_bytes: int,
    ) -> None:
        self.conn.execute(
            """
            UPDATE attachments
            SET local_path=?, file_name=?, mime_type=?, kind=?, size_bytes=?,
                status='downloaded', error='', downloaded_at=?
            WHERE id=?
            """,
            (local_path, file_name, mime_type, kind, size_bytes, now_iso(), att_id),
        )
        self.conn.commit()

    def mark_attachment_failed(self, att_id: int, error: str, status: str = "failed") -> None:
        self.conn.execute(
            "UPDATE attachments SET status=?, error=? WHERE id=? AND status != 'downloaded'",
            (status, (error or "")[:500], att_id),
        )
        self.conn.commit()

    def store_attachment_text(
        self,
        att_id: int,
        status: str,
        engine: str,
        text: str,
        error: str,
        file_name: str,
        *,
        commit: bool = True,
    ) -> None:
        now = now_iso()
        text_tokens = tokenize_cjk(text)
        name_tokens = tokenize_cjk(file_name)

        def _write() -> None:
            self.conn.execute(
                """
                INSERT OR REPLACE INTO attachment_texts
                    (attachment_id, status, engine, text, chars, error, extracted_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (att_id, status, engine, text, len(text), (error or "")[:500], now),
            )
            self.conn.execute("DELETE FROM attachment_fts WHERE rowid = ?", (att_id,))
            self.conn.execute(
                "INSERT INTO attachment_fts (rowid, text_tokens, name_tokens) VALUES (?, ?, ?)",
                (att_id, text_tokens, name_tokens),
            )

        if commit:
            with self.conn:
                _write()
        else:
            _write()

    def get_attachment_stats(self) -> dict[str, Any]:
        row = self.conn.execute(
            """
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN status = 'downloaded' THEN 1 ELSE 0 END) AS downloaded,
                SUM(CASE WHEN status = 'pending' THEN 1 ELSE 0 END) AS pending,
                SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END) AS failed,
                SUM(CASE WHEN status = 'skipped' THEN 1 ELSE 0 END) AS skipped,
                COALESCE(SUM(CASE WHEN status = 'downloaded' THEN size_bytes ELSE 0 END), 0) AS total_bytes
            FROM attachments
            """
        ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "downloaded": int(row["downloaded"] or 0),
            "pending": int(row["pending"] or 0),
            "failed": int(row["failed"] or 0),
            "skipped": int(row["skipped"] or 0),
            "total_bytes": int(row["total_bytes"] or 0),
        }

    def get_dashboard(self, platform: str = "all", range_key: str = "12m",
                      exclude_bots: bool = False, since: str = "", until: str = "",
                      include_hours: bool = True) -> dict[str, Any]:
        today = date.today()
        if platform not in ("all", "feishu", "dingtalk"):
            raise ValueError("Invalid platform")
        if range_key == "12m":
            start = today - timedelta(weeks=52, days=today.weekday())
            end = today
        elif range_key == "all":
            start = end = today  # Replaced by the filtered archive bounds in the read snapshot.
        elif range_key == "custom":
            if not all(re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", s) for s in (since, until)):
                raise ValueError("请选择完整的起止日期")
            start, end = date.fromisoformat(since), date.fromisoformat(until)
            if end < start:
                raise ValueError("结束日期不能早于开始日期")
            if (end - start).days > 36600:
                raise ValueError("单次分析的日期范围不能超过 36600 天")
        elif re.fullmatch(r"[0-9]{4}", range_key) and int(range_key) > 0:
            start, end = date(int(range_key), 1, 1), date(int(range_key), 12, 31)
        else:
            raise ValueError("Invalid dashboard range")

        # Hold one snapshot across all metrics while the sync worker writes.
        # Retry if an importer committed between refresh and acquiring the read snapshot.
        while True:
            self._refresh_dashboard_groups()
            if exclude_bots:
                self._refresh_human_media()
            with self.conn:
                self.conn.execute("BEGIN")
                if self.conn.execute("SELECT 1 FROM dashboard_dirty_days LIMIT 1").fetchone():
                    continue
                if exclude_bots and self.conn.execute("SELECT 1 FROM dashboard_dirty_media LIMIT 1").fetchone():
                    continue
                return self._dashboard_snapshot(platform, range_key, exclude_bots, today, start, end, include_hours)

    def _dashboard_snapshot(self, platform: str, range_key: str, exclude_bots: bool,
                            today: date, start: date, end: date, include_hours: bool) -> dict[str, Any]:
        platforms = ("feishu", "dingtalk") if platform == "all" else (platform,)
        placeholders = ",".join("?" for _ in platforms)
        conversations = {(r["platform"], r["conversation_id"]): dict(r) for r in self.conn.execute(
            "SELECT platform, conversation_id, name, chat_type, app_link, is_bot_chat FROM conversations"
        )}
        source = "FROM dashboard_message_groups g"
        where = f"WHERE g.platform IN ({placeholders})"
        if exclude_bots:
            where += f" AND g.sender_noise=0 AND {_visible_chat('g')}"
        years = [r[0] for r in self.conn.execute("""
            SELECT DISTINCT substr(day,1,4) FROM dashboard_message_groups
            WHERE day<>'' ORDER BY 1 DESC
        """)]
        days = defaultdict(dict)
        platform_totals = Counter()
        for day, plat, n in self.conn.execute(f"""
            SELECT day, g.platform, SUM(n) {source} {where} GROUP BY g.platform, day
        """, platforms):
            if day:
                days[day][plat] = n
            platform_totals[plat] += n

        if range_key == "all" and days:
            start = date.fromisoformat(min(days))
            end = date.fromisoformat(max(days))
        period = f"{source} {where} AND day BETWEEN ? AND ?"
        args = (*platforms, start.isoformat(), end.isoformat())
        ranked = self.conn.execute(f"""
            SELECT g.platform, g.conversation_id, SUM(n) AS total, MAX(last_at)
            {period} GROUP BY g.platform, g.conversation_id
            ORDER BY total DESC, g.platform, g.conversation_id
        """, args)
        senders = self.conn.execute(f"""
            SELECT sender_name, SUM(n) AS count {period}
            GROUP BY sender_name ORDER BY count DESC, sender_name LIMIT 5
        """, args)
        breakdown = {p: {"messages": 0, "conversations": 0} for p in ("feishu", "dingtalk")}
        by_type = Counter(group=0, p2p=0)
        conv_types = Counter(group=0, p2p=0)
        top = []
        for plat, cid, n, last_at in ranked:
            kind = conversations.get((plat, cid), {}).get("chat_type", "unknown")
            by_type[kind] += n
            conv_types[kind] += 1
            breakdown[plat]["messages"] += n
            breakdown[plat]["conversations"] += 1
            if len(top) < 6:
                c = conversations.get((plat, cid), {})
                top.append(dict(platform=plat, conversation_id=cid, name=c.get("name") or cid,
                                chat_type=kind, app_link=c.get("app_link", ""),
                                message_count=n, last_message_at=last_at))

        kinds = self._dashboard_media(platforms, exclude_bots)
        activity = _dashboard_activity(days, start, end)
        comparisons = _dashboard_comparisons(days, start, end, today)
        if include_hours:
            activity.update(self._dashboard_hours(platforms, exclude_bots, start, end))
        peak = max(activity["daily"], key=lambda d: d["total"])
        longest, current = _dashboard_streaks(days, today)
        return {
            "platform": platform, "range": range_key, "exclude_bots": exclude_bots,
            "available_years": years,
            "kpi": {
                "total_messages": platform_totals.total(), "feishu_messages": platform_totals["feishu"],
                "dingtalk_messages": platform_totals["dingtalk"], "peak_day_count": peak["total"],
                "peak_day_date": peak["date"] if peak["total"] else "",
                "media_bytes": sum(k["size_bytes"] for k in kinds),
                "media_downloaded": sum(k["downloaded"] for k in kinds),
                "media_total": sum(k["total"] for k in kinds),
                "longest_streak_days": longest, "current_streak_days": current,
                "active_days_total": len(days),
            },
            "platform_breakdown": {**breakdown, "by_chat_type": dict(by_type),
                                   "conversations_by_chat_type": dict(conv_types)},
            "attachments_by_kind": kinds, "top_conversations": top,
            "top_senders": [{"sender_name": s, "count": n} for s, n in senders],
            "activity": activity,
            "comparisons": comparisons,
        }

    def _dashboard_hours(self, platforms: tuple[str, ...], exclude_bots: bool,
                         start: date, end: date) -> dict[str, Any]:
        placeholders = ",".join("?" for _ in platforms)
        hours = [dict(hour=h, feishu=0, dingtalk=0, total=0) for h in range(24)]
        date_hours = defaultdict(dict)
        peak_hour = None
        join = ""
        human_filter = ""
        if exclude_bots:
            join = "INDEXED BY idx_dashboard_human_time"
            human_filter = f"AND NOT {_sender_noise('m')} AND {_visible_chat('m')}"
        for day, hour, fs, dt in self.conn.execute(f"""
            SELECT substr(m.created_at,1,10), CAST(substr(m.created_at,12,2) AS INTEGER),
                   sum(m.platform='feishu'), sum(m.platform='dingtalk')
            FROM messages m {join}
            WHERE m.platform IN ({placeholders}) AND m.created_ts>0
              AND m.created_at BETWEEN ? AND ? {human_filter} GROUP BY 1, 2 ORDER BY 1, 2
        """, (*platforms, start.isoformat(), end.isoformat() + " 23:59:59")):
            total = fs + dt
            date_hours[day][hour] = (fs, dt)
            hours[hour]["feishu"] += fs
            hours[hour]["dingtalk"] += dt
            hours[hour]["total"] += total
            if peak_hour is None or total > peak_hour["total"]:
                peak_hour = dict(date=day, hour=hour, total=total)
        return {"hourly": hours, "date_hours": date_hours, "peak_hour": peak_hour}

    def _dashboard_media(self, platforms: tuple[str, ...], exclude_bots: bool) -> list[dict[str, Any]]:
        platforms_sql = ",".join("?" for _ in platforms)
        if exclude_bots:
            rows = self.conn.execute(f"""
                SELECT kind, sum(total) AS total, sum(downloaded) AS downloaded,
                       sum(pending) AS pending, sum(size_bytes) AS size_bytes
                FROM dashboard_human_media a
                WHERE a.platform IN ({platforms_sql}) AND {_visible_chat('a')}
                GROUP BY kind ORDER BY kind
            """, platforms)
        else:
            rows = self.conn.execute(f"""
                SELECT kind, count(*) AS total, sum(status='downloaded') AS downloaded,
                       sum(status='pending') AS pending,
                       sum(CASE WHEN status='downloaded' THEN size_bytes ELSE 0 END) AS size_bytes
                FROM attachments INDEXED BY idx_dashboard_media
                WHERE platform IN ({platforms_sql}) GROUP BY kind ORDER BY kind
            """, platforms)
        return [dict(row) for row in rows]

    def get_stats(self) -> dict[str, Any]:
        by_platform: dict[str, dict[str, Any]] = {}
        for plat in ("feishu", "dingtalk"):
            c_row = self.conn.execute(
                "SELECT COUNT(*) AS chats, COALESCE(SUM(message_count), 0) AS msgs, MAX(last_message_at) AS latest FROM conversations WHERE platform=?",
                (plat,),
            ).fetchone()
            by_platform[plat] = {
                "conversations": int(c_row["chats"] or 0),
                "messages": int(c_row["msgs"] or 0),
                "latest_message_at": c_row["latest"] or "",
            }

        recent_runs = [
            dict(r)
            for r in self.conn.execute(
                """
                SELECT id, started_at, finished_at, platform, mode, status,
                       conversations_scanned, messages_fetched, messages_inserted, errors_json
                FROM sync_runs
                ORDER BY id DESC
                LIMIT 10
                """
            ).fetchall()
        ]
        for run in recent_runs:
            try:
                run["errors"] = json.loads(run.pop("errors_json") or "[]")
            except json.JSONDecodeError:
                run["errors"] = []

        total_chats = sum(v["conversations"] for v in by_platform.values())
        total_msgs = sum(v["messages"] for v in by_platform.values())
        return {
            "total_conversations": total_chats,
            "total_messages": total_msgs,
            "by_platform": by_platform,
            "attachments": self.get_attachment_stats(),
            "recent_runs": recent_runs,
        }
