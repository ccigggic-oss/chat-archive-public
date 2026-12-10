"""Archive bounded batches and keep the exact provider cursor until exhaustion."""
from __future__ import annotations

import subprocess
import time
from datetime import datetime

from . import sync_dingtalk as ding, sync_feishu as lark


def history_batch(platform, cid, since, until, token, batch_size, delay, order="desc"):
    if platform == "feishu":
        args = ["im", "+chat-messages-list", "--as", "user", "--chat-id", cid,
                "--order", "desc", "--page-size", "50"]
        convert = lark._to_lark_iso
    else:
        args = ["chat", "+chat-messages", "--conversation-id", cid, "--limit", "100", "--no-reactions"]
        if since or until:
            args += ["--order", order]
        else:
            args += ["--direction", "older"]
        convert = ding._to_dws_time
    for flag, value in (("--start", since), ("--end", until)):
        if value:
            args += [flag, convert(value)]
    args += ["--page-all", "--page-limit", str(batch_size),
             "--page-delay", str(delay)]
    if token:
        args += ["--page-token", token]
    if platform == "feishu":
        payload = lark._run_lark(args, timeout=240)
        data = payload["data"]
        rows, more, cursor = data["messages"], data["has_more"], data.get("page_token")
        complete = payload["meta"]["pagination"]["complete"]
        messages = lark.normalize_history_messages(rows, cid)
    else:
        data = ding._run_dws(args, timeout=240, retries=0, allow_partial=True)
        rows, more, cursor = data["messages"], data["hasMore"], data.get("nextPageToken")
        complete = data.get("complete") is True and not data.get("failedCount")
        messages = [ding.normalize_message(r, cid) for r in rows]
    if any(not m["message_id"] or m["conversation_id"] != cid for m in messages):
        raise ValueError("Message is missing an ID or belongs to another conversation")
    if more is False and complete:
        return messages, "", True
    # Store returned rows even when the provider cannot give a safe next cursor.
    return messages, cursor if more is True else None, False


def backfill(db, platform, cid, since, until, batch_size, delay, on_batch):
    key = (platform, cid, since or "", until or "")
    row = db.conn.execute(
        "SELECT cursor, status FROM history_coverage WHERE platform=? AND conversation_id=? AND since=? AND until=?", key
    ).fetchone()
    token = row["cursor"] if row and row["status"] != "complete" else ""
    def save(status, cursor, detail=""):
        with db.conn:
            db.conn.execute(
                "INSERT OR REPLACE INTO history_coverage VALUES (?,?,?,?,?,?,?,CURRENT_TIMESTAMP)",
                (*key, cursor, status, detail),
            )
    save("running", token)
    seen = set()
    try:
        while True:
            seen.add(token)
            for attempt in range(5):
                try:
                    messages, cursor, done = history_batch(
                        platform, cid, since, until, token, max(1, min(batch_size, 12) // (2 ** attempt)), delay
                    )
                    break
                except (subprocess.TimeoutExpired, ding.DWSCLIError, lark.LarkCLIError):
                    if attempt == 4:
                        raise
                    time.sleep(2 ** attempt)
            # A failed checkpoint write only replays an idempotent batch.
            on_batch(messages)
            if done:
                save("complete", "")
                return
            if not cursor or cursor in seen:
                raise ValueError("Provider returned hasMore=true with a missing or repeated history cursor")
            token = cursor
            save("running", token)
    except Exception as exc:
        db.conn.rollback()
        save("incomplete", token, type(exc).__name__ + ": " + str(exc).splitlines()[0][:190])
        raise


def verify_dingtalk_ascending(db, cid, end, delay, store):
    """Independently read forward and compare every locally known ID inside the snapshot."""
    token = ""
    seen = set()
    db.conn.execute("CREATE TEMP TABLE IF NOT EXISTS verified_message_ids(id TEXT PRIMARY KEY)")
    with db.conn:
        db.conn.execute("DELETE FROM verified_message_ids")
    while True:
        seen.add(token)
        for attempt in range(4):
            try:
                messages, cursor, done = history_batch(
                    "dingtalk", cid, "1970-01-02", end, token, max(1, 8 // 2**attempt),
                    delay, order="asc",
                )
                break
            except (ding.DWSCLIError, subprocess.TimeoutExpired):
                if attempt == 3:
                    raise
                time.sleep(2**attempt)
        store(messages)
        with db.conn:
            db.conn.executemany("INSERT OR IGNORE INTO verified_message_ids VALUES (?)",
                                ((m["message_id"],) for m in messages))
        if done:
            break
        if not cursor or cursor in seen:
            raise ValueError("Forward pagination returned a missing or repeated cursor")
        token = cursor
    count = db.conn.execute("SELECT count(*) FROM verified_message_ids").fetchone()[0]
    end_ts = int(datetime.fromisoformat(end).timestamp())
    missing = db.conn.execute("""
        SELECT count(*) FROM messages m WHERE platform='dingtalk' AND conversation_id=? AND created_ts<?
        AND NOT EXISTS(SELECT 1 FROM verified_message_ids v WHERE v.id=m.message_id)
        """, (cid, end_ts)).fetchone()[0]
    with db.conn:
        db.conn.execute("""INSERT OR REPLACE INTO history_forward_checks VALUES(?,?,?,?,CURRENT_TIMESTAMP)""",
                        (cid, end, count, missing))
    if missing:
        raise ValueError(f"Forward source exhausted but did not include {missing} known messages")
    return count
