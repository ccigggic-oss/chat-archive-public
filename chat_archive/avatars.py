"""Cache platform profile pictures for archived senders, keyed by platform identity."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
import re
import sqlite3
import subprocess
import time
from tempfile import NamedTemporaryFile
from urllib.parse import urlsplit
from urllib.request import urlopen

from .config import AppConfig
from .asset_runs import asset_run


def avatar_path(platform: str, sender_id: str) -> Path:
    return Path("avatars", platform, sha256(sender_id.encode()).hexdigest() + ".jpg")


def _cli(*args: str) -> dict:
    try:
        r = subprocess.run(args, capture_output=True, encoding="utf-8", timeout=40)
        if r.returncode == 0:
            return json.loads(r.stdout)
    except (ValueError, OSError, subprocess.TimeoutExpired):
        pass
    return {}


def _ding_avatar_urls(media_id: str):
    import msgpack

    if not re.fullmatch(r"@[A-Za-z0-9_-]{8,256}", media_id):
        return
    token = media_id[1:]
    try:
        meta = msgpack.unpackb(base64.urlsafe_b64decode(token + "==="), raw=True)
        height, width = meta[2:4]
        if not all(type(n) is int and 0 < n < 65536 for n in (width, height)):
            return
    except (ValueError, TypeError, IndexError, KeyError):
        return
    for ext in ("jpg", "png", "gif"):
        yield f"https://static.dingtalk.com/media/{token}_{width}_{height}.{ext}"


def _save(root: Path, platform: str, sender: str, urls) -> bool:
    from PIL import Image, ImageOps

    dest = root / avatar_path(platform, sender)
    for url in urls:
        if not url:
            continue
        u = urlsplit(url)
        host = u.hostname or ""
        trusted = host == "static.dingtalk.com" or host.endswith((".feishucdn.com", ".larksuitecdn.com"))
        if u.scheme != "https" or not trusted:
            continue
        try:
            with urlopen(url, timeout=10) as response:
                data = response.read(4 * 1024 * 1024 + 1)
            if len(data) > 4 * 1024 * 1024:
                continue
            with Image.open(BytesIO(data)) as img:
                if img.format not in {"JPEG", "PNG", "WEBP", "GIF"} or img.width * img.height > 16_000_000:
                    continue
                img.thumbnail((160, 160))
                img = ImageOps.exif_transpose(img).convert("RGBA")
                frame = Image.new("RGB", img.size, "white")
                frame.paste(img, mask=img.getchannel("A"))
                dest.parent.mkdir(parents=True, exist_ok=True)
                with NamedTemporaryFile(dir=dest.parent, delete=False) as temp:
                    tmp = Path(temp.name)
                try:
                    frame.save(tmp, "JPEG", quality=90)
                    tmp.replace(dest)
                finally:
                    tmp.unlink(missing_ok=True)
                return True
        except (OSError, ValueError, Image.DecompressionBombError):
            continue
    return False


def _feishu(cfg, senders):
    saved = set()

    def take(user):
        uid = user.get("open_id")
        if uid in senders:
            pic = user.get("avatar") or {}
            urls = (pic.get("avatar_240"), pic.get("avatar_72"), user.get("avatar_middle"), user.get("avatar_thumb"))
            if _save(cfg.media_dir, "feishu", uid, urls):
                saved.add(uid)

    take(_cli("lark-cli", "contact", "+get-user", "--as", "user").get("data", {}).get("user", {}))
    app = _cli("lark-cli", "auth", "status", "--json").get("appId")
    if app in senders:
        profile = _cli("lark-cli", "api", "GET", "/open-apis/bot/v3/info", "--as", "bot").get("data", {})
        if _save(cfg.media_dir, "feishu", app, [profile.get("avatar_url")]):
            saved.add(app)
    ids = [uid for uid in senders if uid.startswith("ou_") and uid not in saved]
    for identity in ("user", "bot"):
        missing = [uid for uid in ids if uid not in saved]
        for offset in range(0, len(missing), 50):
            response = _cli("lark-cli", "api", "GET", "/open-apis/contact/v3/users/batch", "--as", identity,
                            "--params", json.dumps({"user_ids": missing[offset:offset + 50]}))
            if not response:
                break
            for user in response.get("data", {}).get("items", []):
                take(user)

    def search(uid):
        # Search supplies candidates only. Attach a picture exclusively to its returned open_id.
        name = senders[uid]
        if not name or name == uid:
            return
        for query in dict.fromkeys([name, re.split(r"[(（]", name)[0].strip()]):
            if not query:
                continue
            data = _cli("lark-cli", "api", "GET", "/open-apis/search/v1/user", "--as", "user",
                        "--params", json.dumps({"query": query, "page_size": 20})).get("data", {})
            for user in data.get("users", []):
                if user.get("open_id") == uid:
                    take(user)
                    return

    with ThreadPoolExecutor(4) as pool:
        list(pool.map(search, [uid for uid in ids if uid not in saved]))
    return len(saved)


def _dingtalk(cfg, senders, groups):
    def members(cid):
        cursor = ""
        seen = set()
        found = {}
        while cursor not in seen:
            seen.add(cursor)
            args = ["--cursor", cursor] if cursor else []
            page = _cli("dws", "chat", "group", "members", "--id", cid, *args).get("result") or {}
            for member in page.get("list", []):
                uid = member.get("openDingtalkId") or member.get("openDingTalkId")
                media_id = member.get("memberAvatarMediaId")
                if uid in senders and media_id:
                    found[uid] = media_id
            cursor = str(page.get("nextCursor") or page.get("cursor") or "")
            if not page.get("hasMore") or not cursor:
                break
        return found

    pictures = {}
    with ThreadPoolExecutor(4) as pool:
        for batch in pool.map(members, groups):
            for uid, token in batch.items():
                pictures.setdefault(uid, token)

    def save(entry):
        uid, token = entry
        return _save(cfg.media_dir, "dingtalk", uid, _ding_avatar_urls(token))

    with ThreadPoolExecutor(6) as pool:
        return sum(pool.map(save, pictures.items()))


def sync_avatars(cfg: AppConfig, platform: str) -> int:
    with asset_run(cfg.db_path, "avatars", platform) as counts:
        return _sync_avatars(cfg, platform, counts)


def _sync_avatars(cfg, platform, counts):
    with sqlite3.connect(cfg.db_path) as db:
        rows = db.execute("SELECT sender_id, max(sender_name) FROM messages WHERE platform=? AND sender_id!='' GROUP BY sender_id", (platform,))
        senders = {}
        for uid, name in rows:
            path = cfg.media_dir / avatar_path(platform, uid)
            if not path.is_file() or time.time() - path.stat().st_mtime > 30 * 86400:
                senders[uid] = name
        groups = []
        if platform == "dingtalk":
            chats = db.execute("SELECT conversation_id,name,is_bot_chat FROM conversations WHERE platform='dingtalk' AND chat_type='group' ORDER BY last_message_at DESC")
            groups = [cid for cid, name, bot in chats if cfg.should_sync_conversation(platform, cid, name, bool(bot))]
    if not senders:
        return 0
    saved = _feishu(cfg, senders) if platform == "feishu" else _dingtalk(cfg, senders, groups)
    counts.update(saved=saved, failed=max(0, len(senders) - saved))
    return saved


def refresh_if_due(cfg: AppConfig, platform: str) -> int:
    stamp = cfg.db_path.parent / (".avatar-sync-" + platform)
    if stamp.exists() and time.time() - stamp.stat().st_mtime < 86400:
        return 0
    saved = sync_avatars(cfg, platform)
    stamp.touch()
    return saved


if __name__ == "__main__":
    import argparse
    from .config import load_config
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("platform", choices=["feishu", "dingtalk"])
    parser.add_argument("--config", default="config.json")
    args = parser.parse_args()
    print(sync_avatars(load_config(args.config), args.platform), flush=True)
