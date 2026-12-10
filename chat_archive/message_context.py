"""Present locally archived replies and merged forwards without exposing raw payloads."""
from __future__ import annotations

from collections import defaultdict
import json
import re

_FEISHU_ENTRY = re.compile(r"^\[([0-9]{4}-[0-9]{2}-[0-9]{2}[T ][^\]\n]+)\] ([^\n]+?)[:：][ \t]*$", re.M)


def _forward_items(message, raw):
    text = message["content"]
    if message["platform"] == "dingtalk":
        children = raw.get("forwarded") or raw.get("forwardMessages")
        if not isinstance(children, list):
            return []
        result = []
        for child in children:
            if not isinstance(child, dict):
                continue
            resources = child.get("resourceRefs") or child.get("resources") or []
            body = child.get("text") or child.get("content") or ""
            body = body.removesuffix("注意：如需下载使用dws drive download命令下载").rstrip()
            result.append({"sender": child.get("sender") or "", "time": child.get("createTime") or "",
                           "text": body, "keys": [r["resourceId"] for r in resources if isinstance(r, dict) and r.get("resourceId")]})
        return result

    if message["msg_type"] != "merge_forward" and not text.startswith("<forwarded_messages>"):
        return []
    body = text.strip().removeprefix("<forwarded_messages>").removesuffix("</forwarded_messages>")
    headers = list(_FEISHU_ENTRY.finditer(body))
    entries = []
    for i, header in enumerate(headers):
        end = headers[i + 1].start() if i + 1 < len(headers) else len(body)
        content = "\n".join(line.removeprefix("    ") for line in body[header.end():end].strip("\n").splitlines())
        entries.append({"time": header[1].replace("T", " "), "sender": header[2], "text": content,
                        "keys": re.findall(r"(?:img|file)_[\w-]+", content)})
    return entries


def _feishu_reactions(conn, snapshot, names):
    groups = {}
    for item in snapshot.get("counts", []):
        emoji = item.get("reaction_type")
        count = str(item.get("count", ""))
        if emoji and count.isdecimal() and int(count) > 0:
            groups[emoji] = {"emoji": emoji, "count": int(count), "names": []}

    seen = defaultdict(set)
    for item in snapshot.get("details", []):
        emoji = item.get("emoji_type")
        uid = (item.get("operator") or {}).get("operator_id")
        if not emoji or not uid or uid in seen[emoji]:
            continue
        seen[emoji].add(uid)
        group = groups.setdefault(emoji, {"emoji": emoji, "count": 0, "names": []})
        group["count"] = max(group["count"], len(seen[emoji]))
        if uid not in names:
            row = conn.execute(
                "SELECT sender_name FROM messages WHERE platform='feishu' AND sender_id=? "
                "AND sender_name NOT IN ('', '未知用户', sender_id) ORDER BY id DESC LIMIT 1", (uid,)
            ).fetchone()
            names[uid] = row[0] if row else ""
        if names[uid]:
            group["names"].append(names[uid])
    return list(groups.values())


def attach_context(conn, messages):
    parents = defaultdict(set)
    reaction_names = {}
    for m in messages:
        raw = json.loads(m.pop("raw_json"))
        if m.get("deleted"):
            continue
        if m["platform"] == "feishu" and isinstance(raw.get("reactions"), dict) and raw["reactions"]:
            m["reactions"] = _feishu_reactions(conn, raw["reactions"], reaction_names)
        children = _forward_items(m, raw)
        if children:
            m["forward_items"] = children
        elif (m["msg_type"] == "merge_forward" or
              (m["platform"] == "dingtalk" and "\n" in m["content"] and
               m["content"].split("\n", 1)[0].rstrip().endswith("的聊天记录"))):
            m["forward_summary"] = True
        quote = raw.get("quotedMessage")
        quote = quote if isinstance(quote, dict) else {}
        mid = (quote.get("messageId") or quote.get("openMessageId") or raw.get("reply_to") or
               m.get("reply_to_id"))
        if not mid and not quote:
            continue
        m["quote"] = {"message_id": mid or "", "conversation_id": quote.get("conversationId") or
                      quote.get("openConversationId") or m["conversation_id"], "sender": quote.get("sender") or "",
                      "text": quote.get("text") or quote.get("content") or "", "available": False}
        if mid:
            parents[m["platform"]].add(mid)

    resolved = {}
    for platform, ids in parents.items():
        marks = ",".join("?" for _ in ids)
        rows = conn.execute(f"""SELECT m.conversation_id,m.message_id,m.sender_name,m.content,m.deleted,
                                    c.name AS conversation_name,c.chat_type,m.msg_type
                                FROM messages m LEFT JOIN conversations c USING(platform,conversation_id)
                                WHERE m.platform=? AND m.message_id IN ({marks})""", [platform, *ids])
        for row in rows:
            resolved[platform, row["message_id"]] = row
    for m in messages:
        q = m.get("quote")
        if not q:
            continue
        parent = resolved.get((m["platform"], q["message_id"]))
        if parent is not None and parent["conversation_id"] == q["conversation_id"]:
            q.update(sender=parent["sender_name"] or q["sender"], available=True,
                     conversation_name=parent["conversation_name"], chat_type=parent["chat_type"],
                     text="消息已撤回" if parent["deleted"] else (parent["content"] or q["text"]),
                     msg_type=parent["msg_type"])
