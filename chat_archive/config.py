"""Configuration loading and conversation allowlist/blocklist filtering."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any


DEFAULT_CONFIG: dict[str, Any] = {
    "db_path": "data/chat_archive.db",
    "media_dir": "data/media",
    "export_dir": "exports",
    "timezone": "Asia/Shanghai",
    "owner_sender_ids": {},
    "sync": {
        "default_lookback_days": 7,
        "overlap_seconds": 120,
        "feishu_page_limit": 20,
        "dingtalk_page_limit": 20,
        "page_delay_ms": 200,
        "exclude_bots": False,
        "download_media": True,
        "media_types": ["image", "video", "audio", "file"],
        "max_media_mb": 0,
    },
    "filters": {
        "feishu": {
            "allow_ids": [],
            "deny_ids": [],
            "allow_name_patterns": [],
            "deny_name_patterns": [],
        },
        "dingtalk": {
            "allow_ids": [],
            "deny_ids": [],
            "allow_name_patterns": [],
            "deny_name_patterns": [],
        },
    },
}


@dataclass
class PlatformFilter:
    allow_ids: list[str] = field(default_factory=list)
    deny_ids: list[str] = field(default_factory=list)
    allow_name_patterns: list[str] = field(default_factory=list)
    deny_name_patterns: list[str] = field(default_factory=list)

    def matches(self, conversation_id: str, name: str) -> bool:
        if conversation_id in self.deny_ids:
            return False
        for pat in self.deny_name_patterns:
            if pat and re.search(pat, name or "", re.IGNORECASE):
                return False

        has_allow = bool(self.allow_ids or self.allow_name_patterns)
        if not has_allow:
            return True

        if conversation_id in self.allow_ids:
            return True
        for pat in self.allow_name_patterns:
            if pat and re.search(pat, name or "", re.IGNORECASE):
                return True
        return False


@dataclass
class AppConfig:
    base_dir: Path
    db_path: Path
    media_dir: Path
    export_dir: Path
    timezone: str
    default_lookback_days: int
    overlap_seconds: int
    feishu_page_limit: int
    dingtalk_page_limit: int
    page_delay_ms: int
    exclude_bots: bool
    download_media: bool
    media_types: list[str]
    max_media_mb: int
    filters: dict[str, PlatformFilter]
    owner_sender_ids: dict[str, list[str]] = field(default_factory=dict)

    def should_sync_conversation(
        self,
        platform: str,
        conversation_id: str,
        name: str,
        is_bot_chat: bool = False,
    ) -> bool:
        if self.exclude_bots and is_bot_chat:
            return False
        pf = self.filters.get(platform)
        if pf is None:
            return True
        return pf.matches(conversation_id, name)


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    result = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(result.get(k), dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


def resolve_project_root(config_path: Path | None = None) -> Path:
    if config_path is not None:
        return config_path.resolve().parent
    return Path.cwd().resolve()


def load_config(config_path: str | Path | None = None) -> AppConfig:
    path = Path(config_path) if config_path else Path.cwd() / "config.json"
    base_dir = path.resolve().parent
    raw: dict[str, Any] = dict(DEFAULT_CONFIG)
    if path.exists():
        with path.open("r", encoding="utf-8") as f:
            user_data = json.load(f)
        if isinstance(user_data, dict):
            raw = _deep_merge(DEFAULT_CONFIG, user_data)

    db_rel = Path(raw.get("db_path", "data/chat_archive.db"))
    db_path = db_rel if db_rel.is_absolute() else (base_dir / db_rel)

    media_rel = Path(raw.get("media_dir", "data/media"))
    media_dir = media_rel if media_rel.is_absolute() else (base_dir / media_rel)

    export_rel = Path(raw.get("export_dir", "exports"))
    export_dir = export_rel if export_rel.is_absolute() else (base_dir / export_rel)

    sync_cfg = raw.get("sync", {})
    raw_filters = raw.get("filters", {})
    filters: dict[str, PlatformFilter] = {}
    for plat in ("feishu", "dingtalk"):
        pf_raw = raw_filters.get(plat, {}) if isinstance(raw_filters, dict) else {}
        filters[plat] = PlatformFilter(
            allow_ids=list(pf_raw.get("allow_ids", [])),
            deny_ids=list(pf_raw.get("deny_ids", [])),
            allow_name_patterns=list(pf_raw.get("allow_name_patterns", [])),
            deny_name_patterns=list(pf_raw.get("deny_name_patterns", [])),
        )

    raw_media_types = sync_cfg.get("media_types")
    media_types = (
        [str(x) for x in raw_media_types]
        if isinstance(raw_media_types, list)
        else ["image", "video", "audio", "file"]
    )

    return AppConfig(
        base_dir=base_dir,
        db_path=db_path,
        media_dir=media_dir,
        export_dir=export_dir,
        timezone=str(raw.get("timezone", "Asia/Shanghai")),
        default_lookback_days=int(sync_cfg.get("default_lookback_days", 7)),
        overlap_seconds=int(sync_cfg.get("overlap_seconds", 120)),
        feishu_page_limit=int(sync_cfg.get("feishu_page_limit", 20)),
        dingtalk_page_limit=int(sync_cfg.get("dingtalk_page_limit", 20)),
        page_delay_ms=int(sync_cfg.get("page_delay_ms", 200)),
        exclude_bots=bool(sync_cfg.get("exclude_bots", False)),
        download_media=bool(sync_cfg.get("download_media", True)),
        media_types=media_types,
        max_media_mb=int(sync_cfg.get("max_media_mb", 0)),
        filters=filters,
        owner_sender_ids=raw.get("owner_sender_ids", {}),
    )


def write_default_config(config_path: Path, overwrite: bool = False) -> Path:
    if config_path.exists() and not overwrite:
        return config_path
    config_path.parent.mkdir(parents=True, exist_ok=True)
    with config_path.open("w", encoding="utf-8") as f:
        json.dump(DEFAULT_CONFIG, f, ensure_ascii=False, indent=2)
        f.write("\n")
    return config_path
