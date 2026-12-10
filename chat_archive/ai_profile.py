"""On-demand LLM topic & collaboration analysis for contact profiles."""

from __future__ import annotations

import json
import os
import urllib.error
import urllib.request
from bisect import bisect_left
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import contacts as contacts_mod
from .config import AppConfig
from .db import ArchiveDB, now_iso

_MAX_PROMPT_EXCERPT_CHARS = 11_000
_MAX_SAMPLE_MSGS = 160


def _read_dotenv(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    if not path.is_file():
        return out
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s or s.startswith("#") or "=" not in s:
                continue
            k, v = s.split("=", 1)
            out[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        return {}
    return out


def _resolve_llm_settings(cfg: AppConfig) -> dict[str, str]:
    # 1. Check config.json "llm" block if present
    cfg_llm: dict[str, Any] = {}
    cfg_file = cfg.base_dir / "config.json"
    if cfg_file.is_file():
        try:
            raw = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(raw.get("llm"), dict):
                cfg_llm = raw["llm"]
        except (OSError, json.JSONDecodeError):
            pass

    dotenv = _read_dotenv(cfg.base_dir / ".env")

    api_key = (
        str(cfg_llm.get("api_key") or "").strip()
        or os.environ.get("CHAT_ARCHIVE_LLM_API_KEY", "").strip()
        or os.environ.get("OPENAI_API_KEY", "").strip()
        or dotenv.get("OPENAI_API_KEY", "").strip()
    )
    api_base = (
        str(cfg_llm.get("api_base") or "").strip()
        or os.environ.get("CHAT_ARCHIVE_LLM_BASE_URL", "").strip()
        or os.environ.get("OPENAI_BASE_URL", "").strip()
        or dotenv.get("OPENAI_BASE_URL", "").strip()
        or "https://api.openai.com/v1"
    ).rstrip("/")
    model = (
        str(cfg_llm.get("model") or "").strip()
        or os.environ.get("CHAT_ARCHIVE_LLM_MODEL", "").strip()
        or os.environ.get("OPENAI_DEFAULT_MODEL", "").strip()
        or dotenv.get("OPENAI_DEFAULT_MODEL", "").strip()
        or "gpt-4o-mini"
    )
    return {"api_key": api_key, "api_base": api_base, "model": model}


def get_cached_analysis(
    db: ArchiveDB,
    contact_key: str,
    range_key: str = "all",
    scope: str = "direct",
) -> dict[str, Any] | None:
    row = db.conn.execute(
        """
        SELECT contact_key, range_key, scope, model, sample_count, result_json, created_at
        FROM contact_analyses
        WHERE contact_key = ? AND range_key = ? AND scope = ?
        """,
        (contact_key, range_key, scope),
    ).fetchone()
    if not row:
        return None
    try:
        parsed = json.loads(str(row["result_json"] or "{}"))
    except json.JSONDecodeError:
        parsed = {}
    return {
        "contact_key": str(row["contact_key"]),
        "range_key": str(row["range_key"]),
        "scope": str(row["scope"]),
        "model": str(row["model"]),
        "sample_count": int(row["sample_count"]),
        "created_at": str(row["created_at"]),
        "result": parsed,
    }


def _collect_sample_excerpts(
    db: ArchiveDB,
    cfg: AppConfig,
    idents: list[tuple[str, str]],
    range_key: str,
    scope: str,
) -> tuple[list[str], int]:
    now_dt = datetime.now()
    if range_key == "12m":
        since_ts = int((now_dt - timedelta(days=365)).timestamp())
    elif range_key == "90d":
        since_ts = int((now_dt - timedelta(days=90)).timestamp())
    else:
        since_ts = 0

    ta_clause = "(" + " OR ".join("(m.platform=? AND m.sender_id=?)" for _ in idents) + ")"
    ta_params: list[Any] = []
    for p, sid in idents:
        ta_params.extend([p, sid])
    range_sql = " AND m.created_ts >= ?" if since_ts > 0 else ""
    base_params = [*ta_params, since_ts] if since_ts > 0 else list(ta_params)

    rows = db.conn.execute(
        f"""
        SELECT m.platform, m.conversation_id, m.message_id, m.sender_name,
               m.content, m.created_at, m.created_ts, m.reply_to_id, m.deleted,
               COALESCE(c.name, m.conversation_id) AS conv_name,
               COALESCE(c.chat_type, 'unknown') AS chat_type
        FROM messages m
        LEFT JOIN conversations c
          ON c.platform = m.platform AND c.conversation_id = m.conversation_id
        WHERE {ta_clause}
          AND m.msg_type IN ('text', 'post')
          AND m.deleted = 0
          AND m.content <> ''{range_sql}
        ORDER BY m.created_ts ASC, m.id ASC
        """,
        base_params,
    ).fetchall()

    p2p_convs = list({
        (str(r["platform"]), str(r["conversation_id"]))
        for r in rows
        if str(r["chat_type"]) == "p2p"
    })
    group_convs = list({
        (str(r["platform"]), str(r["conversation_id"]))
        for r in rows
        if str(r["chat_type"]) != "p2p"
    })
    active_p2p: set[tuple[str, str]] = set()
    direct_mids_by_conv: dict[tuple[str, str], set[str]] = {}
    if scope != "all":
        active_p2p = contacts_mod.owner_participated_p2p(db, cfg, p2p_convs)
        direct_mids_by_conv, _ = contacts_mod.direct_message_ids_for_convs(
            db, cfg, group_convs, since_ts=since_ts
        )

    filtered: list[dict[str, Any]] = []
    for r in rows:
        content = str(r["content"] or "").strip()
        if len(content) < 8 or contacts_mod._is_placeholder_content(content, int(r["deleted"] or 0)):
            continue
        if "通话时长" in content or content.startswith(("[语音通话", "[视频通话")):
            continue
        plat = str(r["platform"])
        cid = str(r["conversation_id"])
        ckey_conv = (plat, cid)
        if scope != "all":
            if str(r["chat_type"]) == "p2p":
                is_direct = ckey_conv in active_p2p
            else:
                mid = str(r["message_id"] or "")
                is_direct = bool(mid and mid in direct_mids_by_conv.get(ckey_conv, ()))
            if scope == "direct" and not is_direct:
                continue
            if scope == "group_other" and is_direct:
                continue
        filtered.append(dict(r))

    if not filtered:
        return [], 0

    # Stratified sampling: 60% most recent, 40% evenly spaced across earlier history
    if len(filtered) <= _MAX_SAMPLE_MSGS:
        chosen = filtered
    else:
        recent_n = int(_MAX_SAMPLE_MSGS * 0.6)
        earlier_n = _MAX_SAMPLE_MSGS - recent_n
        earlier_pool = filtered[:-recent_n]
        step = max(1, len(earlier_pool) // max(1, earlier_n))
        earlier = earlier_pool[::step][:earlier_n]
        chosen = earlier + filtered[-recent_n:]

    lines: list[str] = []
    total_chars = 0
    for item in chosen:
        ts_short = str(item["created_at"] or "")[:16]
        conv_label = "私聊" if item["chat_type"] == "p2p" else f"群:{item['conv_name']}"
        snippet = " ".join(str(item["content"]).split())[:220]
        line = f"[{ts_short} | {conv_label}] {snippet}"
        if total_chars + len(line) > _MAX_PROMPT_EXCERPT_CHARS:
            break
        lines.append(line)
        total_chars += len(line) + 1
    return lines, len(lines)


def _call_openai_json(settings: dict[str, str], system_prompt: str, user_prompt: str) -> tuple[dict[str, Any], str]:
    api_key = settings["api_key"]
    if not api_key:
        raise RuntimeError("未检测到可用的 LLM API Key（可在 config.json 的 llm.api_key 或 OPENAI_API_KEY 中配置）")

    url = f"{settings['api_base']}/chat/completions"
    payload: dict[str, Any] = {
        "model": settings["model"],
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "response_format": {"type": "json_object"},
        "reasoning_effort": "low",
    }
    req = urllib.request.Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=90) as resp:
            raw = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"LLM 请求失败 (HTTP {exc.code}): {detail}") from exc
    except Exception as exc:
        raise RuntimeError(f"LLM 请求异常: {exc}") from exc

    choices = raw.get("choices") or []
    if not choices:
        raise RuntimeError("LLM 未返回有效内容")
    content = str((choices[0].get("message") or {}).get("content") or "").strip()
    if content.startswith("```"):
        content = content.strip("`").lstrip("json").strip()
    try:
        parsed = json.loads(content)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"LLM 返回非 JSON 格式: {content[:200]}") from exc
    used_model = str(raw.get("model") or settings["model"])
    return parsed, used_model


