"""Unified sync orchestrator for Feishu and DingTalk conversations and messages."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta
import subprocess
from typing import Callable

from .avatars import refresh_if_due
from .history import backfill, verify_dingtalk_ascending
from .reconcile_dingtalk import reconcile
from .labels import sync_labels
from .config import AppConfig
from .db import ArchiveDB, parse_timestamp
from .media import MediaSyncSummary, download_pending_attachments
from . import sync_dingtalk, sync_feishu


@dataclass
class SyncSummary:
    run_id: int
    platform: str
    mode: str
    status: str = "success"
    conversations_scanned: int = 0
    messages_fetched: int = 0
    messages_inserted: int = 0
    media_downloaded: int = 0
    media_failed: int = 0
    errors: list[str] = field(default_factory=list)


ProgressCallback = Callable[[str], None]


def _default_since(days: int) -> str:
    return (datetime.now() - timedelta(days=days)).strftime("%Y-%m-%d %H:%M:%S")


def _now_str() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _ts_to_str(ts: int, overlap_seconds: int = 0) -> str:
    return datetime.fromtimestamp(max(0, ts - overlap_seconds)).strftime("%Y-%m-%d %H:%M:%S")


def _refresh_dingtalk_ties(db: ArchiveDB, messages: list[dict], log: ProgressCallback) -> None:
    candidates = set()
    for message in messages:
        _, second = parse_timestamp(message["created_at"])
        if second:
            candidates.add((message["conversation_id"], second))
    groups = {}
    for cid, second in candidates:
        matching = db.conn.execute(
            """SELECT message_id, json_extract(raw_json, '$.archive_same_second_order')
            FROM messages WHERE platform='dingtalk' AND conversation_id=? AND created_ts=?""",
            (cid, second),
        ).fetchall()
        if len(matching) > 1 and any(rank is None for _, rank in matching):
            groups[cid, second] = {mid for mid, _ in matching}

    def source_order(group):
        cid, second = group
        rows = sync_dingtalk.list_conversation_messages(cid, _ts_to_str(second), _ts_to_str(second + 1))
        return [m["message_id"] for m in reversed(rows) if m["conversation_id"] == cid
                and parse_timestamp(m["created_at"])[1] == second]

    with ThreadPoolExecutor(max_workers=4) as pool:
        jobs = {group: pool.submit(source_order, group) for group in groups}
        for (cid, second), job in jobs.items():
            try:
                order = list(dict.fromkeys(job.result()))
                if not groups[cid, second].issubset(order):
                    log(f"[钉钉] 同秒顺序待核对：{cid} {_ts_to_str(second)}")
                    continue
                with db.conn:
                    db.conn.executemany(
                        """UPDATE messages SET raw_json=json_set(raw_json, '$.archive_same_second_order', ?)
                        WHERE platform='dingtalk' AND conversation_id=? AND created_ts=? AND message_id=?""",
                        ((rank, cid, second, mid) for rank, mid in enumerate(order, 1)),
                    )
                    db._refresh_conversation_stats(db.conn.cursor(), "dingtalk", cid, _now_str())
            except (sync_dingtalk.DWSCLIError, subprocess.TimeoutExpired) as exc:
                log(f"[钉钉] 同秒顺序核对失败：{cid} {_ts_to_str(second)}: {exc}")


def sync_feishu_platform(
    db: ArchiveDB,
    cfg: AppConfig,
    mode: str = "incremental",
    since: str | None = None,
    until: str | None = None,
    chat_id: str | None = None,
    max_chats: int | None = None,
    page_limit: int | None = None,
    progress: ProgressCallback | None = None,
) -> SyncSummary:
    log = progress or (lambda _msg: None)
    run_id = db.start_sync_run("feishu", mode)
    summary = SyncSummary(run_id=run_id, platform="feishu", mode=mode)
    effective_page_limit = page_limit or cfg.feishu_page_limit

    if not chat_id and max_chats is None:
        try:
            sync_labels(db, "feishu")
        except Exception as exc:
            summary.errors.append(f"labels: {exc}")
    try:
        if chat_id:
            existing = db.get_conversation("feishu", chat_id)
            conversations = [
                existing
                or {
                    "platform": "feishu",
                    "conversation_id": chat_id,
                    "name": chat_id,
                    "chat_type": "unknown",
                    "is_bot_chat": False,
                }
            ]
        else:
            log("[飞书] 正在拉取会话列表...")
            all_convs = sync_feishu.list_conversations(
                page_limit=effective_page_limit,
                page_delay_ms=cfg.page_delay_ms,
            )
            conversations = []
            for conv in all_convs:
                db.upsert_conversation(conv)
                if cfg.should_sync_conversation(
                    "feishu",
                    conv["conversation_id"],
                    conv.get("name", ""),
                    bool(conv.get("is_bot_chat")),
                ):
                    conversations.append(conv)
            if mode == "backfill" and max_chats is None:
                known = {c["conversation_id"] for c in all_convs}
                for c in db.list_conversations(platform="feishu", limit=-1):
                    if c["conversation_id"] not in known and cfg.should_sync_conversation(
                        "feishu", c["conversation_id"], c["name"], bool(c["is_bot_chat"])
                    ):
                        conversations.append(c)
            log(f"[飞书] 发现 {len(all_convs)} 个会话，符合过滤条件 {len(conversations)} 个")

        if max_chats is not None and max_chats > 0:
            conversations = conversations[:max_chats]

        for idx, conv in enumerate(conversations, start=1):
            cid = conv["conversation_id"]
            cname = conv.get("name") or cid
            summary.conversations_scanned += 1

            eff_since = since
            if eff_since is None and mode == "incremental":
                last_ts = db.get_conversation_last_ts("feishu", cid)
                if last_ts > 0:
                    eff_since = _ts_to_str(last_ts, cfg.overlap_seconds)
                else:
                    eff_since = _default_since(cfg.default_lookback_days)

            log(f"[飞书] ({idx}/{len(conversations)}) 同步会话: {cname}")
            try:
                if mode == "backfill":
                    def store_batch(messages):
                        fetched, inserted = db.upsert_messages(messages)
                        summary.messages_fetched += fetched
                        summary.messages_inserted += inserted
                    backfill(db, "feishu", cid, since, until, effective_page_limit,
                             cfg.page_delay_ms, store_batch)
                    if not since and not until:
                        threads = db.conn.execute(
                            "SELECT DISTINCT thread_id FROM messages WHERE platform='feishu' "
                            "AND conversation_id=? AND thread_id!=''", (cid,)
                        ).fetchall()
                        for (thread_id,) in threads:
                            n, added = sync_feishu.sync_thread(db, cid, thread_id, effective_page_limit,
                                                               cfg.page_delay_ms)
                            summary.messages_fetched += n
                            summary.messages_inserted += added
                    db.mark_conversation_synced("feishu", cid)
                    continue
                msgs = sync_feishu.list_messages(
                    chat_id=cid,
                    since=eff_since,
                    until=until,
                    page_limit=effective_page_limit,
                    page_delay_ms=cfg.page_delay_ms,
                )
                if msgs:
                    fetched, inserted = db.upsert_messages(
                        msgs,
                        conversation_name_map={("feishu", cid): cname},
                    )
                    summary.messages_fetched += fetched
                    summary.messages_inserted += inserted
                else:
                    db.mark_conversation_synced("feishu", cid)
            except Exception as exc:
                err = f"feishu:{cid} ({cname}): {exc}"
                summary.errors.append(err)
                log(f"[飞书] 会话失败: {err}")

        summary.status = "partial" if summary.errors else "success"
    except Exception as exc:
        summary.errors.append(f"feishu: {exc}")
        summary.status = "failed"
    finally:
        db.finish_sync_run(
            run_id=run_id,
            status=summary.status,
            conversations_scanned=summary.conversations_scanned,
            messages_fetched=summary.messages_fetched,
            messages_inserted=summary.messages_inserted,
            errors=summary.errors,
        )

    return summary


def sync_dingtalk_platform(
    db: ArchiveDB,
    cfg: AppConfig,
    mode: str = "incremental",
    since: str | None = None,
    until: str | None = None,
    chat_id: str | None = None,
    max_chats: int | None = None,
    page_limit: int | None = None,
    progress: ProgressCallback | None = None,
) -> SyncSummary:
    log = progress or (lambda _msg: None)
    run_id = db.start_sync_run("dingtalk", mode)
    summary = SyncSummary(run_id=run_id, platform="dingtalk", mode=mode)
    effective_page_limit = page_limit or cfg.dingtalk_page_limit

    if not chat_id and max_chats is None:
        try:
            sync_labels(db, "dingtalk")
        except Exception as exc:
            summary.errors.append(f"labels: {exc}")
    try:
        # Fast path: incremental cross-conversation sweep via `dws chat message list-all`
        if mode == "incremental" and not chat_id and max_chats is None:
            eff_until = until or _now_str()
            eff_since = since
            if eff_since is None:
                last_ts = db.get_platform_last_ts("dingtalk")
                if last_ts > 0:
                    eff_since = _ts_to_str(last_ts, cfg.overlap_seconds)
                else:
                    eff_since = _default_since(cfg.default_lookback_days)

            log(f"[钉钉] 正在跨会话增量拉取 ({eff_since} ~ {eff_until})...")
            convs, msgs = sync_dingtalk.list_all_messages(
                since=eff_since,
                until=eff_until,
                page_limit=effective_page_limit,
                page_delay_ms=cfg.page_delay_ms,
            )

            allowed_cids: set[str] = set()
            name_map: dict[tuple[str, str], str] = {}
            for conv in convs:
                db.upsert_conversation(conv)
                cid = conv["conversation_id"]
                cname = conv.get("name") or cid
                if cfg.should_sync_conversation("dingtalk", cid, cname, False):
                    allowed_cids.add(cid)
                    name_map[("dingtalk", cid)] = cname

            filtered_msgs = [m for m in msgs if m["conversation_id"] in allowed_cids]
            summary.conversations_scanned = len(allowed_cids)
            if filtered_msgs:
                fetched, inserted = db.upsert_messages(filtered_msgs, conversation_name_map=name_map)
                summary.messages_fetched += fetched
                summary.messages_inserted += inserted
                _refresh_dingtalk_ties(db, filtered_msgs, log)
            log(
                f"[钉钉] 增量完成: {summary.conversations_scanned} 个活跃会话, "
                f"拉取 {summary.messages_fetched} 条, 新增 {summary.messages_inserted} 条"
            )
            summary.status = "partial" if summary.errors else "success"
            return summary

        if mode == "backfill" and not any((chat_id, max_chats, since, until)):
            log("[钉钉] 正在逐月核对跨会话消息索引...")
            fetched, inserted, verified = reconcile(cfg, datetime.now(), progress=log, recheck=True)
            summary.messages_fetched += fetched
            summary.messages_inserted += inserted
            if not verified:
                summary.errors.append("部分钉钉时间窗口未读到末页")

        # Per-conversation mode (backfill, specific chat_id, or max_chats test)
        if chat_id:
            existing = db.get_conversation("dingtalk", chat_id)
            conversations = [
                existing
                or {
                    "platform": "dingtalk",
                    "conversation_id": chat_id,
                    "name": chat_id,
                    "chat_type": "unknown",
                }
            ]
        else:
            log("[钉钉] 正在拉取会话列表...")
            all_convs = sync_dingtalk.list_conversations(
                page_limit=effective_page_limit,
                page_delay_ms=cfg.page_delay_ms,
            )
            conversations = []
            for conv in all_convs:
                db.upsert_conversation(conv)
                if cfg.should_sync_conversation(
                    "dingtalk",
                    conv["conversation_id"],
                    conv.get("name", ""),
                    False,
                ):
                    conversations.append(conv)
            if mode == "backfill" and max_chats is None:
                known = {c["conversation_id"] for c in all_convs}
                for c in db.list_conversations(platform="dingtalk", limit=-1):
                    if c["conversation_id"] not in known and cfg.should_sync_conversation(
                        "dingtalk", c["conversation_id"], c["name"], bool(c["is_bot_chat"])
                    ):
                        conversations.append(c)
            log(f"[钉钉] 发现 {len(all_convs)} 个会话，符合过滤条件 {len(conversations)} 个")

        if max_chats is not None and max_chats > 0:
            conversations = conversations[:max_chats]

        for idx, conv in enumerate(conversations, start=1):
            cid = conv["conversation_id"]
            cname = conv.get("name") or cid
            summary.conversations_scanned += 1
            log(f"[钉钉] ({idx}/{len(conversations)}) 同步会话: {cname}")
            try:
                if mode == "backfill":
                    def store_batch(messages):
                        fetched, inserted = db.upsert_messages(messages)
                        summary.messages_fetched += fetched
                        summary.messages_inserted += inserted
                    try:
                        backfill(db, "dingtalk", cid, since, until, effective_page_limit,
                                 cfg.page_delay_ms, store_batch)
                    except (ValueError, sync_dingtalk.DWSCLIError, subprocess.TimeoutExpired) as exc:
                        if since or until:
                            raise
                        cutoff = _now_str()
                        checked = verify_dingtalk_ascending(db, cid, cutoff, cfg.page_delay_ms, store_batch)
                        if not checked:
                            raise ValueError("反向翻页异常，正向接口返回空，无法独立确认空会话") from exc
                        log(f"[钉钉] 正向读取抵达末页，并核对了 {checked} 个消息 ID")
                    db.mark_conversation_synced("dingtalk", cid)
                    continue
                msgs = sync_dingtalk.list_conversation_messages(
                    conversation_id=cid,
                    since=since,
                    until=until,
                    page_limit=effective_page_limit,
                    page_delay_ms=cfg.page_delay_ms,
                )
                if msgs:
                    fetched, inserted = db.upsert_messages(
                        msgs,
                        conversation_name_map={("dingtalk", cid): cname},
                    )
                    summary.messages_fetched += fetched
                    summary.messages_inserted += inserted
                    _refresh_dingtalk_ties(db, msgs, log)
                else:
                    db.mark_conversation_synced("dingtalk", cid)
            except Exception as exc:
                err = f"dingtalk:{cid} ({cname}): {exc}"
                summary.errors.append(err)
                log(f"[钉钉] 会话失败: {err}")

        summary.status = "partial" if summary.errors else "success"
    except Exception as exc:
        summary.errors.append(f"dingtalk: {exc}")
        summary.status = "failed"
    finally:
        db.finish_sync_run(
            run_id=run_id,
            status=summary.status,
            conversations_scanned=summary.conversations_scanned,
            messages_fetched=summary.messages_fetched,
            messages_inserted=summary.messages_inserted,
            errors=summary.errors,
        )

    return summary


def sync_all(
    db: ArchiveDB,
    cfg: AppConfig,
    platform: str = "all",
    mode: str = "incremental",
    since: str | None = None,
    until: str | None = None,
    chat_id: str | None = None,
    max_chats: int | None = None,
    page_limit: int | None = None,
    download_media: bool | None = None,
    progress: ProgressCallback | None = None,
) -> list[SyncSummary]:
    results: list[SyncSummary] = []
    targets = ["feishu", "dingtalk"] if platform == "all" else [platform]
    should_dl_media = cfg.download_media if download_media is None else download_media
    for target in targets:
        if target == "feishu":
            summary = sync_feishu_platform(
                db=db,
                cfg=cfg,
                mode=mode,
                since=since,
                until=until,
                chat_id=chat_id,
                max_chats=max_chats,
                page_limit=page_limit,
                progress=progress,
            )
        elif target == "dingtalk":
            summary = sync_dingtalk_platform(
                db=db,
                cfg=cfg,
                mode=mode,
                since=since,
                until=until,
                chat_id=chat_id,
                max_chats=max_chats,
                page_limit=page_limit,
                progress=progress,
            )
        else:
            raise ValueError(f"Unsupported platform: {target}")

        if should_dl_media and summary.status != "failed":
            ms = download_pending_attachments(
                db=db,
                cfg=cfg,
                platform=target,
                conversation_id=chat_id,
                retry_failed=False,
                progress=progress,
            )
            summary.media_downloaded = ms.downloaded
            summary.media_failed = ms.failed
            if not chat_id and max_chats is None:
                try:
                    avatars = refresh_if_due(cfg, target)
                    if avatars and progress:
                        progress(f"{target} 已缓存 {avatars} 个发送者头像")
                except (OSError, ImportError, ValueError) as exc:
                    if progress:
                        progress(f"{target} 头像补拉失败：{exc}")
        results.append(summary)
    return results


def sync_media(
    db: ArchiveDB,
    cfg: AppConfig,
    platform: str = "all",
    chat_id: str | None = None,
    retry_failed: bool = False,
    limit: int | None = None,
    progress: ProgressCallback | None = None,
) -> MediaSyncSummary:
    return download_pending_attachments(
        db=db,
        cfg=cfg,
        platform=None if platform == "all" else platform,
        conversation_id=chat_id,
        retry_failed=retry_failed,
        limit=limit,
        progress=progress,
    )
