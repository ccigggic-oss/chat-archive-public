"""ThreadingHTTPServer serving the chat-archive REST API and static Web UI."""

from __future__ import annotations

import gzip
import json
from concurrent.futures import Future
from functools import lru_cache
import logging
import mimetypes
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, unquote, urlparse

from ..avatars import avatar_path
from ..config import AppConfig
from .. import ai_profile as ai_profile_mod
from .. import contacts as contacts_mod
from .. import extract as extract_mod
from ..db import ArchiveDB, now_iso
from ..exporter import export_markdown
from ..sync_engine import sync_all, sync_media

STATIC_DIR = Path(__file__).resolve().parent / "static"


@lru_cache(maxsize=256)
def ding_file_page(resource_key: str) -> str:
    result = subprocess.run(["dws", "drive", "+inspect", "--node", resource_key],
                            capture_output=True, timeout=30, check=True)
    info = json.loads(result.stdout)["data"]["data"]["file"]
    url = info["docUrl"]
    parsed = urlparse(url)
    if parsed.scheme != "https" or parsed.netloc != "alidocs.dingtalk.com":
        raise ValueError("Invalid DingTalk document link")
    return url


class SyncManager:
    """Thread-safe background sync state tracker."""

    def __init__(self, cfg: AppConfig, invalidate: Callable[[bool], None]) -> None:
        self.cfg = cfg
        self.invalidate = invalidate
        self._lock = threading.RLock()
        self.running = False
        self.started_at = ""
        self.finished_at = ""
        self.logs: list[str] = []
        self.last_result: list[dict[str, Any]] = []
        self.last_error = ""

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.running,
                "started_at": self.started_at,
                "finished_at": self.finished_at,
                "logs": list(self.logs[-50:]),
                "last_result": list(self.last_result),
                "last_error": self.last_error,
            }

    def start(
        self,
        platform: str = "all",
        mode: str = "incremental",
        since: str | None = None,
        until: str | None = None,
        chat_id: str | None = None,
    ) -> tuple[bool, dict[str, Any]]:
        with self._lock:
            if self.running:
                return False, self.status()
            self.invalidate(False)
            self.running = True
            self.started_at = now_iso()
            self.finished_at = ""
            self.logs = [f"开始同步 ({platform} / {mode})..."]
            self.last_result = []
            self.last_error = ""

        def _worker() -> None:
            def _progress(msg: str) -> None:
                with self._lock:
                    self.logs.append(msg)
                    if len(self.logs) > 200:
                        self.logs = self.logs[-200:]

            try:
                with ArchiveDB(self.cfg.db_path) as db:
                    summaries = sync_all(
                        db=db,
                        cfg=self.cfg,
                        platform=platform,
                        mode=mode,
                        since=since,
                        until=until,
                        chat_id=chat_id,
                        progress=_progress,
                    )
                with self._lock:
                    self.last_result = [
                        {
                            "platform": s.platform,
                            "status": s.status,
                            "conversations_scanned": s.conversations_scanned,
                            "messages_fetched": s.messages_fetched,
                            "messages_inserted": s.messages_inserted,
                            "media_downloaded": s.media_downloaded,
                            "media_failed": s.media_failed,
                            "errors": s.errors,
                        }
                        for s in summaries
                    ]
                    self.logs.append("同步任务结束。")
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
                    self.logs.append(f"同步异常: {exc}")
            finally:
                with self._lock:
                    self.invalidate(True)
                    self.running = False
                    self.finished_at = now_iso()

        threading.Thread(target=_worker, daemon=True).start()
        return True, self.status()

    def start_media(
        self,
        platform: str = "all",
        chat_id: str | None = None,
        retry_failed: bool = False,
    ) -> tuple[bool, dict[str, Any]]:
        with self._lock:
            if self.running:
                return False, self.status()
            self.invalidate(False)
            self.running = True
            self.started_at = now_iso()
            self.finished_at = ""
            self.logs = [f"开始补拉媒体附件 ({platform})..."]
            self.last_result = []
            self.last_error = ""

        def _worker() -> None:
            def _progress(msg: str) -> None:
                with self._lock:
                    self.logs.append(msg)
                    if len(self.logs) > 200:
                        self.logs = self.logs[-200:]

            try:
                with ArchiveDB(self.cfg.db_path) as db:
                    ms = sync_media(
                        db=db,
                        cfg=self.cfg,
                        platform=platform,
                        chat_id=chat_id,
                        retry_failed=retry_failed,
                        progress=_progress,
                    )
                with self._lock:
                    self.last_result = [
                        {
                            "platform": platform,
                            "status": "partial" if ms.failed else "success",
                            "media_downloaded": ms.downloaded,
                            "media_failed": ms.failed,
                            "errors": ms.errors[:20],
                        }
                    ]
                    self.logs.append(
                        f"媒体补拉结束: 成功 {ms.downloaded}, 失败 {ms.failed}"
                    )
            except Exception as exc:
                with self._lock:
                    self.last_error = str(exc)
                    self.logs.append(f"媒体补拉异常: {exc}")
            finally:
                with self._lock:
                    self.invalidate(True)
                    self.running = False
                    self.finished_at = now_iso()

        threading.Thread(target=_worker, daemon=True).start()
        return True, self.status()


