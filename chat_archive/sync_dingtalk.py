"""DingTalk adapter powered by local `dws` CLI user session."""

from __future__ import annotations

import json
import subprocess
import time
from datetime import datetime
from typing import Any


class DWSCLIError(RuntimeError):
    """Raised when a dws invocation fails."""


_RETRYABLE_HINTS = ("TLS handshake", "timeout", "connection reset", "EOF", "temporary failure")


def _parse_json_stdout(stdout: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    if not text:
        raise DWSCLIError("dws returned empty output")
    start_idx = text.find("{")
    if start_idx == -1:
        raise DWSCLIError(f"dws output is not JSON: {text[:300]}")
    try:
        return json.loads(text[start_idx:])
    except json.JSONDecodeError as exc:
        raise DWSCLIError(f"Failed to parse dws JSON: {exc}") from exc


def _run_dws(args: list[str], timeout: int = 180, retries: int = 1, allow_partial: bool = False) -> dict[str, Any]:
    last_err = ""
    for attempt in range(retries + 1):
        proc = subprocess.run(
            ["dws", *args, "-f", "json"],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        if proc.returncode == 0:
            data = _parse_json_stdout(proc.stdout)
            if data.get("success") is False:
                raise DWSCLIError(
                    f"dws returned success=false: {json.dumps(data, ensure_ascii=False)[:400]}"
                )
            return data
        if allow_partial:
            for stream in (proc.stdout, proc.stderr):
                try:
                    output = _parse_json_stdout(stream)
                except DWSCLIError:
                    continue
                partial = output.get("error", {}).get("details", {}).get("partialResult") or output
                rows = partial.get("messages")
                if (partial.get("complete") is False and isinstance(rows, list)
                        and partial.get("count") == len(rows)
                        and (rows or partial.get("stopReason") == "pagination_error")):
                    return partial
        last_err = (proc.stderr or proc.stdout or "").strip()
        if attempt < retries and any(h.lower() in last_err.lower() for h in _RETRYABLE_HINTS):
            time.sleep(1.5)
            continue
        break
    try:
        err = _parse_json_stdout(last_err).get("error", {})
        reason = str(err.get("cause") or err.get("message") or err.get("category") or "CLI error")
        if "https://" in reason:
            reason = reason.rsplit(": ", 1)[-1]
    except DWSCLIError:
        reason = last_err.splitlines()[0][:160] if last_err else "No diagnostic"
    raise DWSCLIError(f"dws {' '.join(args[:2])}: {reason[:250]}")


def _to_dws_time(ts_str: str) -> str:
    s = ts_str.strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(s, fmt)
            return dt.strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is not None:
            dt = dt.astimezone().replace(tzinfo=None)
        return dt.strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return s


def check_auth() -> dict[str, Any]:
    try:
        data = _run_dws(["profile", "list"], timeout=20)
        profiles = data.get("profiles") or []
        current = next((p for p in profiles if p.get("isOrgCurrent")), None) or (
            profiles[0] if profiles else {}
        )
        return {
            "ok": bool(data.get("success") and data.get("currentProfile")),
            "profile": data.get("currentProfile", ""),
            "corp_name": current.get("corpName", ""),
            "user_name": current.get("userName", ""),
            "status": current.get("status", "unknown"),
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc)}


def normalize_conversation(raw: dict[str, Any]) -> dict[str, Any]:
    cid = str(raw.get("openConversationId") or raw.get("conversationId") or "")
    name = str(raw.get("conversationName") or raw.get("title") or cid)
    single = raw.get("singleChat")
    if single is True:
        chat_type = "p2p"
    elif single is False:
        chat_type = "group"
    else:
        chat_type = "unknown"
    return {
        "platform": "dingtalk",
        "conversation_id": cid,
        "name": name,
        "chat_type": chat_type,
        "is_bot_chat": False,
        "external": False,
        "description": "",
        "avatar": "",
        "app_link": "",
        "raw": raw,
    }


def normalize_message(
    raw: dict[str, Any],
    fallback_cid: str = "",
    fallback_title: str = "",
    fallback_single: bool | None = None,
) -> dict[str, Any]:
    cid = str(raw.get("openConversationId") or raw.get("conversationId") or fallback_cid)
    mid = str(raw.get("messageId") or raw.get("openMessageId") or "")
    sender_id = str(raw.get("senderId") or raw.get("senderOpenDingTalkId") or "")
    sender_name = str(raw.get("sender") or sender_id or "未知用户")
    text = raw.get("text")
    content = str(text if text is not None else (raw.get("content") or ""))
    single = raw.get("singleChat") if "singleChat" in raw else fallback_single
    chat_type = "p2p" if single is True else ("group" if single is False else "unknown")

    quote = raw.get("quotedMessage")
    quote = quote if isinstance(quote, dict) else {}
    return {
        "platform": "dingtalk",
        "conversation_id": cid,
        "conversation_name": str(raw.get("conversationTitle") or fallback_title or cid),
        "chat_type": chat_type,
        "message_id": mid,
        "sender_id": sender_id,
        "sender_name": sender_name,
        "sender_type": str(raw.get("sendType") or ""),
        "msg_type": str(raw.get("msgType") or raw.get("messageType") or "text"),
        "content": content,
        "created_at": str(raw.get("createTime") or ""),
        "reply_to_id": str(quote.get("messageId") or quote.get("openMessageId") or raw.get("replyToMessageId") or ""),
        "thread_id": str(raw.get("openConvThreadId") or raw.get("threadId") or ""),
        "app_link": "",
        "deleted": False,
        "updated": False,
        "raw": raw,
    }


def list_conversations(page_limit: int = 20, page_delay_ms: int = 200) -> list[dict[str, Any]]:
    args = [
        "chat",
        "+conversation-list",
        "--limit",
        "100",
        "--page-all",
        "--page-limit",
        str(max(1, page_limit)),
        "--page-delay",
        str(max(0, page_delay_ms)),
    ]
    payload = _run_dws(args, timeout=180)
    if payload.get("complete") is not True or payload.get("hasMore") is not False:
        raise DWSCLIError("Conversation inventory is incomplete")
    convs = payload["conversations"]
    directory = {c["openConversationId"]: normalize_conversation(c) for c in convs if c.get("openConversationId")}
    groups = _run_dws(["chat", "+my-groups", "--page-all", "--page-limit", "500",
                       "--limit", "200", "--page-delay", str(max(0, page_delay_ms))], timeout=600)
    if groups.get("complete") is not True or groups.get("hasMore") is not False:
        raise DWSCLIError("Joined-group inventory is incomplete")
    for group in groups["groups"]:
        cid = group["conversationId"]
        directory[cid] = normalize_conversation(dict(group, openConversationId=cid,
                                                       title=group.get("name"), singleChat=False))
    return list(directory.values())


def list_all_messages(
    since: str,
    until: str,
    page_limit: int = 50,
    page_delay_ms: int = 200,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Fast cross-conversation sweep using `dws chat message list-all`."""
    args = [
        "chat",
        "message",
        "list-all",
        "--start",
        _to_dws_time(since),
        "--end",
        _to_dws_time(until),
        "--limit",
        "100",
        "--page-all",
        "--page-limit",
        str(max(1, page_limit)),
        "--page-delay",
        str(max(0, page_delay_ms)),
        "--no-reactions",
    ]
    conv_blocks = []
    seen = set()
    while True:
        payload = _run_dws(args, timeout=300)
        result = payload["result"]
        conv_blocks.extend(result["conversationMessagesList"])
        if result.get("hasMore") is False and payload["paging"].get("sourceExhausted") is True:
            break
        cursor = result.get("nextCursor")
        if result.get("hasMore") is not True or not cursor or cursor in seen:
            raise DWSCLIError("Cross-conversation index cursor missing or repeated")
        seen.add(cursor)
        if "--cursor" in args:
            args[-1] = cursor
        else:
            args.extend(["--cursor", cursor])

    conversations: list[dict[str, Any]] = []
    messages: list[dict[str, Any]] = []

    for block in conv_blocks:
        cid = str(block.get("openConversationId") or "")
        if not cid:
            continue
        title = str(block.get("title") or cid)
        single = block.get("singleChat")
        conversations.append(
            normalize_conversation(
                {
                    "openConversationId": cid,
                    "conversationName": title,
                    "singleChat": single,
                }
            )
        )
        for m in block.get("messages") or []:
            norm = normalize_message(
                m,
                fallback_cid=cid,
                fallback_title=title,
                fallback_single=single,
            )
            if norm["message_id"]:
                messages.append(norm)

    return conversations, messages


def list_conversation_messages(
    conversation_id: str,
    since: str | None = None,
    until: str | None = None,
    page_limit: int = 20,
    page_delay_ms: int = 200,
) -> list[dict[str, Any]]:
    """Per-conversation history fetch using `dws chat +chat-messages`."""
    args = [
        "chat",
        "+chat-messages",
        "--group",
        conversation_id,
        "--limit",
        "50",
        "--page-all",
        "--page-limit",
        str(max(1, page_limit)),
        "--page-delay",
        str(max(0, page_delay_ms)),
        "--no-reactions",
    ]
    if since:
        args.extend(["--start", _to_dws_time(since)])
    if until:
        args.extend(["--end", _to_dws_time(until)])
    if not since and not until:
        args.extend(["--direction", "older"])

    messages = []
    seen = set()
    while True:
        data = _run_dws(args, timeout=1200)
        messages.extend(normalize_message(m, fallback_cid=conversation_id)
                        for m in data["messages"] if m.get("messageId") or m.get("openMessageId"))
        if data.get("complete") is True and data.get("hasMore") is False:
            return messages
        cursor = data.get("nextPageToken")
        if data.get("hasMore") is not True or not cursor or cursor in seen:
            raise DWSCLIError("Message history cursor missing or repeated")
        seen.add(cursor)
        if "--page-token" in args:
            args[-1] = cursor
        else:
            args.extend(["--page-token", cursor])
