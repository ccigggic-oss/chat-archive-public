"""Command-line interface for chat-archive."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Sequence

from .config import load_config, write_default_config
from .db import ArchiveDB
from .exporter import export_markdown
from . import sync_dingtalk, sync_feishu
from .sync_engine import sync_all, sync_media


def _fmt_bytes(num: int) -> str:
    if num < 1024:
        return f"{num} B"
    if num < 1024 * 1024:
        return f"{num / 1024:.1f} KB"
    if num < 1024 * 1024 * 1024:
        return f"{num / (1024 * 1024):.1f} MB"
    return f"{num / (1024 * 1024 * 1024):.2f} GB"


def _cmd_init(args: argparse.Namespace) -> int:
    cfg_path = Path(args.config).resolve()
    write_default_config(cfg_path, overwrite=args.force)
    cfg = load_config(cfg_path)
    with ArchiveDB(cfg.db_path):
        pass
    print(f"已初始化配置文件: {cfg_path}")
    print(f"已初始化数据库:   {cfg.db_path}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    lark_auth = sync_feishu.check_auth()
    dws_auth = sync_dingtalk.check_auth()
    with ArchiveDB(cfg.db_path) as db:
        stats = db.get_stats()

    if args.json:
        print(
            json.dumps(
                {
                    "db_path": str(cfg.db_path),
                    "auth": {"feishu": lark_auth, "dingtalk": dws_auth},
                    "stats": stats,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    print("=== 认证状态 ===")
    if lark_auth.get("ok"):
        print(f"  飞书 (lark-cli): 就绪 | 用户: {lark_auth.get('user_name')} | 状态: {lark_auth.get('status')}")
    else:
        print(f"  飞书 (lark-cli): 未就绪 | {lark_auth.get('error') or lark_auth.get('message')}")

    if dws_auth.get("ok"):
        print(
            f"  钉钉 (dws):      就绪 | 组织: {dws_auth.get('corp_name')} | "
            f"用户: {dws_auth.get('user_name')} | 状态: {dws_auth.get('status')}"
        )
    else:
        print(f"  钉钉 (dws):      未就绪 | {dws_auth.get('error')}")

    print("\n=== 本地归档统计 ===")
    print(f"  数据库路径: {cfg.db_path}")
    print(f"  总会话数:   {stats['total_conversations']}")
    print(f"  总消息数:   {stats['total_messages']}")
    for plat, label in (("feishu", "飞书"), ("dingtalk", "钉钉")):
        p = stats["by_platform"][plat]
        print(
            f"  - {label}: {p['conversations']} 个会话, {p['messages']} 条消息"
            + (f" (最新: {p['latest_message_at']})" if p["latest_message_at"] else "")
        )
    att = stats.get("attachments") or {}
    print(
        f"  媒体附件:   已下载 {att.get('downloaded', 0)} / 共 {att.get('total', 0)} "
        f"(待下载 {att.get('pending', 0)}, 失败 {att.get('failed', 0)}, "
        f"占用 {_fmt_bytes(int(att.get('total_bytes', 0)))})"
    )
    return 0


def _cmd_sync(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    with ArchiveDB(cfg.db_path) as db:
        summaries = sync_all(
            db=db,
            cfg=cfg,
            platform=args.platform,
            mode=args.mode,
            since=args.since,
            until=args.until,
            chat_id=args.chat_id,
            max_chats=args.max_chats,
            page_limit=args.page_limit,
            download_media=False if args.no_media else None,
            progress=lambda msg: print(msg, flush=True),
        )

    has_failure = False
    print("\n=== 同步汇总 ===")
    for s in summaries:
        label = "飞书" if s.platform == "feishu" else "钉钉"
        print(
            f"  [{label}] 状态={s.status} | 扫描会话={s.conversations_scanned} | "
            f"拉取={s.messages_fetched} | 新增={s.messages_inserted} | "
            f"媒体下载={s.media_downloaded} (失败={s.media_failed}) | 错误={len(s.errors)}"
        )
        for err in s.errors[:5]:
            print(f"    ! {err}")
        if s.status != "success":
            has_failure = True
    return 1 if has_failure else 0


def _cmd_sync_media(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    with ArchiveDB(cfg.db_path) as db:
        ms = sync_media(
            db=db,
            cfg=cfg,
            platform=args.platform,
            chat_id=args.chat_id,
            retry_failed=args.retry_failed,
            limit=args.limit,
            progress=lambda msg: print(msg, flush=True),
        )
    print("\n=== 媒体同步汇总 ===")
    print(
        f"  扫描消息={ms.scanned_messages} | 新发现附件={ms.registered} | "
        f"下载成功={ms.downloaded} ({_fmt_bytes(ms.total_bytes)}) | "
        f"跳过={ms.skipped} | 失败={ms.failed}"
    )
    for err in ms.errors[:10]:
        print(f"    ! {err}")
    return 0


def _cmd_chats(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    with ArchiveDB(cfg.db_path) as db:
        convs = db.list_conversations(
            platform=args.platform,
            chat_type=args.type,
            query=args.query,
            only_with_messages=args.non_empty,
            limit=args.limit,
        )

    if args.json:
        print(json.dumps(convs, ensure_ascii=False, indent=2))
        return 0

    if not convs:
        print("暂无已归档会话。请先运行 `chat-archive sync`。")
        return 0

    for c in convs:
        plat = "飞书" if c["platform"] == "feishu" else "钉钉"
        ctype = {"group": "群聊", "p2p": "私聊"}.get(c["chat_type"], "未知")
        ts = c["last_message_at"] or "-"
        print(f"[{plat}·{ctype}] {c['name']} ({c['message_count']}条 | 最新: {ts})  ID={c['conversation_id']}")
    return 0


def _cmd_search(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    with ArchiveDB(cfg.db_path) as db:
        res = db.search_messages(
            query=args.query,
            platform=args.platform,
            conversation_id=args.chat_id,
            sender=args.sender,
            since=args.since,
            until=args.until,
            limit=args.limit,
        )

    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    print(f"共命中 {res['total']} 条消息（展示前 {len(res['items'])} 条）：\n")
    for item in res["items"]:
        plat = "飞书" if item["platform"] == "feishu" else "钉钉"
        snippet = " ".join((item["content"] or "").split())[:160]
        print(f"[{plat}] {item['conversation_name']} | {item['created_at']} | {item['sender_name']}")
        print(f"  {snippet}\n")
    return 0


def _cmd_export(args: argparse.Namespace) -> int:
    cfg = load_config(args.config)
    out_dir = Path(args.output) if args.output else cfg.export_dir
    with ArchiveDB(cfg.db_path) as db:
        result = export_markdown(
            db=db,
            output_dir=out_dir,
            platform=args.platform,
            conversation_id=args.chat_id,
            since=args.since,
            until=args.until,
            by_month=args.by_month,
            media_dir=cfg.media_dir,
        )

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0

    print(
        f"导出完成: {result['conversations_exported']} 个会话, "
        f"{result['messages_exported']} 条消息 -> {result['output_dir']}"
    )
    return 0


def _cmd_extract_text(args: argparse.Namespace) -> int:
    from .extract import run_extraction

    cfg = load_config(args.config)
    kinds = ("image", "file") if args.kind == "all" else (args.kind,)
    with ArchiveDB(cfg.db_path) as db:
        summary = run_extraction(
            db=db,
            cfg=cfg,
            kinds=kinds,
            limit=args.limit,
            retry_failed=args.retry_failed,
            workers=args.workers,
            max_minutes=args.max_minutes,
        )
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    from .web.server import run_server

    cfg = load_config(args.config)
    run_server(cfg=cfg, host=args.host, port=args.port)
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chat-archive",
        description="飞书 (lark-cli) + 钉钉 (dws) 本地对话历史归档、全文检索与 Web 浏览工具",
    )
    parser.add_argument(
        "-c",
        "--config",
        default="config.json",
        help="配置文件路径（默认当前目录下的 config.json）",
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="初始化配置文件与 SQLite 数据库")
    p_init.add_argument("--force", action="store_true", help="覆盖已存在的 config.json")
    p_init.set_defaults(func=_cmd_init)

    p_status = sub.add_parser("status", help="查看飞书/钉钉认证状态与本地归档统计")
    p_status.add_argument("--json", action="store_true", help="以 JSON 格式输出")
    p_status.set_defaults(func=_cmd_status)

    p_sync = sub.add_parser("sync", help="从飞书和钉钉同步会话与历史消息")
    p_sync.add_argument("--platform", choices=["all", "feishu", "dingtalk"], default="all")
    p_sync.add_argument("--mode", choices=["incremental", "backfill"], default="incremental")
    p_sync.add_argument("--since", help="起始时间，如 '2026-11-01 00:00:00' 或 '2026-11-01'")
    p_sync.add_argument("--until", help="结束时间，如 '2026-11-27 23:59:59'")
    p_sync.add_argument("--chat-id", help="仅同步指定会话 ID")
    p_sync.add_argument("--max-chats", type=int, help="最多同步多少个会话（调试/试跑用）")
    p_sync.add_argument("--page-limit", type=int, help="单个接口最大翻页数")
    p_sync.add_argument("--no-media", action="store_true", help="仅同步文本消息，暂不下载图片/视频/文件")
    p_sync.set_defaults(func=_cmd_sync)

    p_media = sub.add_parser("sync-media", help="扫描并下载已归档消息中的图片/视频/语音/文件（含钉盘文件）")
    p_media.add_argument("--platform", choices=["all", "feishu", "dingtalk"], default="all")
    p_media.add_argument("--chat-id", help="仅下载指定会话的媒体附件")
    p_media.add_argument("--retry-failed", action="store_true", help="重试之前下载失败的附件")
    p_media.add_argument("--limit", type=int, help="本次最多下载多少个附件")
    p_media.set_defaults(func=_cmd_sync_media)

    p_extract = sub.add_parser("extract-text", help="对已下载的图片做 OCR、对文档附件抽取全文并建立检索索引")
    p_extract.add_argument("--kind", choices=["all", "image", "file"], default="all")
    p_extract.add_argument("--limit", type=int, help="本次最多处理多少个附件")
    p_extract.add_argument("--workers", type=int, default=2, help="并发工作线程数（默认 2）")
    p_extract.add_argument("--max-minutes", type=float, help="最长运行时长（分钟）")
    p_extract.add_argument("--retry-failed", action="store_true", help="重试此前失败的附件")
    p_extract.add_argument("--json", action="store_true")
    p_extract.set_defaults(func=_cmd_extract_text)

    p_chats = sub.add_parser("chats", help="列出已归档会话")
    p_chats.add_argument("--platform", choices=["all", "feishu", "dingtalk"], default="all")
    p_chats.add_argument("--type", choices=["all", "group", "p2p"], default="all")
    p_chats.add_argument("--query", help="按会话名或 ID 过滤")
    p_chats.add_argument("--non-empty", action="store_true", help="仅显示有消息的会话")
    p_chats.add_argument("--limit", type=int, default=100)
    p_chats.add_argument("--json", action="store_true")
    p_chats.set_defaults(func=_cmd_chats)

    p_search = sub.add_parser("search", help="全文检索已归档消息（支持中英文）")
    p_search.add_argument("query", help="检索关键词")
    p_search.add_argument("--platform", choices=["all", "feishu", "dingtalk"], default="all")
    p_search.add_argument("--chat-id", help="限定会话 ID")
    p_search.add_argument("--sender", help="按发送人姓名过滤")
    p_search.add_argument("--since", help="起始时间")
    p_search.add_argument("--until", help="结束时间")
    p_search.add_argument("--limit", type=int, default=30)
    p_search.add_argument("--json", action="store_true")
    p_search.set_defaults(func=_cmd_search)

    p_export = sub.add_parser("export", help="将归档消息导出为 Markdown 文件")
    p_export.add_argument("-o", "--output", help="导出目录（默认使用 config.json 中的 export_dir）")
    p_export.add_argument("--platform", choices=["all", "feishu", "dingtalk"], default="all")
    p_export.add_argument("--chat-id", help="仅导出指定会话 ID")
    p_export.add_argument("--since", help="起始时间")
    p_export.add_argument("--until", help="结束时间")
    p_export.add_argument("--by-month", action="store_true", help="按月份拆分为 YYYY-MM.md")
    p_export.add_argument("--json", action="store_true")
    p_export.set_defaults(func=_cmd_export)

    p_serve = sub.add_parser("serve", help="启动本地 Web 浏览与全文检索界面")
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_serve.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_serve.set_defaults(func=_cmd_serve)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
