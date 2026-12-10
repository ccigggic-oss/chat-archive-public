"""Feishu (Lark) adapter powered by local `lark-cli` user session."""

from __future__ import annotations

import json
import logging
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import Any

logger = logging.getLogger(__name__)


class LarkCLIError(RuntimeError):
    """Raised when a lark-cli invocation fails."""


def _parse_json_stdout(stdout: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        raise LarkCLIError("lark-cli returned empty output")
    start_idx = text.find("{")
    if start_idx == -1:
        raise LarkCLIError(f"lark-cli output is not JSON: {text[:300]}")
    try:
        return json.loads(text[start_idx:])
    except json.JSONDecodeError as exc:
        raise LarkCLIError(f"Failed to parse lark-cli JSON: {exc}") from exc


def _run_lark(args: list[str], timeout: int = 120) -> dict[str, Any]:
    env = dict(os.environ)
    env["LARK_CLI_NO_PROXY_WARN"] = "1"
    proc = subprocess.run(
        ["lark-cli", *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )
    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "").strip()
        raise LarkCLIError(f"lark-cli {' '.join(args[:3])} failed (rc={proc.returncode}): {err_msg[:400]}")
    data = _parse_json_stdout(proc.stdout)
    if data.get("ok") is False:
        raise LarkCLIError(f"lark-cli returned ok=false: {json.dumps(data, ensure_ascii=False)[:400]}")
    # The CLI omits empty reactions. It also omits failed lookups, but reports
    # those on stderr. Only a successful lookup can clear an archived reaction.
    if (args[:2] in (["im", "+chat-messages-list"], ["im", "+threads-messages-list"])
            and "--no-reactions" not in args and "reactions_" not in (proc.stderr or "")):
        for message in data.get("data", {}).get("messages", []):
            if not message.get("reactions_error"):
                message.setdefault("reactions", {})
    return data


def _to_lark_iso(ts_str: str) -> str:
    s = ts_str.strip()
    if "T" in s:
        return s
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt).astimezone()
            return dt.isoformat(timespec="seconds")
        except ValueError:
            continue
    return s