def create_server(cfg: AppConfig, host: str = "127.0.0.1", port: int = 8765) -> ThreadingHTTPServer:
    with ArchiveDB(cfg.db_path):
        pass

    dashboard_cache: dict[tuple[str, str, bool, str, str, bool], tuple[float, bytes]] = {}
    pending: dict[tuple[str, str, bool, str, str, bool], Future[bytes]] = {}
    contacts_cache: dict[tuple[str, str, str, str], tuple[float, bytes]] = {}
    cache_lock = threading.Lock()

    def invalidate_contacts() -> None:
        with cache_lock:
            contacts_cache.clear()

    def invalidate(prewarm: bool) -> None:
        with cache_lock:
            dashboard_cache.clear()
            pending.clear()
            contacts_cache.clear()
        contacts_mod.invalidate_interaction_cache()
        if prewarm:
            threading.Thread(target=warm_summaries, daemon=True).start()

    def cached_contacts_list(q: str, platform: str, sort: str, scope: str = "direct") -> bytes:
        key = (q, platform, sort, scope)
        now = time.monotonic()
        with cache_lock:
            for expired in [k for k, (exp, _) in contacts_cache.items() if exp <= now]:
                del contacts_cache[expired]
            hit = contacts_cache.get(key)
            if hit:
                return hit[1]
        with ArchiveDB(cfg.db_path, initialize=False) as db:
            res = contacts_mod.list_contacts(db, cfg, q=q, platform=platform, sort=sort, scope=scope)
        body = json.dumps(res, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        with cache_lock:
            contacts_cache[key] = (time.monotonic() + 120, body)
        return body

    def dashboard(platform: str, period: str, exclude: bool, since: str, until: str, include_hours: bool) -> bytes:
        key = (platform, period, exclude, since if period == "custom" else "", until if period == "custom" else "", include_hours)
        with cache_lock:
            now = time.monotonic()
            for expired in [k for k, (expiry, _) in dashboard_cache.items() if expiry <= now]:
                del dashboard_cache[expired]
            if key in dashboard_cache:
                return dashboard_cache[key][1]
            job = pending.get(key)
            owner = job is None
            if owner:
                job = pending[key] = Future()

        if not owner:
            return job.result()
        try:
            with ArchiveDB(cfg.db_path, initialize=False) as db:
                result = db.get_dashboard(*key)
            body = json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            with cache_lock:
                # Sync may have invalidated this generation while the query was running.
                if pending.get(key) is job:
                    dashboard_cache[key] = (time.monotonic() + 60, body)
            job.set_result(body)
            return body
        except Exception as exc:
            job.set_exception(exc)
            raise
        finally:
            with cache_lock:
                if pending.get(key) is job:
                    del pending[key]

    def warm_summaries() -> None:
        try:
            for exclude in (False, True):
                dashboard("all", "12m", exclude, "", "", False)
        except Exception:
            logging.exception("Dashboard warmup failed")
        try:
            with ArchiveDB(cfg.db_path, initialize=False) as db:
                contacts_mod.interaction_summary_by_sender(db, cfg)
        except Exception:
            logging.exception("Contacts interaction warmup failed")

    sync_mgr = SyncManager(cfg, invalidate)

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _send_json(self, payload: Any, status: int = HTTPStatus.OK) -> None:
            body = payload if isinstance(payload, bytes) else json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self._send_body(body, "application/json; charset=utf-8", status, "no-store")

        def _send_body(self, body: bytes, content_type: str, status: int, cache: str, etag: str = "") -> None:
            compressible = content_type.startswith(("application/json", "application/javascript", "text/"))
            gzip_ok = self.headers.get("Accept-Encoding", "")
            compressed = compressible and len(body) >= 1024 and any(
                token.strip().lower() == "gzip" for token in gzip_ok.split(",")
            )
            if compressed:
                body = gzip.compress(body, compresslevel=1, mtime=0)
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", cache)
            if etag:
                self.send_header("ETag", etag)
            if compressible:
                self.send_header("Vary", "Accept-Encoding")
            if compressed:
                self.send_header("Content-Encoding", "gzip")
            self.end_headers()
            self.wfile.write(body)

        def _send_static(self, rel_path: str) -> None:
            target = (STATIC_DIR / rel_path).resolve()
            if not str(target).startswith(str(STATIC_DIR.resolve())) or not target.is_file():
                self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
                return
            content_type, _ = mimetypes.guess_type(str(target))
            stat = target.stat()
            etag = f'W/"{stat.st_mtime_ns:x}-{stat.st_size:x}"'
            if etag in (tag.strip() for tag in self.headers.get("If-None-Match", "").split(",")):
                self.send_response(HTTPStatus.NOT_MODIFIED)
                self.send_header("ETag", etag)
                self.send_header("Vary", "Accept-Encoding")
                self.send_header("Cache-Control", "private, no-cache")
                self.end_headers()
                return
            if content_type and (content_type.startswith("text/") or content_type == "application/javascript"):
                content_type += "; charset=utf-8"
            self._send_body(target.read_bytes(), content_type or "application/octet-stream",
                            HTTPStatus.OK, "private, no-cache", etag)

        def _send_media(self, rel_path: str) -> None:
            media_root = cfg.media_dir.resolve()
            decoded = unquote(rel_path).lstrip("/")
            target = (media_root / decoded).resolve()
            if not target.is_relative_to(media_root) or not target.is_file():
                self._send_json({"error": "Media not found"}, status=HTTPStatus.NOT_FOUND)
                return

            file_size = target.stat().st_size
            content_type, _ = mimetypes.guess_type(str(target))
            content_type = content_type or "application/octet-stream"
            range_header = self.headers.get("Range")

            start = 0
            end = file_size - 1
            status = HTTPStatus.OK
            if range_header and range_header.startswith("bytes=") and file_size > 0:
                spec = range_header[6:].split(",")[0].strip()
                parts = spec.split("-", 1)
                try:
                    if parts[0]:
                        start = int(parts[0])
                        end = int(parts[1]) if parts[1] else file_size - 1
                    else:
                        suffix = int(parts[1])
                        start = max(0, file_size - suffix)
                        end = file_size - 1
                    start = max(0, min(start, file_size - 1))
                    end = max(start, min(end, file_size - 1))
                    status = HTTPStatus.PARTIAL_CONTENT
                except ValueError:
                    start, end, status = 0, file_size - 1, HTTPStatus.OK

            length = max(0, end - start + 1) if file_size > 0 else 0
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(length))
            self.send_header("Cache-Control", "public, max-age=3600")
            if status == HTTPStatus.PARTIAL_CONTENT:
                self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
            self.end_headers()

            if length > 0:
                with target.open("rb") as f:
                    f.seek(start)
                    remaining = length
                    while remaining > 0:
                        chunk = f.read(min(65536, remaining))
                        if not chunk:
                            break
                        try:
                            self.wfile.write(chunk)
                        except BrokenPipeError:
                            break
                        remaining -= len(chunk)

        def _read_json_body(self) -> dict[str, Any]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            if length <= 0:
                return {}
            raw = self.rfile.read(length)
            try:
                data = json.loads(raw.decode("utf-8"))
                return data if isinstance(data, dict) else {}
            except json.JSONDecodeError:
                return {}

        def do_GET(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            qs = parse_qs(parsed.query)

            def _get(name: str, default: str = "") -> str:
                vals = qs.get(name)
                return vals[0] if vals else default

            def _get_int(name: str, default: int) -> int:
                try:
                    return int(_get(name, str(default)))
                except ValueError:
                    return default

            if path == "/" or path == "/index.html":
                self._send_static("index.html")
                return
            if path.startswith("/static/"):
                self._send_static(path[len("/static/"):])
                return
            if path.startswith("/media/"):
                self._send_media(path[len("/media/"):])
                return

            if path == "/api/attachment/open":
                with ArchiveDB(cfg.db_path, initialize=False) as db:
                    row = db.conn.execute("""SELECT resource_key FROM attachments WHERE id=?
                                             AND platform='dingtalk' AND resource_type='fileId'""",
                                          (_get_int("id", -1),)).fetchone()
                if row is None:
                    self.send_error(404)
                    return
                try:
                    url = ding_file_page(row["resource_key"])
                except (OSError, subprocess.SubprocessError, KeyError, TypeError, ValueError):
                    self._send_json({"error": "钉盘暂未返回可打开的文件链接，请在钉钉客户端查看。"}, status=HTTPStatus.BAD_GATEWAY)
                    return
                self.send_response(HTTPStatus.FOUND)
                self.send_header("Location", url)
                self.send_header("Cache-Control", "no-store")
                self.end_headers()
                return

            if path == "/api/dashboard/breakdown":
                since = _get("since", "").strip()
                until = _get("until", "").strip()
                plat = _get("platform", "all") or "all"
                exclude = _get("exclude_bots", "0") == "1"
                hour_raw = _get("hour", "").strip()
                hour_val = int(hour_raw) if hour_raw.isdigit() and 0 <= int(hour_raw) <= 23 else None
                try:
                    with ArchiveDB(cfg.db_path, initialize=False) as db:
                        data = contacts_mod.period_breakdown(
                            db, cfg,
                            since=since, until=until,
                            platform=plat, exclude_bots=exclude,
                            hour=hour_val,
                        )
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                else:
                    self._send_json(data)
                return

            if path == "/api/dashboard":
                try:
                    flag = _get("exclude_bots", "0")
                    if flag not in ("0", "1"):
                        raise ValueError("Invalid exclude_bots")
                    body = dashboard(_get("platform", "all"), _get("range", "12m"), flag == "1",
                                     _get("since", ""), _get("until", ""), _get("detail") != "summary")
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                else:
                    self._send_json(body)
                return

            if path == "/api/stats":
                with ArchiveDB(cfg.db_path, initialize=False) as db:
                    stats = db.get_stats()
                stats["sync"] = sync_mgr.status()
                self._send_json(stats)
                return

            if path == "/api/sync/status":
                self._send_json(sync_mgr.status())
                return

            if path == "/api/labels":
                with ArchiveDB(cfg.db_path, initialize=False) as db:
                    rows = db.conn.execute(
                        "SELECT platform,label_id,name FROM chat_labels ORDER BY platform,name"
                    ).fetchall()
                self._send_json({"items": [dict(row) for row in rows]})
                return

            if path == "/api/conversations":
                with ArchiveDB(cfg.db_path, initialize=False) as db:
                    items = db.list_conversations(
                        platform=_get("platform", "all"),
                        chat_type=_get("chat_type", "all"),
                        query=_get("q", "").strip() or None,
                        label=_get("label", ""),
                        only_with_messages=_get("non_empty", "0") in ("1", "true", "yes"),
                        limit=min(1000, max(1, _get_int("limit", 300))),
                        offset=max(0, _get_int("offset", 0)),
                    )
                for item in items:
                    if not cfg.should_sync_conversation(item["platform"], item["conversation_id"],
                                                        item["name"], bool(item["is_bot_chat"])):
                        item["history_status"] = "excluded"
                self._send_json({"items": items, "count": len(items)})
                return

            def message_snapshot(db):
                value = _get_int("snapshot_id", -1)
                if value >= 0:
                    return value
                return db.conn.execute("SELECT coalesce(max(id),0) FROM messages").fetchone()[0]

            if path == "/api/messages":
                platform = _get("platform")
                cid = _get("conversation_id")
                if platform not in ("feishu", "dingtalk") or not cid:
                    self._send_json(
                        {"error": "platform and conversation_id are required"},
                        status=HTTPStatus.BAD_REQUEST,
                    )
                    return
                with ArchiveDB(cfg.db_path, initialize=False) as db:
                    conv = db.get_conversation(platform, cid)
                    if conv and not cfg.should_sync_conversation(platform, cid, conv["name"], bool(conv["is_bot_chat"])):
                        conv["history_status"] = "excluded"
                    snapshot_id = message_snapshot(db)
                    data = db.get_messages(
                        snapshot_id=snapshot_id,
                        platform=platform,
                        conversation_id=cid,
                        since=_get("since") or None,
                        until=_get("until") or None,
                        limit=min(500, max(1, _get_int("limit", 200))),
                        offset=max(0, _get_int("offset", 0)),
                        order=_get("order", "asc"),
                        around=_get("around") or None,
                    )
                data["snapshot_id"] = snapshot_id
                data["conversation"] = conv
                owner_ids = cfg.owner_sender_ids.get(platform, [])
                avatars = {}
                for uid in {m["sender_id"] for m in data["items"] if m["sender_id"]}:
                    path = avatar_path(platform, uid)
                    if (cfg.media_dir / path).is_file():
                        avatars[uid] = path.as_posix()
                for item in data["items"]:
                    item["avatar_path"] = avatars.get(item["sender_id"], "")
                    item["is_self"] = bool(item["sender_id"] and item["sender_id"] in owner_ids)
                self._send_json(data)
                return

            if path == "/api/search":
                with ArchiveDB(cfg.db_path, initialize=False) as db:
                    snapshot_id = message_snapshot(db)
                    data = db.search_messages(
                        snapshot_id=snapshot_id,
                        query=_get("q", ""),
                        platform=_get("platform", "all"),
                        conversation_id=_get("conversation_id") or None,
                        sender=_get("sender") or None,
                        exclude_bots=_get("exclude_bots") == "1",
                        exact_sender=_get("exact_sender") == "1",
                        since=_get("since") or None,
                        until=_get("until") or None,
                        limit=min(200, max(1, _get_int("limit", 60))),
                        offset=max(0, _get_int("offset", 0)),
                        include_attachments=_get("attachments", "1") != "0",
                    )
                data["snapshot_id"] = snapshot_id
                self._send_json(data)
                return

            if path == "/api/attachment/text":
                att_id = _get_int("id", -1)
                with ArchiveDB(cfg.db_path, initialize=False) as db:
                    row = db.conn.execute(
                        """
                        SELECT a.id, a.file_name, a.kind, a.local_path,
                               t.status, t.engine, t.text
                        FROM attachments a
                        JOIN attachment_texts t ON t.attachment_id = a.id
                        WHERE a.id = ?
                        """,
                        (att_id,),
                    ).fetchone()
                if row is None:
                    self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)
                    return
                self._send_json(dict(row))
                return

            if path == "/api/extract/status":
                with ArchiveDB(cfg.db_path, initialize=False) as db:
                    st = extract_mod.extraction_status(db)
                self._send_json(st)
                return

            if path == "/api/contacts":
                q = _get("q", "").strip()
                plat = _get("platform", "all") or "all"
                sort = _get("sort", "messages") or "messages"
                scope = _get("scope", "direct") or "direct"
                self._send_json(cached_contacts_list(q, plat, sort, scope))
                return

            if path == "/api/contacts/suggestions":
                with ArchiveDB(cfg.db_path, initialize=False) as db:
                    items = contacts_mod.merge_suggestions(db, cfg)
                self._send_json({"items": items})
                return

            if path == "/api/contacts/profile":
                key = _get("key", "").strip()
                range_key = _get("range", "all") or "all"
                scope = _get("scope", "all") or "all"
                try:
                    with ArchiveDB(cfg.db_path, initialize=False) as db:
                        data = contacts_mod.profile(db, cfg, key=key, range_key=range_key, scope=scope)
                        data["analysis"] = ai_profile_mod.get_cached_analysis(db, data["key"], range_key, scope)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                except LookupError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
                else:
                    self._send_json(data)
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

        def do_POST(self) -> None:
            parsed = urlparse(self.path)
            path = parsed.path
            body = self._read_json_body()

            if path == "/api/sync":
                started, st = sync_mgr.start(
                    platform=str(body.get("platform") or "all"),
                    mode=str(body.get("mode") or "incremental"),
                    since=body.get("since") or None,
                    until=body.get("until") or None,
                    chat_id=body.get("chat_id") or None,
                )
                self._send_json(
                    {"started": started, "sync": st},
                    status=HTTPStatus.ACCEPTED if started else HTTPStatus.CONFLICT,
                )
                return

            if path == "/api/sync-media":
                started, st = sync_mgr.start_media(
                    platform=str(body.get("platform") or "all"),
                    chat_id=body.get("chat_id") or None,
                    retry_failed=bool(body.get("retry_failed", False)),
                )
                self._send_json(
                    {"started": started, "sync": st},
                    status=HTTPStatus.ACCEPTED if started else HTTPStatus.CONFLICT,
                )
                return

            if path == "/api/export":
                with ArchiveDB(cfg.db_path, initialize=False) as db:
                    res = export_markdown(
                        db=db,
                        output_dir=cfg.export_dir,
                        platform=body.get("platform") or None,
                        conversation_id=body.get("conversation_id") or None,
                        since=body.get("since") or None,
                        until=body.get("until") or None,
                        by_month=bool(body.get("by_month", False)),
                        media_dir=cfg.media_dir,
                    )
                self._send_json(res)
                return

            if path == "/api/contacts/note":
                key = str(body.get("key") or "").strip()
                try:
                    with ArchiveDB(cfg.db_path, initialize=False) as db:
                        saved = contacts_mod.save_note(db, key, body)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                else:
                    invalidate_contacts()
                    self._send_json({"note": saved})
                return

            if path == "/api/contacts/merge":
                target_key = str(body.get("target_key") or "").strip()
                source_key = str(body.get("source_key") or "").strip()
                try:
                    with ArchiveDB(cfg.db_path, initialize=False) as db:
                        res = contacts_mod.merge(db, target_key, source_key)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                else:
                    invalidate_contacts()
                    self._send_json(res)
                return

            if path == "/api/contacts/unmerge":
                plat = str(body.get("platform") or "").strip()
                sid = str(body.get("sender_id") or "").strip()
                try:
                    with ArchiveDB(cfg.db_path, initialize=False) as db:
                        res = contacts_mod.unmerge(db, plat, sid)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                else:
                    invalidate_contacts()
                    self._send_json(res)
                return

            if path == "/api/contacts/analyze":
                key = str(body.get("key") or "").strip()
                range_key = str(body.get("range") or "all").strip()
                scope = str(body.get("scope") or "direct").strip()
                try:
                    with ArchiveDB(cfg.db_path, initialize=False) as db:
                        analysis = ai_profile_mod.analyze_contact(db, cfg, key=key, range_key=range_key, scope=scope)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_REQUEST)
                except LookupError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.NOT_FOUND)
                except RuntimeError as exc:
                    self._send_json({"error": str(exc)}, status=HTTPStatus.BAD_GATEWAY)
                else:
                    self._send_json({"analysis": analysis})
                return

            self._send_json({"error": "Not found"}, status=HTTPStatus.NOT_FOUND)

    return ThreadingHTTPServer((host, port), Handler)


def run_server(cfg: AppConfig, host: str = "127.0.0.1", port: int = 8765) -> None:
    server = create_server(cfg, host=host, port=port)
    print(f"Chat Archive Web UI 已启动: http://{host}:{port}", flush=True)
    print(f"数据库: {cfg.db_path}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止服务。")
    finally:
        server.server_close()
