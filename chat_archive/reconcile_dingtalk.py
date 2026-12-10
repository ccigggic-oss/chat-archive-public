"""Verify the cross-conversation message index in closed, overlapping calendar windows."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
import subprocess
import time

from .config import load_config
from .db import ArchiveDB
from . import sync_dingtalk as ding


def windows(end):
    # Include the entire epoch before the service launched, including accounts with no activity.
    start = datetime(1970, 1, 1)
    boundary = datetime(2014, 1, 1)
    while start < end:
        yield start, min(boundary, end)
        start = boundary
        boundary = (start.replace(day=28) + timedelta(days=4)).replace(day=1)


def reconcile_window(db, cfg, start, end, recheck=False):
    fmt = "%Y-%m-%d %H:%M:%S"
    first, last = start.strftime(fmt), end.strftime(fmt)
    state = db.conn.execute("SELECT cursor,status FROM dingtalk_windows WHERE start=? AND end=?",
                            (first, last)).fetchone()
    if state and state["status"] == "complete" and not recheck:
        return 0, 0
    cursor = (state["cursor"] if state and not recheck else "") or "0"
    fetched = inserted = 0
    def checkpoint(status):
        with db.conn:
            db.conn.execute("INSERT OR REPLACE INTO dingtalk_windows VALUES (?,?,?,?,CURRENT_TIMESTAMP)",
                            (first, last, cursor, status))
    checkpoint("running")
    seen = set()
    try:
        while True:
            seen.add(cursor)
            for attempt in range(5):
                try:
                    payload = ding._run_dws(
                        ["chat", "message", "list-all", "--start", first, "--end", last,
                         "--cursor", cursor, "--limit", "100", "--page-all", "--page-limit",
                         str(max(1, 8 // (2 ** attempt))), "--no-reactions", "--page-delay", "100"],
                        timeout=160, retries=0,
                    )
                    break
                except (RuntimeError, TimeoutError, subprocess.TimeoutExpired):
                    if attempt == 4:
                        raise
                    time.sleep(2 ** attempt)
            result = payload["result"]
            paging = payload["paging"]
            if result.get("friendlyHint") or result.get("retryable"):
                raise RuntimeError("DingTalk reported a restricted or incomplete search")
            for block in result["conversationMessagesList"]:
                cid = block["openConversationId"]
                title = block.get("title") or cid
                existing = db.get_conversation("dingtalk", cid)
                if not existing or existing["chat_type"] == "unknown":
                    db.upsert_conversation(ding.normalize_conversation(dict(block, messages=[], conversationName=title)))
                if not cfg.should_sync_conversation("dingtalk", cid, (existing or {}).get("name") or title):
                    continue
                fetched += len(block["messages"])
                missing = []
                for item in block["messages"]:
                    msg = ding.normalize_message(item, cid, title, block.get("singleChat"))
                    if not msg["message_id"] or msg["conversation_id"] != cid:
                        raise ValueError("Invalid message identity in DingTalk index")
                    if not db.conn.execute("SELECT 1 FROM messages WHERE platform='dingtalk' AND message_id=?",
                                           (msg["message_id"],)).fetchone():
                        missing.append(msg)
                if missing:
                    inserted += db.upsert_messages(missing)[1]
            if (paging.get("sourceExhausted") is True and result.get("hasMore") is False
                    and not paging.get("truncated")):
                cursor = ""
                checkpoint("complete")
                return fetched, inserted
            new = result.get("nextCursor")
            if result.get("hasMore") is not True or not new or new in seen:
                raise ValueError("DingTalk index did not return a usable continuation")
            cursor = new
            checkpoint("running")
    except Exception:
        db.conn.rollback()
        checkpoint("incomplete")
        raise


def reconcile(cfg, end, workers=3, progress=print, recheck=False):
    with ArchiveDB(cfg.db_path) as db:
        db.conn.execute("""CREATE TABLE IF NOT EXISTS dingtalk_windows (
            start TEXT, end TEXT, cursor TEXT, status TEXT, updated_at TEXT, PRIMARY KEY(start,end))""")
    def run(bounds):
        with ArchiveDB(cfg.db_path) as db:
            try:
                fetched, inserted = reconcile_window(db, cfg, *bounds, recheck=recheck)
                return fetched, inserted, True
            except Exception as exc:
                progress(f"DingTalk index {bounds[0]:%Y-%m}: {type(exc).__name__} {str(exc).splitlines()[0]}")
                return 0, 0, False
    with ThreadPoolExecutor(workers) as pool:
        results = list(pool.map(run, reversed(list(windows(end)))))
    return sum(r[0] for r in results), sum(r[1] for r in results), all(r[2] for r in results)


if __name__ == "__main__":
    import sys
    end = datetime.fromisoformat(sys.argv[1]) if len(sys.argv) > 1 else datetime.now().replace(microsecond=0)
    raise SystemExit(0 if reconcile(load_config(), end)[2] else 1)
