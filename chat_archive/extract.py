"""OCR and document text extraction for downloaded chat attachments."""

from __future__ import annotations

import fcntl
import html
import os
import re
import subprocess
import tempfile
import time
import xml.etree.ElementTree as ET
import zipfile
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from PIL import Image

from .config import AppConfig
from .db import ArchiveDB

_MAX_FILE_BYTES = 50 * 1024 * 1024
_MAX_ZIP_UNCOMPRESSED_BYTES = int(1.5 * 1024 * 1024 * 1024)
_MAX_PLAIN_BYTES = 2 * 1024 * 1024
_MAX_TEXT_CHARS = 200_000
_MIN_IMAGE_BYTES = 6 * 1024
_MIN_IMAGE_DIM = 120

_PLAIN_EXTS = frozenset({
    ".txt", ".md", ".csv", ".sql", ".json", ".log", ".xml",
    ".yaml", ".yml", ".ini", ".conf", ".java", ".py", ".js", ".ts",
})
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"})

_CJK_SPACE_RE = re.compile(r"(?<=[\u3400-\u9fff])[ \t]+(?=[\u3400-\u9fff])")
_MULTI_NL_RE = re.compile(r"\n{3,}")
_SCRIPT_STYLE_RE = re.compile(r"<(script|style)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_SLIDE_NUM_RE = re.compile(r"slide(\d+)\.xml$", re.IGNORECASE)


def clean_ocr_text(text: str) -> str:
    if not text:
        return ""
    s = text.replace("\r\n", "\n").replace("\r", "\n")
    s = _CJK_SPACE_RE.sub("", s)
    lines = [line.strip() for line in s.split("\n")]
    s = "\n".join(lines).strip()
    s = _MULTI_NL_RE.sub("\n\n", s)
    return s


def _get_ext(file_name: str, path: Path) -> str:
    name = (file_name or "").strip() or path.name
    return Path(name).suffix.lower()


def detect_type(path: Path, file_name: str, kind: str) -> str | None:
    if kind == "image":
        return "image"
    ext = _get_ext(file_name, path)
    if ext == ".pdf":
        return "pdf"
    if ext == ".docx":
        return "docx"
    if ext == ".xlsx":
        return "xlsx"
    if ext == ".pptx":
        return "pptx"
    if ext in (".html", ".htm"):
        return "html"
    if ext in _PLAIN_EXTS:
        return "plain"
    if ext in _IMAGE_EXTS:
        return "image"

    # Sniff magic bytes when extension is missing or unrecognized
    try:
        with open(path, "rb") as f:
            head = f.read(16)
    except OSError:
        return None
    if head.startswith(b"%PDF"):
        return "pdf"
    if head.startswith(b"\x89PNG\r\n\x1a\n") or head.startswith(b"\xff\xd8\xff"):
        return "image"
    if head.startswith((b"GIF87a", b"GIF89a")) or (head[:4] == b"RIFF" and head[8:12] == b"WEBP"):
        return "image"
    if head.startswith(b"PK"):
        try:
            with zipfile.ZipFile(path) as zf:
                names = set(zf.namelist())
            if "word/document.xml" in names:
                return "docx"
            if "xl/workbook.xml" in names:
                return "xlsx"
            if "ppt/presentation.xml" in names:
                return "pptx"
        except (zipfile.BadZipFile, OSError):
            return None
    return None


def _decode_bytes(raw: bytes) -> str:
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("gb18030", errors="replace")


def _extract_pdf(path: Path) -> str:
    proc = subprocess.run(
        ["pdftotext", "-layout", "-l", "60", "-enc", "UTF-8", str(path), "-"],
        capture_output=True,
        timeout=120,
        check=True,
    )
    return _decode_bytes(proc.stdout)


def _local_tag(tag: str) -> str:
    return tag.rsplit("}", 1)[-1] if "}" in tag else tag


class _ZipTooLargeError(Exception):
    pass


def _check_zip_uncompressed(zf: zipfile.ZipFile) -> None:
    total = sum(info.file_size for info in zf.infolist())
    if total > _MAX_ZIP_UNCOMPRESSED_BYTES:
        raise _ZipTooLargeError("too_large_uncompressed")


def _extract_docx(path: Path) -> str:
    paras: list[str] = []
    total_chars = 0
    with zipfile.ZipFile(path) as zf:
        _check_zip_uncompressed(zf)
        with zf.open("word/document.xml") as stream:
            for _, elem in ET.iterparse(stream, events=("end",)):
                if _local_tag(elem.tag) == "p":
                    parts = [t.text for t in elem.iter() if _local_tag(t.tag) == "t" and t.text]
                    if parts:
                        line = "".join(parts)
                        paras.append(line)
                        total_chars += len(line) + 1
                    elem.clear()
                    if total_chars >= _MAX_TEXT_CHARS:
                        break
    return "\n".join(paras)[:_MAX_TEXT_CHARS]


def _extract_xlsx(path: Path) -> str:
    texts: list[str] = []
    total_chars = 0
    with zipfile.ZipFile(path) as zf:
        _check_zip_uncompressed(zf)
        names = set(zf.namelist())
        if "xl/sharedStrings.xml" in names:
            with zf.open("xl/sharedStrings.xml") as stream:
                for _, elem in ET.iterparse(stream, events=("end",)):
                    if _local_tag(elem.tag) == "si":
                        parts = [t.text for t in elem.iter() if _local_tag(t.tag) == "t" and t.text]
                        if parts:
                            val = "".join(parts)
                            texts.append(val)
                            total_chars += len(val) + 1
                        elem.clear()
                        if total_chars >= _MAX_TEXT_CHARS:
                            break
        if total_chars < _MAX_TEXT_CHARS:
            sheets = sorted(n for n in names if n.startswith("xl/worksheets/") and n.endswith(".xml"))
            for sheet in sheets:
                if total_chars >= _MAX_TEXT_CHARS:
                    break
                with zf.open(sheet) as stream:
                    for _, elem in ET.iterparse(stream, events=("end",)):
                        tag = _local_tag(elem.tag)
                        if tag == "is":
                            parts = [t.text for t in elem.iter() if _local_tag(t.tag) == "t" and t.text]
                            if parts:
                                val = "".join(parts)
                                texts.append(val)
                                total_chars += len(val) + 1
                            elem.clear()
                            if total_chars >= _MAX_TEXT_CHARS:
                                break
                        elif tag == "row":
                            elem.clear()
    return "\n".join(texts)[:_MAX_TEXT_CHARS]


def _extract_pptx(path: Path) -> str:
    slides: list[tuple[int, str]] = []
    out: list[str] = []
    total_chars = 0
    with zipfile.ZipFile(path) as zf:
        _check_zip_uncompressed(zf)
        for name in zf.namelist():
            if name.startswith("ppt/slides/") and name.endswith(".xml"):
                m = _SLIDE_NUM_RE.search(name)
                num = int(m.group(1)) if m else 0
                slides.append((num, name))
        slides.sort(key=lambda x: (x[0], x[1]))
        for _, name in slides:
            if total_chars >= _MAX_TEXT_CHARS:
                break
            slide_parts: list[str] = []
            with zf.open(name) as stream:
                for _, elem in ET.iterparse(stream, events=("end",)):
                    tag = _local_tag(elem.tag)
                    if tag == "t" and elem.text:
                        slide_parts.append(elem.text)
                        total_chars += len(elem.text) + 1
                    if tag in ("p", "sp"):
                        elem.clear()
                    if total_chars >= _MAX_TEXT_CHARS:
                        break
            if slide_parts:
                out.append("\n".join(slide_parts))
    return "\n\n".join(out)[:_MAX_TEXT_CHARS]


def _extract_plain(path: Path) -> str:
    with open(path, "rb") as f:
        raw = f.read(_MAX_PLAIN_BYTES)
    return _decode_bytes(raw)


def _extract_html(path: Path) -> str:
    text = _extract_plain(path)
    text = _SCRIPT_STYLE_RE.sub(" ", text)
    text = _TAG_RE.sub(" ", text)
    text = html.unescape(text)
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.splitlines()]
    return _MULTI_NL_RE.sub("\n\n", "\n".join(line for line in lines if line))


