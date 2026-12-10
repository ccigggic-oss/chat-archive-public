"""Markdown exporter for archived Feishu and DingTalk conversations."""

from __future__ import annotations

import os
import re
from collections import defaultdict
from pathlib import Path
from typing import Any

from .db import ArchiveDB

_UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def safe_filename(name: str, fallback: str = "chat", max_len: int = 80) -> str:
    cleaned = _UNSAFE_FILENAME_RE.sub("_", (name or "").strip()).strip(". ")
    if not cleaned:
        cleaned = fallback
    return cleaned[:max_len]


def _format_size(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    if num < 1024 * 1024:
        return f"{num / 1024:.1f} KB"
    return f"{num / (1024 * 1024):.1f} MB"


def _render_conversation_markdown(
    conv: dict[str, Any],
    messages: list[dict[str, Any]],
    subtitle: str = "",
    md_file_path: Path | None = None,
    media_dir: Path | None = None,
) -> str:
    platform_label = "飞书" if conv["platform"] == "feishu" else "钉钉"
    chat_type_label = {"group": "群聊", "p2p": "私聊"}.get(conv.get("chat_type", ""), "会话")
    title = conv.get("name") or conv["conversation_id"]

    lines: list[str] = [
        "---",
        f'platform: "{conv["platform"]}"',
        f'conversation_id: "{conv["conversation_id"]}"',
        f'name: "{title.replace(chr(34), chr(39))}"',
        f'chat_type: "{conv.get("chat_type", "unknown")}"',
        f"message_count: {len(messages)}",
        "---",
        "",
        f"# [{platform_label}·{chat_type_label}] {title}" + (f" ({subtitle})" if subtitle else ""),
        "",
        f"- 会话 ID：`{conv['conversation_id']}`",
        f"- 消息数：{len(messages)}",
    ]
    if conv.get("app_link"):
        lines.append(f"- 直达链接：{conv['app_link']}")
    lines.append("")

    current_date = ""
    for msg in messages:
        created_at = str(msg.get("created_at") or "")
        day = created_at[:10] if len(created_at) >= 10 else "未知日期"
        time_part = created_at[11:19] if len(created_at) >= 19 else created_at
        if day != current_date:
            current_date = day
            lines.append(f"## {day}")
            lines.append("")

        sender = msg.get("sender_name") or msg.get("sender_id") or "未知用户"
        msg_type = msg.get("msg_type") or "text"
        type_badge = f" `[{msg_type}]`" if msg_type not in ("text", "") else ""
        lines.append(f"### {time_part} · {sender}{type_badge}")
        lines.append("")

        content = (msg.get("content") or "").strip()
        if content:
            lines.append(content)
        else:
            lines.append("*(空内容)*")

        attachments = msg.get("attachments") or []
        for att in attachments:
            if att.get("status") != "downloaded" or not att.get("local_path"):
                continue
            fname = att.get("file_name") or Path(att["local_path"]).name
            size_str = _format_size(int(att.get("size_bytes") or 0))
            if md_file_path is not None and media_dir is not None:
                abs_media = (media_dir / att["local_path"]).resolve()
                try:
                    rel_link = Path(os.path.relpath(abs_media, md_file_path.parent.resolve())).as_posix()
                except ValueError:
                    rel_link = abs_media.as_posix()
            else:
                rel_link = att["local_path"]

            if att.get("kind") == "image":
                lines.append("")
                lines.append(f"![{fname}]({rel_link})")
            else:
                kind_label = {"video": "视频", "audio": "语音"}.get(att.get("kind", ""), "文件")
                lines.append("")
                lines.append(f"- [{kind_label}] [{fname}]({rel_link}) ({size_str})")
        for reaction in msg.get("reactions", []):
            names = "、".join(reaction["names"])
            total = reaction["count"]
            if len(reaction["names"]) < total:
                names = f"{names} 等 {total} 人" if names else f"{total} 人"
            lines.extend(["", f"表情回应 · [{reaction['emoji']}] {names}"])
        lines.append("")

    return "\n".join(lines)


def export_markdown(
    db: ArchiveDB,
    output_dir: str | Path,
    platform: str | None = None,
    conversation_id: str | None = None,
    since: str | None = None,
    until: str | None = None,
    by_month: bool = False,
    media_dir: str | Path | None = None,
) -> dict[str, Any]:
    out_root = Path(output_dir)
    out_root.mkdir(parents=True, exist_ok=True)
    media_root = Path(media_dir).resolve() if media_dir else None

    if conversation_id:
        convs = []
        plats = [platform] if platform and platform != "all" else ["feishu", "dingtalk"]
        for p in plats:
            c = db.get_conversation(p, conversation_id)
            if c:
                convs.append(c)
    else:
        convs = db.list_conversations(
            platform=platform,
            only_with_messages=True,
            limit=10000,
        )

    files_written: list[str] = []
    total_messages = 0

    for conv in convs:
        res = db.get_messages(
            platform=conv["platform"],
            conversation_id=conv["conversation_id"],
            since=since,
            until=until,
            limit=1_000_000,
            offset=0,
            order="asc",
        )
        msgs = res["items"]
        if not msgs:
            continue

        plat_dir = out_root / conv["platform"]
        plat_dir.mkdir(parents=True, exist_ok=True)
        short_id = safe_filename(conv["conversation_id"][-12:], fallback="id")
        base_name = f"{safe_filename(conv.get('name') or conv['conversation_id'])}__{short_id}"

        if by_month:
            grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
            for m in msgs:
                ym = str(m.get("created_at") or "")[:7] or "unknown"
                grouped[ym].append(m)
            conv_dir = plat_dir / base_name
            conv_dir.mkdir(parents=True, exist_ok=True)
            for ym, month_msgs in sorted(grouped.items()):
                fp = conv_dir / f"{ym}.md"
                md = _render_conversation_markdown(
                    conv, month_msgs, subtitle=ym, md_file_path=fp, media_dir=media_root
                )
                fp.write_text(md, encoding="utf-8")
                files_written.append(str(fp))
                total_messages += len(month_msgs)
        else:
            fp = plat_dir / f"{base_name}.md"
            md = _render_conversation_markdown(
                conv, msgs, md_file_path=fp, media_dir=media_root
            )
            fp.write_text(md, encoding="utf-8")
            files_written.append(str(fp))
            total_messages += len(msgs)

    return {
        "output_dir": str(out_root.resolve()),
        "conversations_exported": len(convs),
        "messages_exported": total_messages,
        "files_written": files_written,
    }
