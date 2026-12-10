"""Media & attachment extraction and downloader for Feishu (lark-cli) and DingTalk (dws)."""

from __future__ import annotations

import hashlib
from html import unescape
import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs

from .config import AppConfig
from .db import ArchiveDB
from .asset_runs import asset_run

ProgressCallback = Callable[[str], None]

_FS_IMG_RE = re.compile(r"\b(img_(?:v\d+_)?[A-Za-z0-9_-]{8,})\b")
_FS_FILE_RE = re.compile(r"\b(file_(?:v\d+_)?[A-Za-z0-9_-]{8,})\b")
_FS_FILE_LABEL_RE = re.compile(r"\[(?:File|Media|Video|Audio):\s*([^\]]+?)\s*\((file_[^)]+)\)\]", re.IGNORECASE)

_DT_MEDIA_RE = re.compile(r"mediaId=([^\s)\]]+)")
_DT_FILE_RE = re.compile(r"fileId[:=]\s*([A-Za-z0-9_-]{8,})")
_UNSAFE_PATH_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')

_IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg", ".ico", ".avif", ".heic"}
_VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".webm", ".mkv", ".avi", ".flv", ".wmv", ".3gp"}
_AUDIO_EXTS = {".mp3", ".wav", ".ogg", ".opus", ".m4a", ".aac", ".amr", ".flac", ".wma"}


@dataclass
class MediaSyncSummary:
    scanned_messages: int = 0
    registered: int = 0
    attempted: int = 0
    downloaded: int = 0
    skipped: int = 0
    failed: int = 0
    total_bytes: int = 0
    errors: list[str] = field(default_factory=list)


def _safe_segment(value: str, fallback: str = "item", max_len: int = 64) -> str:
    cleaned = _UNSAFE_PATH_RE.sub("_", (value or "").strip()).strip(". ")
    if not cleaned:
        cleaned = fallback
    return cleaned[:max_len]


def _short_hash(value: str) -> str:
    return hashlib.sha1(value.encode("utf-8", errors="ignore")).hexdigest()[:10]


def _sniff_extension_and_mime(file_path: Path) -> tuple[str, str]:
    """Detect extension & MIME type from filename first, then magic bytes."""
    ext = file_path.suffix.lower()
    mime, _ = mimetypes.guess_type(file_path.name)

    try:
        with file_path.open("rb") as f:
            head = f.read(32)
    except OSError:
        head = b""

    magic_ext = ""
    magic_mime = ""
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        magic_ext, magic_mime = ".png", "image/png"
    elif head.startswith(b"\xff\xd8\xff"):
        magic_ext, magic_mime = ".jpg", "image/jpeg"
    elif head.startswith((b"GIF87a", b"GIF89a")):
        magic_ext, magic_mime = ".gif", "image/gif"
    elif head.startswith(b"RIFF") and head[8:12] == b"WEBP":
        magic_ext, magic_mime = ".webp", "image/webp"
    elif head.startswith(b"RIFF") and head[8:12] == b"WAVE":
        magic_ext, magic_mime = ".wav", "audio/wav"
    elif head.startswith(b"OggS"):
        magic_ext, magic_mime = ".ogg", "audio/ogg"
    elif head.startswith(b"#!AMR"):
        magic_ext, magic_mime = ".amr", "audio/amr"
    elif head.startswith(b"%PDF-"):
        magic_ext, magic_mime = ".pdf", "application/pdf"
    elif len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"qt  ",):
            magic_ext, magic_mime = ".mov", "video/quicktime"
        elif brand in (b"M4A ",):
            magic_ext, magic_mime = ".m4a", "audio/mp4"
        else:
            magic_ext, magic_mime = ".mp4", "video/mp4"
    elif head.startswith(b"\x1a\x45\xdf\xa3"):
        magic_ext, magic_mime = ".webm", "video/webm"
    elif head.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2")):
        magic_ext, magic_mime = ".mp3", "audio/mpeg"

    final_ext = ext or magic_ext
    if magic_mime and (not mime or mime == "application/octet-stream"):
        final_mime = magic_mime
    else:
        final_mime = mime or magic_mime or "application/octet-stream"
    return final_ext, final_mime