def check_auth() -> dict[str, Any]:
    try:
        data = _run_lark(["auth", "status"], timeout=20)
        user_info = (data.get("identities") or {}).get("user") or {}
        return {
            "ok": bool(user_info.get("available")),
            "brand": data.get("brand", "feishu"),
            "user_name": user_info.get("userName", ""),
            "status": user_info.get("status", "unknown"),
            "message": user_info.get("message", ""),
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def normalize_conversation(raw: dict[str, Any]) -> dict[str, Any]:
    cid = str(raw.get("chat_id") or "")
    mode = str(raw.get("chat_mode") or "group")
    chat_type = "p2p" if mode == "p2p" else "group"
    is_bot_chat = raw.get("p2p_target_type") == "bot"
    return {
        "platform": "feishu",
        "conversation_id": cid,
        "name": str(raw.get("name") or cid),
        "chat_type": chat_type,
        "is_bot_chat": is_bot_chat,
        "external": bool(raw.get("external")),
        "description": str(raw.get("description") or ""),
        "avatar": str(raw.get("avatar") or ""),
        "app_link": str(raw.get("chat_app_link") or ""),
        "raw": raw,
    }


def normalize_message(raw: dict[str, Any], fallback_chat_id: str = "") -> dict[str, Any]:
    sender = raw.get("sender") if isinstance(raw.get("sender"), dict) else {}
    i18n = sender.get("sender_i18n_names") if isinstance(sender.get("sender_i18n_names"), dict) else {}
    sender_name = str(
        sender.get("name")
        or i18n.get("zh_cn")
        or i18n.get("en_us")
        or sender.get("id")
        or "未知用户"
    )
    return {
        "platform": "feishu",
        "conversation_id": str(raw.get("chat_id") or fallback_chat_id),
        "message_id": str(raw.get("message_id") or ""),
        "sender_id": str(sender.get("id") or ""),
        "sender_name": sender_name,
        "sender_type": str(sender.get("sender_type") or ""),
        "msg_type": str(raw.get("msg_type") or "text"),
        "content": str(raw.get("content") or ""),
        "created_at": str(raw.get("create_time") or ""),
        "reply_to_id": str(raw.get("reply_to") or raw.get("parent_id") or ""),
        "thread_id": str(raw.get("thread_id") or ""),
        "app_link": str(raw.get("message_app_link") or ""),
        "deleted": bool(raw.get("deleted")),
        "updated": bool(raw.get("updated")),
        "raw": raw,
    }


def normalize_history_messages(rows: list[dict[str, Any]], chat_id: str) -> list[dict[str, Any]]:
    messages = {row["message_id"]: row for row in rows if row.get("message_id")}
    ids = list(messages)

    def read(ids: list[str]) -> list[dict[str, Any]]:
        try:
            result = _run_lark([
                "api", "GET", "/open-apis/im/v1/messages/mget", "--as", "user",
                "--params", json.dumps({"message_ids": ids}),
            ], timeout=30)
            return result["data"]["items"]
        except (LarkCLIError, KeyError, subprocess.TimeoutExpired):
            logger.warning("Could not refresh precise Feishu timestamps for %d messages", len(ids))
            return []

    with ThreadPoolExecutor(max_workers=4) as pool:
        for batch in pool.map(read, (ids[i:i + 50] for i in range(0, len(ids), 50))):
            for item in batch:
                original = messages.get(item.get("message_id"))
                timestamp = str(item.get("create_time") or "")
                if original and item.get("chat_id") == chat_id and len(timestamp) == 13 and timestamp.isdigit():
                    original["create_time_ms"] = timestamp
    return [normalize_message(row, chat_id) for row in rows]


def _lark_pages(args, timeout):
    tokens = set()
    request = args
    while True:
        data = _run_lark(request, timeout=timeout)["data"]
        yield data
        if data["has_more"] is False:
            return
        token = data.get("page_token")
        if not token or token in tokens:
            raise LarkCLIError("Pagination cursor missing or repeated")
        tokens.add(token)
        request = [*args, "--page-token", token]


def list_conversations(page_limit: int = 20, page_delay_ms: int = 200) -> list[dict[str, Any]]:
    args = [
        "im",
        "+chat-list",
        "--as",
        "user",
        "--types",
        "p2p,group",
        "--page-size",
        "50",
        "--page-all",
        "--page-limit",
        str(max(1, page_limit)),
        "--page-delay",
        str(max(0, page_delay_ms)),
    ]
    return [normalize_conversation(c) for data in _lark_pages(args, 180)
            for c in data["chats"] if c.get("chat_id")]


def list_messages(
    chat_id: str,
    since: str | None = None,
    until: str | None = None,
    page_limit: int = 20,
    page_delay_ms: int = 200,
) -> list[dict[str, Any]]:
    args = [
        "im",
        "+chat-messages-list",
        "--as",
        "user",
        "--chat-id",
        chat_id,
        "--order",
        "desc",
        "--page-size",
        "50",
        "--page-all",
        "--page-limit",
        str(max(1, page_limit)),
        "--page-delay",
        str(max(0, page_delay_ms)),
    ]
    if since:
        args.extend(["--start", _to_lark_iso(since)])
    if until:
        args.extend(["--end", _to_lark_iso(until)])

    rows = [m for data in _lark_pages(args, 1200) for m in data["messages"] if m.get("message_id")]
    return normalize_history_messages(rows, chat_id)


def sync_thread(db, cid, thread_id, page_limit, page_delay):
    args = ["im", "+threads-messages-list", "--thread", thread_id, "--as", "user",
            "--page-all", "--page-size", "50", "--page-limit", str(page_limit),
            "--page-delay", str(page_delay)]
    fetched = inserted = 0
    for data in _lark_pages(args, 240):
        if data.get("thread_id") != thread_id:
            raise LarkCLIError("Unexpected thread ID in response")
        batch = normalize_history_messages(data["messages"], cid)
        if any(m["conversation_id"] != cid or not m["message_id"] for m in batch):
            raise LarkCLIError("Unexpected message identity in thread")
        seen, added = db.upsert_messages(batch)
        fetched += seen
        inserted += added
    with db.conn:
        db.conn.execute("INSERT OR REPLACE INTO feishu_thread_checks VALUES (?,?,?,CURRENT_TIMESTAMP)",
                        (cid, thread_id, fetched))
    return fetched, inserted