def analyze_contact(
    db: ArchiveDB,
    cfg: AppConfig,
    key: str,
    range_key: str = "all",
    scope: str = "direct",
) -> dict[str, Any]:
    prof = contacts_mod.profile(db, cfg, key=key, range_key=range_key, scope=scope)
    canonical = prof["key"]
    idents = [(i["platform"], i["sender_id"]) for i in prof["identities"]]

    excerpts, sample_count = _collect_sample_excerpts(db, cfg, idents, range_key, scope)
    if sample_count == 0:
        raise ValueError("当前口径与时间范围内没有足够的有效对话文本可供分析")

    scope_desc = {
        "direct": "与我直接互动（私聊 + 群内来回交流）",
        "group_other": "群内其他发言（TA 在群里与别人沟通、与我无直接关联的内容）",
        "all": "全部发言（私聊 + 所有共同群聊）",
    }.get(scope, scope)

    top_kws = "、".join(k["term"] for k in prof["keywords"][:18]) or "无"
    top_convs = "；".join(
        f"{c['name']}({'私聊' if c['chat_type']=='p2p' else '群聊'}, TA {c['ta_messages']}/我 {c['my_messages']})"
        for c in prof["shared_conversations"][:6]
    )

    resp_ta = prof["responsiveness"]["ta_replies_me"]
    st = prof["style"]
    rhy = prof["rhythm"]
    catch_str = "、".join(f"{c['text']}(×{c['count']})" for c in prof["catchphrases"]) or "无"
    med_str = f"{resp_ta['median_min']}分钟(5分钟内回复{resp_ta['within5_ratio']*100:.0f}%)" if resp_ta["samples"] >= 5 else "样本不足"

    system_prompt = (
        "你是一位资深企业项目协作与沟通行为分析师。根据提供的历史聊天行为统计和代表性发言摘录，用简洁、客观、有洞察力的中文分析：\n"
        "1. 沟通内容构成（按场景分类估算占比，总和为100，如：项目问题排查、需求讨论、技术交流、客户方案沟通、进度协调、日常闲谈等，只列实际出现的类别）；\n"
        "2. 核心讨论议题（3~6个，标明所属类别与具体事项）；\n"
        "3. 基于发言语气、措辞、回复速度、连发习惯、提问比例和口头禅，分析该对接人的性格与沟通特质（严禁空泛套话，要贴合真实对话细节）；\n"
        "4. 近期关注焦点与实操对接建议。\n"
        "严禁编造摘录中未出现的事实；必须严格返回合法 JSON 对象，结构如下：\n"
        "{\n"
        '  "summary": "1-2句总结TA的身份、职责与和我的协作关系",\n'
        '  "content_mix": [{"category": "项目问题排查|需求讨论|技术交流|客户方案|进度协调|日常闲谈|其他", "pct": 40, "note": "一句话说明该类主要聊什么"}],\n'
        '  "topics": [{"title": "4-12字议题名", "category": "所属类别", "heat": "核心高频|阶段专项|偶发协作", "period": "如2025-03~2026-12", "detail": "1-2句具体说明讨论内容", "keywords": ["关键词1","关键词2"]}],\n'
        '  "personality": {\n'
        '    "traits": ["3-5个鲜明性格/沟通标签，如直接务实、细节控、响应极快、随和幽默"],\n'
        '    "style_summary": "2-3句结合对话语气、字数、连发、口头禅分析TA的性格特点与沟通风格",\n'
        '    "working_rhythm": "1-2句说明TA在推进事项、面对问题或紧急情况时的决策/协作风格"\n'
        "  },\n"
        '  "recent_focus": "1-2句总结最近1-2个月主要在推进或关注的事项",\n'
        '  "communication_tips": ["实操对接建议1", "实操对接建议2", "实操对接建议3"]\n'
        "}"
    )
    user_prompt = (
        f"对接人：{prof['name']}\n"
        f"分析口径：{scope_desc} | 时间范围：{range_key}\n"
        f"统计概览：本口径共 {prof['overview']['messages']} 条消息，首次互动 {prof['overview']['first_at'][:10]}，最近 {prof['overview']['last_at'][:10]}\n"
        f"行为特征：TA回我中位 {med_str}；平均 {st['avg_chars']} 字/条（中位 {st['median_chars']} 字）；"
        f"连发 {st['avg_burst']} 条/轮（≥3连发占 {st['burst3_ratio']*100:.1f}%）；提问占 {st['question_ratio']*100:.1f}%；"
        f"晚间活跃 {rhy['evening_ratio']*100:.1f}%，周末活跃 {rhy['weekend_ratio']*100:.1f}%；口头禅：{catch_str}\n"
        f"高频特征词：{top_kws}\n"
        f"主要共同会话：{top_convs}\n\n"
        f"代表性发言摘录（共 {sample_count} 条，按时间升序）：\n"
        + "\n".join(excerpts)
    )

    settings = _resolve_llm_settings(cfg)
    result, used_model = _call_openai_json(settings, system_prompt, user_prompt)
    created_at = now_iso()

    with db.conn:
        db.conn.execute(
            """
            INSERT OR REPLACE INTO contact_analyses
                (contact_key, range_key, scope, model, sample_count, result_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                canonical,
                range_key,
                scope,
                used_model,
                sample_count,
                json.dumps(result, ensure_ascii=False),
                created_at,
            ),
        )

    return {
        "contact_key": canonical,
        "range_key": range_key,
        "scope": scope,
        "model": used_model,
        "sample_count": sample_count,
        "created_at": created_at,
        "result": result,
    }