def _infer_kind(ext: str, mime: str, hint: str = "file") -> str:
    low_ext = (ext or "").lower()
    low_mime = (mime or "").lower()
    if low_ext in _IMAGE_EXTS or low_mime.startswith("image/"):
        return "image"
    if low_ext in _VIDEO_EXTS or low_mime.startswith("video/"):
        return "video"
    if low_ext in _AUDIO_EXTS or low_mime.startswith("audio/"):
        return "audio"
    low_hint = (hint or "").lower()
    if low_hint in ("image", "video", "audio", "file"):
        return low_hint
    if low_hint in ("media",):
        return "video"
    return "file"


def _parse_raw_dict(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def extract_feishu_attachments(msg: dict[str, Any]) -> list[dict[str, Any]]:
    if msg.get("deleted"):
        return []
    cid = str(msg.get("conversation_id") or "")
    mid = str(msg.get("message_id") or "")
    if not cid or not mid:
        return []

    msg_type = str(msg.get("msg_type") or "text").lower()
    if msg_type == "sticker":
        # Feishu API does not support downloading stickers via message resources endpoint
        return []

    content = str(msg.get("content") or "")
    raw = _parse_raw_dict(msg.get("raw_json") or msg.get("raw"))
    raw_content = str(raw.get("content") or "")
    search_blob = f"{content}\n{raw_content}"

    # Collect explicit filename labels if present
    name_by_key: dict[str, str] = {}
    for fname, fkey in _FS_FILE_LABEL_RE.findall(search_blob):
        name_by_key[fkey] = fname.strip()

    # Check if raw content itself is JSON containing file_name/image_key/file_key
    for candidate in (content, raw_content):
        s = candidate.strip()
        if s.startswith("{") and s.endswith("}"):
            try:
                obj = json.loads(s)
                if isinstance(obj, dict):
                    fk = obj.get("file_key")
                    fn = obj.get("file_name")
                    if fk and fn:
                        name_by_key[str(fk)] = str(fn)
            except json.JSONDecodeError:
                pass

    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    for img_key in _FS_IMG_RE.findall(search_blob):
        if img_key in seen:
            continue
        seen.add(img_key)
        found.append(
            {
                "platform": "feishu",
                "conversation_id": cid,
                "message_id": mid,
                "resource_key": img_key,
                "resource_type": "image",
                "kind": "image",
                "file_name": "",
            }
        )

    for file_key in _FS_FILE_RE.findall(search_blob):
        if file_key in seen:
            continue
        seen.add(file_key)
        fname = name_by_key.get(file_key, "")
        ext = Path(fname).suffix.lower() if fname else ""
        if msg_type in ("media", "video"):
            hint = "video"
        elif msg_type == "audio":
            hint = "audio"
        else:
            hint = "file"
        kind = _infer_kind(ext, "", hint=hint)
        found.append(
            {
                "platform": "feishu",
                "conversation_id": cid,
                "message_id": mid,
                "resource_key": file_key,
                "resource_type": "file",
                "kind": kind,
                "file_name": fname,
            }
        )

    return found


def _infer_dt_kind_from_text(text: str) -> str:
    if "[图片" in text:
        return "image"
    if "[视频" in text:
        return "video"
    if "[语音" in text:
        return "audio"
    return "file"


def _dt_folder_key(key: str) -> bool:
    # Some CLI versions include the rest of the share URL in resourceId.
    tail = unescape(key).partition("&")[2]
    return "folder" in parse_qs(tail).get("type", [])


def _dt_folder_ids(text: str) -> set[str]:
    if "folder" not in text:
        return set()
    ids = set()
    for query in re.findall(r"(?:https?://qr\.dingtalk\.com|dingtalk://dingtalkclient)/page/yunpan\?([^\s\)\]<>\"']+)", unescape(text), re.I):
        params = parse_qs(query)
        if "folder" in params.get("type", []):
            ids.update(params.get("fileId", []))
    return ids


def extract_dingtalk_attachments(msg: dict[str, Any]) -> list[dict[str, Any]]:
    if msg.get("deleted"):
        return []
    cid = str(msg.get("conversation_id") or "")
    mid = str(msg.get("message_id") or "")
    if not cid or not mid:
        return []

    content = str(msg.get("content") or "")
    raw = _parse_raw_dict(msg.get("raw_json") or msg.get("raw"))
    text = str(raw.get("text") or content or "")
    refs = raw.get("resourceRefs")
    folder_ids = _dt_folder_ids(text)

    found: list[dict[str, Any]] = []
    seen: set[str] = set()

    children = raw.get("forwarded") or raw.get("forwardMessages") or []
    for child in children:
        if not isinstance(child, dict):
            continue
        child_raw = dict(child, resourceRefs=child.get("resourceRefs") or child.get("resources"))
        child_attachments = extract_dingtalk_attachments({
            "conversation_id": cid, "message_id": mid, "content": child.get("content"),
            "raw": child_raw,
        })
        for item in child_attachments:
            if item["resource_key"] not in seen:
                found.append(item)
                seen.add(item["resource_key"])

    if isinstance(refs, list) and refs:
        # DingTalk single-image messages often carry two resourceRefs pointing to the same image:
        # one "$iw..." (no contentType) and one "@lQLP..." (contentType="image").
        # Keep the one with explicit contentType="image" to avoid downloading duplicates.
        normalized_refs: list[dict[str, Any]] = []
        for ref in refs:
            if not isinstance(ref, dict):
                continue
            dl_args = ((ref.get("download") or {}).get("arguments") or {}) if isinstance(ref.get("download"), dict) else {}
            rkey = str(ref.get("resourceId") or dl_args.get("resource-id") or "").strip()
            if not rkey:
                continue
            rtype = str(ref.get("resourceIdType") or ref.get("type") or dl_args.get("type") or "mediaId").strip()
            if rtype not in ("mediaId", "fileId"):
                rtype = "fileId" if "file" in rtype.lower() else "mediaId"
            ctype = str(ref.get("contentType") or ref.get("resourceType") or "").strip().lower()
            fname = str(ref.get("name") or "").strip()
            if "folder" in (ctype, ref.get("type"), ref.get("resourceIdType")):
                continue
            if rtype == "fileId" and (rkey in folder_ids or ("&" in rkey and _dt_folder_key(rkey))):
                continue
            normalized_refs.append(
                {
                    "resource_key": rkey,
                    "resource_type": rtype,
                    "content_type": ctype,
                    "file_name": fname,
                }
            )

        if (
            len(normalized_refs) == 2
            and all(r["resource_type"] == "mediaId" for r in normalized_refs)
            and text.count("[图片") <= 1
        ):
            r0, r1 = normalized_refs
            if (r0["resource_key"].startswith("$") and r1["resource_key"].startswith("@")) or (
                r1["resource_key"].startswith("$") and r0["resource_key"].startswith("@")
            ):
                preferred = r0 if r0["content_type"] else r1
                normalized_refs = [preferred]

        for ref in normalized_refs:
            rkey = ref["resource_key"]
            if rkey in seen:
                if ref["file_name"]:
                    for item in found:
                        if item["resource_key"] == rkey and not item["file_name"]:
                            item["file_name"] = ref["file_name"]
                continue
            seen.add(rkey)
            fname = ref["file_name"]
            ext = Path(fname).suffix.lower() if fname else ""
            hint = ref["content_type"] or _infer_dt_kind_from_text(text)
            kind = _infer_kind(ext, "", hint=hint)
            found.append(
                {
                    "platform": "dingtalk",
                    "conversation_id": cid,
                    "message_id": mid,
                    "resource_key": rkey,
                    "resource_type": ref["resource_type"],
                    "kind": kind,
                    "file_name": fname,
                }
            )
        return found

    # Fallback: parse from message text when resourceRefs is absent
    for mkey in _DT_MEDIA_RE.findall(text):
        if mkey in seen:
            continue
        seen.add(mkey)
        found.append(
            {
                "platform": "dingtalk",
                "conversation_id": cid,
                "message_id": mid,
                "resource_key": mkey,
                "resource_type": "mediaId",
                "kind": _infer_dt_kind_from_text(text),
                "file_name": "",
            }
        )
    for fkey in _DT_FILE_RE.findall(text):
        if fkey in seen or fkey in folder_ids:
            continue
        seen.add(fkey)
        found.append(
            {
                "platform": "dingtalk",
                "conversation_id": cid,
                "message_id": mid,
                "resource_key": fkey,
                "resource_type": "fileId",
                "kind": "file",
                "file_name": "",
            }
        )
    return found


def extract_attachments_from_message(msg: dict[str, Any]) -> list[dict[str, Any]]:
    platform = str(msg.get("platform") or "")
    if platform == "feishu":
        return extract_feishu_attachments(msg)
    if platform == "dingtalk":
        return extract_dingtalk_attachments(msg)
    return []


def _prune_folder_downloads(db: ArchiveDB, conversation_id: str | None = None) -> int:
    sql = """SELECT id, resource_key FROM attachments WHERE platform='dingtalk'
             AND resource_type='fileId' AND local_path='' AND status IN ('pending','failed','skipped')
             AND resource_key LIKE '%&%type=folder%'"""
    params = ()
    if conversation_id:
        sql += " AND conversation_id=?"
        params = (conversation_id,)
    ids = [(row["id"],) for row in db.conn.execute(sql, params) if _dt_folder_key(row["resource_key"])]
    with db.conn:
        db.conn.executemany("DELETE FROM attachments WHERE id=? AND local_path='' AND status!='downloaded'", ids)
    return len(ids)


def scan_and_register_attachments(
    db: ArchiveDB,
    platform: str | None = None,
    conversation_id: str | None = None,
) -> tuple[int, int]:
    """Scan stored messages and register all discovered attachments into SQLite."""
    if platform in (None, "all", "dingtalk"):
        _prune_folder_downloads(db, conversation_id)
    rows = db.list_messages_for_media_scan(platform=platform, conversation_id=conversation_id)
    discovered: list[dict[str, Any]] = []
    for row in rows:
        discovered.extend(extract_attachments_from_message(row))
    inserted = db.upsert_attachments(discovered) if discovered else 0
    return len(rows), inserted


def _parse_cli_json(stdout: str) -> dict[str, Any]:
    text = (stdout or "").strip()
    idx = text.find("{")
    if idx == -1:
        return {}
    try:
        data = json.loads(text[idx:])
        return data if isinstance(data, dict) else {}
    except json.JSONDecodeError:
        return {}


def _relative_to_base(path: Path, base_dir: Path) -> str:
    try:
        return path.resolve().relative_to(base_dir.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _download_feishu_resource(
    att: dict[str, Any],
    cfg: AppConfig,
    tmp_dir: Path,
) -> Path:
    rel_tmp = _relative_to_base(tmp_dir, cfg.base_dir)
    if att.get("file_name"):
        out_rel = f"{rel_tmp}/{_safe_segment(att['file_name'], fallback='file', max_len=120)}"
    else:
        out_rel = f"{rel_tmp}/{_safe_segment(att['resource_key'], fallback='res', max_len=80)}"

    cmd = [
        "lark-cli",
        "im",
        "+messages-resources-download",
        "--as",
        "user",
        "--message-id",
        str(att["message_id"]),
        "--file-key",
        str(att["resource_key"]),
        "--type",
        "image" if att["resource_type"] == "image" else "file",
        "--output",
        out_rel,
    ]
    env = dict(os.environ)
    env["LARK_CLI_NO_PROXY_WARN"] = "1"
    proc = subprocess.run(
        cmd,
        cwd=str(cfg.base_dir),
        capture_output=True,
        text=True,
        env=env,
        timeout=300,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        raise RuntimeError(f"lark-cli download failed (rc={proc.returncode}): {err[:300]}")

    payload = _parse_cli_json(proc.stdout)
    if payload.get("ok") is False:
        raise RuntimeError(f"lark-cli ok=false: {json.dumps(payload, ensure_ascii=False)[:300]}")

    saved_raw = (payload.get("data") or {}).get("saved_path")
    if saved_raw:
        saved = Path(saved_raw)
        if not saved.is_absolute():
            saved = (cfg.base_dir / saved).resolve()
        if saved.is_file():
            return saved

    files = [p for p in tmp_dir.iterdir() if p.is_file()]
    if files:
        return files[0]
    raise RuntimeError("lark-cli reported success but no file was written")


def _download_dingtalk_resource(
    att: dict[str, Any],
    cfg: AppConfig,
    tmp_dir: Path,
) -> Path:
    rel_tmp = _relative_to_base(tmp_dir, cfg.base_dir)
    rtype = str(att["resource_type"])

    cmd = [
        "dws",
        "chat",
        "+messages-resource-download",
        "--type",
        rtype,
        "--resource-id",
        str(att["resource_key"]),
        "--output",
        f"{rel_tmp}/",
        "--overwrite",
        "--timeout",
        "300",
        "-f",
        "json",
    ]
    if rtype == "mediaId":
        cmd.extend(
            [
                "--message-id",
                str(att["message_id"]),
                "--open-conversation-id",
                str(att["conversation_id"]),
            ]
        )

    proc = subprocess.run(
        cmd,
        cwd=str(cfg.base_dir),
        capture_output=True,
        text=True,
        timeout=360,
    )
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "").strip()
        details = _parse_cli_json(err).get("error") or {}
        if isinstance(details, dict):
            err = details.get("message") or details.get("cause") or err
        err = re.sub(r'https?://[^\s"<>]+', '[URL]', str(err))
        raise RuntimeError(f"dws download failed (rc={proc.returncode}): {err[:300]}")

    payload = _parse_cli_json(proc.stdout)
    if payload.get("success") is False:
        raise RuntimeError(f"dws success=false: {json.dumps(payload, ensure_ascii=False)[:300]}")

    # Check common output path fields from dws response
    for key in ("outputPath", "savedPath", "filePath", "path"):
        val = payload.get(key) or (payload.get("result") or {}).get(key) if isinstance(payload.get("result"), dict) else payload.get(key)
        if val:
            candidate = Path(str(val))
            if not candidate.is_absolute():
                candidate = (cfg.base_dir / candidate).resolve()
            if candidate.is_file():
                return candidate

    files = [p for p in tmp_dir.iterdir() if p.is_file()]
    if files:
        return files[0]
    raise RuntimeError("dws reported success but no file was written")


def _finalize_downloaded_file(
    downloaded_file: Path,
    att: dict[str, Any],
    dest_dir: Path,
    media_root: Path,
) -> tuple[str, str, str, str, int]:
    """Move downloaded file into structured media_dir, infer ext/mime/kind, return metadata."""
    ext, mime = _sniff_extension_and_mime(downloaded_file)
    orig_name = str(att.get("file_name") or "").strip()
    if not orig_name:
        orig_name = downloaded_file.name
    if ext and not Path(orig_name).suffix:
        orig_name = f"{orig_name}{ext}"

    kind = _infer_kind(Path(orig_name).suffix or ext, mime, hint=str(att.get("kind") or "file"))
    safe_mid = _safe_segment(str(att["message_id"]), fallback="msg", max_len=24)
    key_hash = _short_hash(str(att["resource_key"]))
    safe_name = _safe_segment(orig_name, fallback=f"att_{att['id']}{ext}", max_len=100)
    if ext and not Path(safe_name).suffix:
        safe_name = f"{safe_name}{ext}"

    final_name = f"{safe_mid}_{key_hash}_{safe_name}"
    dest_dir.mkdir(parents=True, exist_ok=True)
    final_path = dest_dir / final_name
    shutil.move(str(downloaded_file), str(final_path))
    size_bytes = final_path.stat().st_size
    rel_media_path = final_path.resolve().relative_to(media_root.resolve()).as_posix()
    return rel_media_path, orig_name, mime, kind, size_bytes


def _forward_media_source(raw, key):
    for child in raw.get("forwarded") or raw.get("forwardMessages") or []:
        if not isinstance(child, dict):
            continue
        for ref in child.get("resourceRefs") or child.get("resources") or []:
            if isinstance(ref, dict) and ref.get("resourceId") == key:
                message = child.get("messageId") or child.get("openMessageId")
                conversation = child.get("conversationId") or child.get("openConversationId")
                if message and conversation:
                    return {"message_id": message, "conversation_id": conversation}
        nested = _forward_media_source(child, key)
        if nested:
            return nested
    return {}


def _archived_resource(db, cfg, att):
    if att["platform"] == "dingtalk" and att["resource_type"] == "fileId" and att["resource_key"].isdigit():
        return None  # Legacy numeric file IDs are scoped to a DingTalk Drive space.
    copies = db.conn.execute("""
        SELECT local_path, size_bytes, kind, mime_type, file_name FROM attachments
        WHERE platform=? AND resource_key=? AND resource_type=? AND status='downloaded'
    """, (att["platform"], att["resource_key"], att["resource_type"]))
    for copy in copies:
        path = cfg.media_dir / copy["local_path"]
        if path.is_file() and path.stat().st_size == copy["size_bytes"] > 0:
            return copy
    return None


def download_pending_attachments(
    db: ArchiveDB,
    cfg: AppConfig,
    platform: str | None = None,
    conversation_id: str | None = None,
    retry_failed: bool = False,
    limit: int | None = None,
    progress: ProgressCallback | None = None,
) -> MediaSyncSummary:
    with asset_run(db.db_path, "media", platform) as counts:
        summary = _sync_pending(db, cfg, platform, conversation_id, retry_failed, limit, progress, counts)
    return summary


def _sync_pending(db, cfg, platform, conversation_id, retry_failed, limit, progress, counts):
    log = progress or (lambda _msg: None)
    summary = MediaSyncSummary()

    scanned, registered = scan_and_register_attachments(
        db=db,
        platform=platform,
        conversation_id=conversation_id,
    )
    summary.scanned_messages = scanned
    summary.registered = registered

    allowed_kinds = cfg.media_types if cfg.media_types else None
    pending = db.list_pending_attachments(
        platform=platform,
        conversation_id=conversation_id,
        include_failed=retry_failed,
        kinds=allowed_kinds,
        limit=limit,
    )
    if not pending:
        return summary

    log(f"[媒体] 待下载附件 {len(pending)} 个...")
    cfg.media_dir.mkdir(parents=True, exist_ok=True)
    max_bytes = cfg.max_media_mb * 1024 * 1024 if cfg.max_media_mb > 0 else 0

    try:
        return _download_batch(db, cfg, pending, summary, log, max_bytes)
    finally:
        counts.update(saved=summary.downloaded, failed=summary.failed, skipped=summary.skipped)


def _download_batch(db, cfg, pending, summary, log, max_bytes):
    for idx, att in enumerate(pending, start=1):
        summary.attempted += 1
        plat = str(att["platform"])
        cid = str(att["conversation_id"])
        att_id = int(att["id"])

        # Skip if already present on disk
        if att.get("local_path"):
            existing_file = cfg.media_dir / att["local_path"]
            if existing_file.is_file() and existing_file.stat().st_size == att["size_bytes"] > 0:
                if att.get("status") != "downloaded":
                    db.mark_attachment_downloaded(att_id, att["local_path"], att["file_name"],
                                                  att["mime_type"], att["kind"], att["size_bytes"])
                summary.skipped += 1
                continue

        conv_dir = cfg.media_dir / plat / _safe_segment(cid, fallback="conv", max_len=48)
        cached = _archived_resource(db, cfg, att)
        if cached and (not max_bytes or cached["size_bytes"] <= max_bytes):
            db.mark_attachment_downloaded(att_id, cached["local_path"], att["file_name"] or cached["file_name"],
                                          cached["mime_type"], cached["kind"], cached["size_bytes"])
            summary.downloaded += 1
            summary.total_bytes += cached["size_bytes"]
            continue
        conv_dir.mkdir(parents=True, exist_ok=True)
        tmp_dir = Path(tempfile.mkdtemp(prefix=f".tmp_{att_id}_", dir=conv_dir))

        try:
            label = att.get("file_name") or att["resource_key"][:24]
            log(f"[媒体] ({idx}/{len(pending)}) 下载 [{plat}/{att['kind']}] {label}")
            if plat == "feishu":
                dl_file = _download_feishu_resource(att, cfg, tmp_dir)
            elif plat == "dingtalk":
                source = {}
                if att["resource_type"] == "mediaId":
                    row = db.conn.execute("SELECT raw_json FROM messages WHERE platform=? AND message_id=?",
                                          (plat, att["message_id"])).fetchone()
                    if row:
                        source = _forward_media_source(_parse_raw_dict(row[0]), att["resource_key"])
                dl_file = _download_dingtalk_resource({**att, **source}, cfg, tmp_dir)
            else:
                raise RuntimeError(f"Unsupported platform: {plat}")

            if max_bytes > 0 and dl_file.stat().st_size > max_bytes:
                dl_file.unlink(missing_ok=True)
                db.mark_attachment_failed(
                    att_id,
                    f"exceeds max_media_mb ({cfg.max_media_mb} MB)",
                    status="skipped",
                )
                summary.skipped += 1
                continue

            rel_path, orig_name, mime, kind, size_bytes = _finalize_downloaded_file(
                downloaded_file=dl_file,
                att=att,
                dest_dir=conv_dir,
                media_root=cfg.media_dir,
            )
            db.mark_attachment_downloaded(
                att_id=att_id,
                local_path=rel_path,
                file_name=orig_name,
                mime_type=mime,
                kind=kind,
                size_bytes=size_bytes,
            )
            summary.downloaded += 1
            summary.total_bytes += size_bytes
        except Exception as exc:
            err = f"{plat}:{att['message_id']}:{att['resource_key'][:24]} -> {exc}"
            db.mark_attachment_failed(att_id, str(exc))
            summary.failed += 1
            summary.errors.append(err)
            log(f"[媒体] 下载失败: {err}")
        finally:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    return summary