def _extract_image(path: Path, size_bytes: int) -> tuple[str, str, str, str]:
    if size_bytes < _MIN_IMAGE_BYTES:
        return ("skipped", "tesseract", "", "too_small")
    tmp_path: str | None = None
    try:
        with Image.open(path) as im:
            if getattr(im, "is_animated", False):
                im.seek(0)
            w, h = im.size
            if w < _MIN_IMAGE_DIM or h < _MIN_IMAGE_DIM:
                return ("skipped", "tesseract", "", "too_small")
            gray = im.convert("L")
            max_side = max(w, h)
            if max_side > 3000:
                scale = 3000.0 / max_side
                gray = gray.resize((max(1, int(w * scale)), max(1, int(h * scale))), Image.Resampling.LANCZOS)
            elif w < 900:
                gray = gray.resize((w * 2, h * 2), Image.Resampling.LANCZOS)

            fd, tmp_path = tempfile.mkstemp(suffix=".png", prefix="chat_ocr_")
            os.close(fd)
            gray.save(tmp_path, format="PNG")

        env = dict(os.environ)
        env["OMP_THREAD_LIMIT"] = "1"
        proc = subprocess.run(
            ["tesseract", tmp_path, "stdout", "-l", "chi_sim+eng", "--psm", "3"],
            capture_output=True,
            timeout=90,
            env=env,
            check=True,
        )
        cleaned = clean_ocr_text(_decode_bytes(proc.stdout))
        cleaned = cleaned[:_MAX_TEXT_CHARS]
        if len(re.sub(r"\s+", "", cleaned)) < 2:
            return ("empty", "tesseract", "", "")
        return ("done", "tesseract", cleaned, "")
    finally:
        if tmp_path:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def extract_one(abs_path: Path, file_name: str, kind: str) -> tuple[str, str, str, str]:
    """Return (status, engine, text, error) for a single attachment file."""
    if not abs_path.is_file():
        return ("failed", "", "", "missing_file")
    try:
        size_bytes = abs_path.stat().st_size
    except OSError as exc:
        return ("failed", "", "", f"stat_error:{exc}")
    if size_bytes > _MAX_FILE_BYTES:
        return ("skipped", "", "", "too_large")

    ftype = detect_type(abs_path, file_name, kind)
    if ftype is None:
        ext = _get_ext(file_name, abs_path) or "none"
        return ("skipped", "", "", f"unsupported:{ext}")

    try:
        if ftype == "image":
            return _extract_image(abs_path, size_bytes)
        if ftype == "pdf":
            text, engine = _extract_pdf(abs_path), "pdftotext"
        elif ftype == "docx":
            text, engine = _extract_docx(abs_path), "zipxml:docx"
        elif ftype == "xlsx":
            text, engine = _extract_xlsx(abs_path), "zipxml:xlsx"
        elif ftype == "pptx":
            text, engine = _extract_pptx(abs_path), "zipxml:pptx"
        elif ftype == "html":
            text, engine = _extract_html(abs_path), "html"
        elif ftype == "plain":
            text, engine = _extract_plain(abs_path), "plain"
        else:
            return ("skipped", "", "", f"unsupported:{ftype}")
    except _ZipTooLargeError:
        return ("skipped", "", "", "too_large_uncompressed")
    except subprocess.TimeoutExpired:
        return ("failed", ftype, "", "timeout")
    except Exception as exc:
        return ("failed", ftype, "", f"{type(exc).__name__}:{exc}")

    text = text.strip()[:_MAX_TEXT_CHARS]
    if len(re.sub(r"\s+", "", text)) < 2:
        return ("empty", engine, "", "")
    return ("done", engine, text, "")


def run_extraction(
    db: ArchiveDB,
    cfg: AppConfig,
    kinds: tuple[str, ...] = ("image", "file"),
    limit: int | None = None,
    retry_failed: bool = False,
    workers: int = 2,
    max_minutes: float | None = None,
    progress: Callable[[str], None] = print,
) -> dict[str, Any]:
    lock_path = cfg.db_path.parent / "extract.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_file = open(lock_path, "w", encoding="utf-8")
    try:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_file.close()
        progress("已有识别任务在运行")
        return {"locked": True, "processed": 0, "done": 0, "empty": 0, "skipped": 0, "failed": 0, "reused": 0}

    t0 = time.monotonic()
    deadline = t0 + max_minutes * 60.0 if max_minutes is not None else None
    counts = {"processed": 0, "done": 0, "empty": 0, "skipped": 0, "failed": 0, "reused": 0}
    try:
        placeholders = ",".join("?" for _ in kinds)
        sql = f"""
            SELECT a.id, a.kind, a.file_name, a.local_path, a.size_bytes
            FROM attachments a
            LEFT JOIN attachment_texts t ON t.attachment_id = a.id
            WHERE a.status = 'downloaded'
              AND a.kind IN ({placeholders})
              AND (t.attachment_id IS NULL OR (? AND t.status = 'failed'))
            ORDER BY a.id DESC
        """
        params: list[Any] = [*kinds, 1 if retry_failed else 0]
        if limit is not None and limit > 0:
            sql += " LIMIT ?"
            params.append(int(limit))
        rows = [dict(r) for r in db.conn.execute(sql, params).fetchall()]
        if not rows:
            progress("没有待识别的附件。")
            return {**counts, "elapsed_sec": 0.0, "rate_per_min": 0.0}

        # Load existing local_path -> (status, engine, text) cache for reuse
        existing_cache: dict[str, tuple[str, str, str]] = {}
        for r in db.conn.execute(
            """
            SELECT a.local_path, t.status, t.engine, t.text
            FROM attachments a
            JOIN attachment_texts t ON t.attachment_id = a.id
            WHERE a.local_path <> '' AND t.status IN ('done', 'empty')
            """
        ).fetchall():
            existing_cache[str(r["local_path"])] = (str(r["status"]), str(r["engine"]), str(r["text"]))

        pending_writes: list[tuple[int, str, str, str, str, str]] = []

        def flush_writes() -> None:
            if not pending_writes:
                return
            with db.conn:
                for item in pending_writes:
                    db.store_attachment_text(*item, commit=False)
            pending_writes.clear()

        def record(att_id: int, status: str, engine: str, text: str, error: str, file_name: str, local_path: str) -> None:
            pending_writes.append((att_id, status, engine, text, error, file_name))
            counts["processed"] += 1
            if status in counts:
                counts[status] += 1
            if status in ("done", "empty") and local_path:
                existing_cache[local_path] = (status, engine, text)
            if len(pending_writes) >= 25:
                flush_writes()
            if counts["processed"] % 100 == 0:
                elapsed = max(0.001, time.monotonic() - t0)
                rate = counts["processed"] / (elapsed / 60.0)
                progress(
                    f"已处理 {counts['processed']}/{len(rows)} "
                    f"(done={counts['done']} empty={counts['empty']} skipped={counts['skipped']} failed={counts['failed']}) "
                    f"· {rate:.1f}/min"
                )

        to_run: list[dict[str, Any]] = []
        for row in rows:
            lp = str(row["local_path"] or "")
            if lp and lp in existing_cache:
                st, eng, txt = existing_cache[lp]
                counts["reused"] += 1
                record(int(row["id"]), st, eng, txt, "", str(row["file_name"] or ""), lp)
            else:
                to_run.append(row)

        flush_writes()

        if to_run:
            max_workers = max(1, int(workers))
            with ThreadPoolExecutor(max_workers=max_workers) as pool:
                in_flight: dict[Future[tuple[str, str, str, str]], dict[str, Any]] = {}
                idx = 0
                batch_window = max_workers * 4

                def submit_more() -> None:
                    nonlocal idx
                    while idx < len(to_run) and len(in_flight) < batch_window:
                        if deadline is not None and time.monotonic() >= deadline:
                            return
                        row = to_run[idx]
                        idx += 1
                        lp = str(row["local_path"] or "")
                        if lp and lp in existing_cache:
                            st, eng, txt = existing_cache[lp]
                            counts["reused"] += 1
                            record(int(row["id"]), st, eng, txt, "", str(row["file_name"] or ""), lp)
                            continue
                        abs_path = cfg.media_dir / lp if lp else Path("")
                        fut = pool.submit(extract_one, abs_path, str(row["file_name"] or ""), str(row["kind"] or ""))
                        in_flight[fut] = row

                submit_more()
                while in_flight:
                    done_futs = next(as_completed(list(in_flight.keys())))
                    row = in_flight.pop(done_futs)
                    try:
                        st, eng, txt, err = done_futs.result()
                    except Exception as exc:
                        st, eng, txt, err = "failed", "", "", f"{type(exc).__name__}:{exc}"
                    record(int(row["id"]), st, eng, txt, err, str(row["file_name"] or ""), str(row["local_path"] or ""))
                    submit_more()

        flush_writes()
        elapsed = max(0.001, time.monotonic() - t0)
        rate = counts["processed"] / (elapsed / 60.0)
        summary = {
            **counts,
            "elapsed_sec": round(elapsed, 2),
            "rate_per_min": round(rate, 1),
        }
        progress(
            f"识别完成：共处理 {counts['processed']} 条 "
            f"(done={counts['done']} empty={counts['empty']} skipped={counts['skipped']} failed={counts['failed']} reused={counts['reused']}) "
            f"· 用时 {elapsed:.1f}s · {rate:.1f}/min"
        )
        return summary
    finally:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        lock_file.close()


def extraction_status(db: ArchiveDB) -> dict[str, Any]:
    by_kind: dict[str, dict[str, int]] = {}
    for kind in ("image", "file"):
        by_kind[kind] = {"eligible": 0, "done": 0, "empty": 0, "skipped": 0, "failed": 0, "pending": 0}

    rows = db.conn.execute(
        """
        SELECT a.kind, COALESCE(t.status, 'pending') AS st, COUNT(*) AS n
        FROM attachments a
        LEFT JOIN attachment_texts t ON t.attachment_id = a.id
        WHERE a.status = 'downloaded' AND a.kind IN ('image', 'file')
        GROUP BY a.kind, st
        """
    ).fetchall()
    for r in rows:
        kind = str(r["kind"])
        st = str(r["st"])
        n = int(r["n"])
        if kind not in by_kind:
            by_kind[kind] = {"eligible": 0, "done": 0, "empty": 0, "skipped": 0, "failed": 0, "pending": 0}
        by_kind[kind]["eligible"] += n
        if st in by_kind[kind]:
            by_kind[kind][st] += n

    total = {
        k: sum(v[k] for v in by_kind.values())
        for k in ("eligible", "done", "empty", "skipped", "failed", "pending")
    }
    return {"by_kind": by_kind, "total": total}
