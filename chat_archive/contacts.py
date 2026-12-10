"""Contact profiling, cross-platform identity linking, and notes."""

from __future__ import annotations

import math
import re
import statistics
import threading
import time
from bisect import bisect_left
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from typing import Any

from .avatars import avatar_path as _avatar_rel_path
from .config import AppConfig
from .db import ArchiveDB, HUMAN_MESSAGES_SQL, _sender_noise, now_iso

_PAREN_RE = re.compile(r"\([^)]*\)|（[^）]*）")
_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"[A-Za-z][A-Za-z0-9_\-]+")
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_META_KV_RE = re.compile(r"\b(?:fileId|mediaId|spaceId|downloadCode|openMsgId|bizType)\s*[:=]\s*\S+", re.IGNORECASE)
_AT_RE = re.compile(r"@\S+")
_BRACKET_RE = re.compile(r"\[[^\]\n]{1,24}\]")
_DIGIT_RE = re.compile(r"\d")
_TAG_SPLIT_RE = re.compile(r"[,，;；]+")
_PARTICLE_SPLIT_RE = re.compile(r"[的了着过吗呢吧啊呀哦嗯哈嘛啦]+")

_EDGE_STOP_CHARS = frozenset(
    "的了着过是在有和与及或也都就还把被给让向从到对为于以之这那哪每各某个些种"
    "么吗呢吧啊呀哦嗯哈嘛啦不没很太最更挺真才再又刚只却但而且因所如若请帮要"
    "能想去来说看做搞弄拿找问提发传打写填选点进出上下里中后前边侧你我他她它咱"
    "已正将曾连跟比按用据得地拉"
)

_STOPWORDS = frozenset({
    "这个", "那个", "我们", "你们", "他们", "一下", "可以", "没有", "什么", "就是",
    "已经", "现在", "还是", "不是", "知道", "好的", "收到", "谢谢", "是不", "不了",
    "一个", "这样", "那么", "然后", "因为", "所以", "但是", "如果", "时候", "问题",
    "看看", "应该", "需要", "怎么", "这边", "那边", "我看", "一起", "下午", "上午",
    "明天", "今天", "昨天", "今晚", "大家", "觉得", "可能", "还有", "一样", "目前", "直接",
    "先看", "处理", "确认", "麻烦", "请问", "哈哈", "呵呵", "嗯嗯", "没事", "确实",
    "或者", "以及", "关于", "的话", "非常", "感谢", "辛苦", "老师", "好了", "好滴",
    "可以的", "是的", "之前", "感觉", "看到", "之后", "以后", "其他", "其它", "部分",
    "情况", "操作", "进行", "使用", "相关", "通过", "完成", "开始", "结束", "时间",
    "好像", "试试", "重新", "一直", "刚才", "刚刚", "稍微", "大概", "基本", "其实",
    "不过", "只是", "不行", "不用", "不能", "不会", "没法", "无法", "否则", "自己",
    "估计", "意思", "显示", "创建", "内容",
    "http", "https", "www", "com", "cn", "net", "org", "the", "and", "for", "you",
    "ok", "yes", "no", "hi", "hello", "thanks", "please", "with", "that", "this",
    "from", "have", "will", "not", "are", "was", "has", "can", "all",
    "fileid", "spaceid", "mediaid", "downloadcode", "openmsgid", "biztype",
    "话时", "通话", "时长", "image", "file", "null", "true", "false",
})

_BG_DF_LOCK = threading.Lock()
_BG_DF_CACHE: dict[str, tuple[float, int, Counter[str]]] = {}
_BG_DF_TTL = 6 * 3600

_INTERACTION_LOCK = threading.Lock()
_INTERACTION_COMPUTE_LOCK = threading.Lock()
_INTERACTION_CACHE: dict[str, tuple[int, dict[tuple[str, str], dict[str, int]]]] = {}

_PHATIC_STRIP_RE = re.compile(r"@\S+|\[[^\]\n]{1,20}\]|[\s\W_]+", re.UNICODE)
_AT_TARGET_RE = re.compile(r"@([^\s@，。！？,.:;；：()（）\[\]]+)")
_PHATIC_WORDS = frozenset({
    "欢迎", "欢迎欢迎", "热烈欢迎", "欢迎加入", "欢迎大佬", "欢迎新同事", "欢迎来到",
    "恭喜", "恭喜恭喜", "赞", "点赞", "棒", "厉害", "牛", "牛逼", "666", "1",
    "收到", "好的", "好滴", "好哒", "好嘞", "好", "嗯", "嗯嗯", "哦", "哦哦",
    "ok", "okay", "yes", "no", "thx", "thanks", "thankyou", "谢谢", "感谢", "多谢",
    "辛苦", "辛苦了", "麻烦了", "了解", "明白", "知道了", "没问题", "可以", "行", "行的",
    "哈哈", "哈哈哈", "哈哈哈哈", "呵呵", "嘿嘿", "同上", "附议", "支持", "加油",
    "早安", "早上好", "晚安", "生日快乐", "新年快乐", "节日快乐", "中秋快乐", "端午安康", "国庆快乐",
    "同喜", "同乐", "鼓掌", "撒花", "拜拜", "再见",
})


def invalidate_interaction_cache() -> None:
    with _INTERACTION_LOCK:
        _INTERACTION_CACHE.clear()


def _is_phatic_message(msg_type: str, content: str, deleted: int = 0) -> bool:
    """True for welcomes, likes, pure emojis, and short politeness acks that shouldn't
    create a false proximity-based interaction in group chats."""
    if deleted:
        return True
    if msg_type in ("sticker", "emoji"):
        return True
    if msg_type not in ("text", "post"):
        return False
    s = (content or "").strip()
    if not s or _is_placeholder_content(s, deleted):
        return True
    cleaned = _PHATIC_STRIP_RE.sub("", s).lower()
    if not cleaned:
        return True
    cleaned = cleaned.rstrip("呀啊哦啦哈嘛吧呢的了")
    if not cleaned:
        return True
    if cleaned in _PHATIC_WORDS:
        return True
    if len(cleaned) <= 12 and (
        cleaned.startswith("欢迎")
        or cleaned.startswith("热烈欢迎")
        or cleaned.startswith("恭喜")
    ):
        return True
    if set(cleaned) <= {"哈", "呵", "嘿", "嗯", "哦", "6", "1"}:
        return True
    return False


def _owner_mention_tags(owner_names: set[str]) -> set[str]:
    tags: set[str] = set()
    for nm in owner_names:
        s = (nm or "").strip()
        if not s:
            continue
        tags.add(f"@{s}")
        if len(s) >= 3 and _CJK_RUN_RE.fullmatch(s):
            tags.add(f"@{s[1:]}")
    return tags


def _extract_at_targets(content: str) -> list[str]:
    if not content or "@" not in content:
        return []
    targets: list[str] = []
    for m in _AT_TARGET_RE.findall(content):
        low = m.lower()
        if low in ("all", "所有人", "全体成员"):
            continue
        targets.append(m)
    return targets


def _name_matches_at(sender_name: str, at_targets: list[str]) -> bool:
    if not sender_name or not at_targets:
        return False
    sn = sender_name.strip()
    sn_norm = _normalize_name(sn)
    for t in at_targets:
        if t == sn or (len(t) >= 2 and t in sn):
            return True
        t_norm = _normalize_name(t)
        if t_norm and sn_norm and (t_norm == sn_norm or (len(t_norm) >= 2 and t_norm in sn_norm)):
            return True
    return False


def classify_group_direct_mids(
    rows: list[Any],
    owner_sids: set[str],
    owner_mentions: set[str],
) -> set[str]:
    """Return message_ids of non-owner messages in a group chat that represent real
    back-and-forth interaction with the owner.

    Counts as direct:
    1. Explicit quote-reply between owner and TA (reply_to_id).
    2. Same non-empty Feishu thread_id where owner also participated.
    3. Substantive @owner by TA, or owner @TA followed by TA's reply within 30 min.
    4. Back-and-forth dialogue session (at least 3 alternating turns: TA->ME->TA or
       ME->TA->ME, within 10 min per gap and <=2 intervening third-party turns,
       with at least 1 substantive non-phatic turn from each side, ignoring
       messages explicitly @-ing a third party).
    """
    if not rows or not owner_sids:
        return set()

    owner_mids: set[str] = set()
    owner_threads: set[str] = set()
    owner_replied_to: set[str] = set()
    sender_names: dict[str, str] = {}
    # Precompute fast lookup: raw/normalized name -> set of non-owner sender_ids
    name_to_sids: dict[str, set[str]] = defaultdict(set)
    sender_norms: dict[str, tuple[str, str]] = {}

    for r in rows:
        mid = str(r[0] or "")
        sid = str(r[1] or "")
        sname = str(r[2] or "").strip()
        rep = str(r[6] or "")
        tid = str(r[7] or "")
        if sid and sname and sid not in sender_names:
            sender_names[sid] = sname
            if sid not in owner_sids:
                sn_norm = _normalize_name(sname)
                sender_norms[sid] = (sname, sn_norm)
                name_to_sids[sname].add(sid)
                if sn_norm:
                    name_to_sids[sn_norm].add(sid)
                    if len(sn_norm) >= 3 and _CJK_RUN_RE.fullmatch(sn_norm):
                        name_to_sids[sn_norm[1:]].add(sid)
        if sid in owner_sids:
            if mid:
                owner_mids.add(mid)
            if tid:
                owner_threads.add(tid)
            if rep:
                owner_replied_to.add(rep)

    if not owner_mids:
        return set()

    def _resolve_at_sids(at_targets: list[str]) -> set[str]:
        matched: set[str] = set()
        for t in at_targets:
            if t in name_to_sids:
                matched.update(name_to_sids[t])
            else:
                tn = _normalize_name(t)
                if tn and tn in name_to_sids:
                    matched.update(name_to_sids[tn])
        return matched

    direct_mids: set[str] = set()
    # Track recent owner @TA timestamps (sender_id -> last ts owner mentioned TA)
    owner_at_ta_ts: dict[str, int] = {}
    turns: list[dict[str, Any]] = []

    for r in rows:
        mid = str(r[0] or "")
        sid = str(r[1] or "")
        sname = str(r[2] or "").strip()
        mtype = str(r[3] or "")
        content = str(r[4] or "")
        cts = int(r[5] or 0)
        rep = str(r[6] or "")
        tid = str(r[7] or "")
        deleted = int(r[8] or 0)
        if not sid:
            continue

        is_own = sid in owner_sids
        phatic = _is_phatic_message(mtype, content, deleted)
        at_targets = _extract_at_targets(content)
        at_sids = _resolve_at_sids(at_targets) if (is_own and at_targets) else set()

        if is_own:
            if at_sids and cts > 0:
                for other_sid in at_sids:
                    owner_at_ta_ts[other_sid] = cts
            m_other_only = False
        else:
            m_own = bool(owner_mentions and any(tag in content for tag in owner_mentions))
            m_other_only = bool(at_targets) and not m_own
            # Rule 1 & 2: Explicit quote-reply or shared thread
            if (rep and rep in owner_mids) or (mid and mid in owner_replied_to) or (tid and tid in owner_threads):
                if mid:
                    direct_mids.add(mid)
            # Rule 3a: Substantive @owner
            elif m_own and not phatic:
                if mid:
                    direct_mids.add(mid)
            # Rule 3b: Reply within 30 min after owner explicitly @TA
            elif cts > 0 and sid in owner_at_ta_ts and 0 <= cts - owner_at_ta_ts[sid] <= 1800:
                if mid:
                    direct_mids.add(mid)

        # Collapse consecutive messages by same sender within 180s into a turn
        if turns and turns[-1]["sid"] == sid and (cts == 0 or turns[-1]["end"] == 0 or cts - turns[-1]["end"] <= 180):
            t = turns[-1]
            if cts > t["end"]:
                t["end"] = cts
            if mid:
                t["mids"].append(mid)
            t["sub"] = t["sub"] or (not phatic)
            t["m_other_only"] = t["m_other_only"] and m_other_only
            if is_own and at_sids:
                t["at_sids"].update(at_sids)
        else:
            turns.append({
                "sid": sid,
                "own": is_own,
                "start": cts,
                "end": cts,
                "mids": [mid] if mid else [],
                "sub": not phatic,
                "m_other_only": m_other_only,
                "at_sids": set(at_sids) if is_own else set(),
            })

    # Rule 4: True back-and-forth dialogue sessions (at least 3 alternating turns:
    # TA -> ME -> TA or ME -> TA -> ME, with substantive content on both sides).
    active: dict[str, list[Any]] = {}  # sid -> [sess_turns, alternations, intervening_other_turns]
    last_owner_turn: dict[str, Any] | None = None
    turns_since_owner = 0

    def _flush_session(sess: list[dict[str, Any]], alt_count: int) -> None:
        if alt_count < 3:
            return
        has_own_sub = any(t["own"] and t["sub"] for t in sess)
        has_ta_sub = any((not t["own"]) and t["sub"] for t in sess)
        if has_own_sub and has_ta_sub:
            for t in sess:
                if not t["own"]:
                    direct_mids.update(t["mids"])

    for t in turns:
        if t["own"]:
            last_owner_turn = t
            turns_since_owner = 0
            for sid, st in list(active.items()):
                sess, alt_count, interv = st
                prev = sess[-1]
                gap_ok = (t["start"] == 0 or prev["end"] == 0 or t["start"] - prev["end"] <= 600)
                if gap_ok and interv <= 2:
                    if not prev["own"]:
                        alt_count += 1
                    sess.append(t)
                    st[1] = alt_count
                    st[2] = 0
                else:
                    _flush_session(sess, alt_count)
                    del active[sid]
        else:
            sid = t["sid"]
            turns_since_owner += 1
            for osid, st in list(active.items()):
                if osid != sid:
                    st[2] += 1
                    if st[2] > 2:
                        _flush_session(st[0], st[1])
                        del active[osid]
            if t["m_other_only"]:
                continue
            if sid in active:
                sess, alt_count, interv = active[sid]
                prev = sess[-1]
                gap_ok = (t["start"] == 0 or prev["end"] == 0 or t["start"] - prev["end"] <= 600)
                if gap_ok and interv <= 2:
                    if prev["own"]:
                        alt_count += 1
                    sess.append(t)
                    active[sid][1] = alt_count
                    active[sid][2] = 0
                else:
                    _flush_session(sess, alt_count)
                    active[sid] = [[t], 1, 0]
            else:
                # Check if owner spoke just before (ME -> TA start of ME -> TA -> ME)
                if (
                    last_owner_turn is not None
                    and turns_since_owner <= 2
                    and (t["start"] == 0 or last_owner_turn["end"] == 0 or t["start"] - last_owner_turn["end"] <= 600)
                ):
                    # If owner explicitly @-ed someone else (not TA), don't pair
                    own_at_sids = last_owner_turn.get("at_sids") or set()
                    if not own_at_sids or sid in own_at_sids:
                        active[sid] = [[last_owner_turn, t], 2, 0]
                    else:
                        active[sid] = [[t], 1, 0]
                else:
                    active[sid] = [[t], 1, 0]

    for sess, alt_count, _ in active.values():
        _flush_session(sess, alt_count)

    return direct_mids


def _owner_info_for_convs(
    db: ArchiveDB,
    cfg: AppConfig,
) -> tuple[dict[str, set[str]], set[tuple[str, str]], dict[str, set[str]]]:
    """Return (owners_by_platform, owner_p2p_convs, owner_mentions_by_platform)."""
    owners = owner_ids(cfg)
    owners_by_plat: dict[str, set[str]] = defaultdict(set)
    for plat, sid in owners:
        owners_by_plat[plat].add(sid)

    owner_names_by_plat: dict[str, set[str]] = defaultdict(set)
    owner_convs: set[tuple[str, str]] = set()
    for plat, sids in owners_by_plat.items():
        ph = ",".join("?" for _ in sids)
        for cid, sname in db.conn.execute(
            f"""
            SELECT DISTINCT conversation_id, sender_name
            FROM messages
            WHERE platform=? AND sender_id IN ({ph}) AND msg_type <> 'system'
            """,
            [plat, *sids],
        ).fetchall():
            owner_convs.add((plat, str(cid)))
            nm = str(sname or "").strip()
            if nm:
                owner_names_by_plat[plat].add(nm)

    owner_mentions_by_plat = {
        plat: _owner_mention_tags(names)
        for plat, names in owner_names_by_plat.items()
    }
    return owners_by_plat, owner_convs, owner_mentions_by_plat


def direct_message_ids_for_convs(
    db: ArchiveDB,
    cfg: AppConfig,
    group_convs: list[tuple[str, str]],
    since_ts: int = 0,
) -> tuple[dict[tuple[str, str], set[str]], set[tuple[str, str]]]:
    """Classify direct-interaction message IDs for a specific list of group conversations,
    and also return the set of (platform, conv_id) where owner participated."""
    owners = owner_ids(cfg)
    if not owners:
        return {}, set()
    owners_by_plat: dict[str, set[str]] = defaultdict(set)
    for plat, sid in owners:
        owners_by_plat[plat].add(sid)

    # Gather owner names (fast lookup from recent messages of each owner)
    owner_names_by_plat: dict[str, set[str]] = defaultdict(set)
    for plat, sids in owners_by_plat.items():
        for sid in sids:
            r = db.conn.execute(
                "SELECT sender_name FROM messages WHERE platform=? AND sender_id=? AND sender_name <> '' ORDER BY created_ts DESC LIMIT 1",
                (plat, sid),
            ).fetchone()
            if r and r[0]:
                owner_names_by_plat[plat].add(str(r[0]).strip())
    owner_mentions_by_plat = {
        plat: _owner_mention_tags(names) for plat, names in owner_names_by_plat.items()
    }

    direct_by_conv: dict[tuple[str, str], set[str]] = {}
    owner_active_convs: set[tuple[str, str]] = set()
    for plat, cid in group_convs:
        plat_owners = owners_by_plat.get(plat)
        if not plat_owners:
            continue
        # Quick check: did owner ever speak in this conversation?
        ph = ",".join("?" for _ in plat_owners)
        has_own = db.conn.execute(
            f"SELECT 1 FROM messages WHERE platform=? AND conversation_id=? AND sender_id IN ({ph}) AND msg_type <> 'system' LIMIT 1",
            [plat, cid, *plat_owners],
        ).fetchone()
        if not has_own:
            continue
        owner_active_convs.add((plat, cid))
        q_p: list[Any] = [plat, cid]
        r_sql = ""
        if since_ts > 0:
            r_sql = " AND created_ts >= ?"
            q_p.append(max(0, since_ts - 1800))
        rows = db.conn.execute(
            f"""
            SELECT message_id, sender_id, sender_name, msg_type, content,
                   created_ts, reply_to_id, thread_id, deleted
            FROM messages
            WHERE platform=? AND conversation_id=? AND msg_type <> 'system'{r_sql}
            ORDER BY created_ts ASC, id ASC
            """,
            q_p,
        ).fetchall()
        direct_by_conv[(plat, cid)] = classify_group_direct_mids(
            rows, plat_owners, owner_mentions_by_plat.get(plat, set())
        )
    return direct_by_conv, owner_active_convs


def owner_participated_p2p(
    db: ArchiveDB,
    cfg: AppConfig,
    p2p_convs: list[tuple[str, str]],
) -> set[tuple[str, str]]:
    """Return subset of p2p_convs where the owner has sent at least 1 non-system message."""
    owners = owner_ids(cfg)
    if not owners or not p2p_convs:
        return set()
    owners_by_plat: dict[str, set[str]] = defaultdict(set)
    for plat, sid in owners:
        owners_by_plat[plat].add(sid)
    active: set[tuple[str, str]] = set()
    for plat, cid in p2p_convs:
        plat_owners = owners_by_plat.get(plat)
        if not plat_owners:
            continue
        ph = ",".join("?" for _ in plat_owners)
        if db.conn.execute(
            f"SELECT 1 FROM messages WHERE platform=? AND conversation_id=? AND sender_id IN ({ph}) AND msg_type <> 'system' LIMIT 1",
            [plat, cid, *plat_owners],
        ).fetchone():
            active.add((plat, cid))
    return active


def interaction_summary_by_sender(
    db: ArchiveDB,
    cfg: AppConfig,
) -> dict[tuple[str, str], dict[str, int]]:
    """Cached per-sender direct interaction stats across all owner-participated chats.
    Uses a single sequential scan of messages (much faster than hundreds of random
    per-conversation B-tree lookups on large SQLite files) and caches by MAX(messages.id)."""
    row = db.conn.execute("SELECT COALESCE(MAX(id), 0) FROM messages").fetchone()
    max_id = int(row[0]) if row else 0
    cache_key = str(db.db_path)
    with _INTERACTION_LOCK:
        cached = _INTERACTION_CACHE.get(cache_key)
        if cached and cached[0] == max_id:
            return cached[1]

    with _INTERACTION_COMPUTE_LOCK:
        with _INTERACTION_LOCK:
            cached = _INTERACTION_CACHE.get(cache_key)
            if cached and cached[0] == max_id:
                return cached[1]

        owners = owner_ids(cfg)
        owners_by_plat: dict[str, set[str]] = defaultdict(set)
        for plat, sid in owners:
            owners_by_plat[plat].add(sid)

        summary: dict[tuple[str, str], dict[str, int]] = {}
        if not owners_by_plat:
            with _INTERACTION_LOCK:
                _INTERACTION_CACHE[cache_key] = (max_id, summary)
            return summary

        conv_types: dict[tuple[str, str], str] = {
            (str(r[0]), str(r[1])): str(r[2] or "unknown")
            for r in db.conn.execute("SELECT platform, conversation_id, chat_type FROM conversations").fetchall()
        }

        owner_names_by_plat: dict[str, set[str]] = defaultdict(set)
        p2p_owner_active: set[tuple[str, str]] = set()
        # (plat, cid) -> {sid: [count, max_ts]}
        p2p_senders: dict[tuple[str, str], dict[str, list[int]]] = defaultdict(dict)
        # (plat, cid) -> list of lightweight tuples (id, mid, sid, sname, mtype, content, cts, rep, tid, deleted)
        group_rows: dict[tuple[str, str], list[tuple[Any, ...]]] = defaultdict(list)
        group_owner_active: set[tuple[str, str]] = set()

        cur = db.conn.execute(
            """
            SELECT id, platform, conversation_id, message_id, sender_id, sender_name,
                   msg_type, substr(content, 1, 200), created_ts, reply_to_id, thread_id, deleted
            FROM messages
            WHERE msg_type <> 'system'
            """
        )
        for r in cur:
            row_id = int(r[0])
            plat = str(r[1])
            cid = str(r[2])
            mid = str(r[3] or "")
            sid = str(r[4] or "")
            if not sid:
                continue
            plat_owners = owners_by_plat.get(plat)
            if not plat_owners:
                continue
            is_own = sid in plat_owners
            sname = str(r[5] or "")
            if is_own and sname:
                owner_names_by_plat[plat].add(sname.strip())
            ckey = (plat, cid)
            ctype = conv_types.get(ckey, "unknown")
            cts = int(r[8] or 0)
            if ctype == "p2p":
                if is_own:
                    p2p_owner_active.add(ckey)
                else:
                    st = p2p_senders[ckey].get(sid)
                    if st is None:
                        p2p_senders[ckey][sid] = [1, cts]
                    else:
                        st[0] += 1
                        if cts > st[1]:
                            st[1] = cts
            else:
                if is_own:
                    group_owner_active.add(ckey)
                group_rows[ckey].append((
                    cts,
                    row_id,
                    mid,
                    sid,
                    sname,
                    str(r[6] or ""),
                    str(r[7] or ""),
                    cts,
                    str(r[9] or ""),
                    str(r[10] or ""),
                    int(r[11] or 0),
                ))

        def _entry(plat: str, sid: str) -> dict[str, int]:
            e = summary.get((plat, sid))
            if e is None:
                e = {"direct": 0, "direct_p2p": 0, "direct_group": 0, "direct_last_ts": 0}
                summary[(plat, sid)] = e
            return e

        for ckey in p2p_owner_active:
            plat = ckey[0]
            for sid, (cnt, lts) in p2p_senders.get(ckey, {}).items():
                e = _entry(plat, sid)
                e["direct"] += cnt
                e["direct_p2p"] += cnt
                if lts > e["direct_last_ts"]:
                    e["direct_last_ts"] = lts
        p2p_senders.clear()

        owner_mentions_by_plat = {
            plat: _owner_mention_tags(names)
            for plat, names in owner_names_by_plat.items()
        }

        for ckey in group_owner_active:
            rows = group_rows.pop(ckey, None)
            if not rows:
                continue
            rows.sort(key=lambda x: (x[0], x[1]))
            # Strip sort prefix (cts, row_id) -> match classify_group_direct_mids tuple layout
            norm_rows = [r[2:] for r in rows]
            plat = ckey[0]
            plat_owners = owners_by_plat.get(plat, set())
            direct_mids = classify_group_direct_mids(
                norm_rows, plat_owners, owner_mentions_by_plat.get(plat, set())
            )
            if not direct_mids:
                continue
            for nr in norm_rows:
                mid = nr[0]
                sid = nr[1]
                if sid in plat_owners or mid not in direct_mids:
                    continue
                e = _entry(plat, sid)
                e["direct"] += 1
                e["direct_group"] += 1
                cts = int(nr[5] or 0)
                if cts > e["direct_last_ts"]:
                    e["direct_last_ts"] = cts
        group_rows.clear()

        with _INTERACTION_LOCK:
            _INTERACTION_CACHE[cache_key] = (max_id, summary)
        return summary


def owner_ids(cfg: AppConfig) -> set[tuple[str, str]]:
    res: set[tuple[str, str]] = set()
    for plat, ids in (cfg.owner_sender_ids or {}).items():
        for sid in ids or ():
            if sid:
                res.add((str(plat), str(sid)))
    return res


def identity_key(platform: str, sender_id: str) -> str:
    return f"{platform}:{sender_id}"


def parse_identity_key(key: str) -> tuple[str, str] | None:
    if ":" not in key:
        return None
    plat, sid = key.split(":", 1)
    if plat in ("feishu", "dingtalk") and sid:
        return plat, sid
    return None


def contact_map(db: ArchiveDB) -> dict[tuple[str, str], str]:
    rows = db.conn.execute("SELECT platform, sender_id, contact_key FROM contact_links").fetchall()
    return {(str(r["platform"]), str(r["sender_id"])): str(r["contact_key"]) for r in rows}


def _ts_to_str(ts: int | None) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (OSError, OverflowError, ValueError):
        return ""


def _parse_tags(raw: str) -> list[str]:
    if not raw:
        return []
    seen: list[str] = []
    for part in _TAG_SPLIT_RE.split(raw):
        t = part.strip()
        if t and t not in seen:
            seen.append(t)
    return seen


def _find_avatar(cfg: AppConfig, identities: list[dict[str, Any]]) -> str:
    for ident in identities:
        rel = _avatar_rel_path(ident["platform"], ident["sender_id"])
        if (cfg.media_dir / rel).is_file():
            return rel.as_posix()
    return ""


def _load_all_notes(db: ArchiveDB) -> dict[str, dict[str, Any]]:
    rows = db.conn.execute(
        "SELECT contact_key, display_name, role, org, tags, note, updated_at FROM contact_notes"
    ).fetchall()
    return {str(r["contact_key"]): dict(r) for r in rows}


def _raw_identities(db: ArchiveDB, min_messages: int = 3) -> list[dict[str, Any]]:
    rows = db.conn.execute(
        f"""
        SELECT platform, sender_id, sender_name,
               MAX(created_ts) AS last_ts,
               COUNT(*) AS n,
               MIN(NULLIF(created_ts, 0)) AS first_ts,
               COUNT(DISTINCT conversation_id) AS convs
        FROM messages m
        WHERE sender_id <> ''
          AND sender_id NOT LIKE 'cli_%'
          AND msg_type <> 'system'
          AND NOT {_sender_noise('m')}
        GROUP BY platform, sender_id
        HAVING n >= ?
        """,
        (min_messages,),
    ).fetchall()
    return [dict(r) for r in rows]


def _p2p_senders(db: ArchiveDB) -> set[tuple[str, str]]:
    rows = db.conn.execute(
        """
        SELECT DISTINCT m.platform, m.sender_id
        FROM conversations c
        JOIN messages m
          ON m.platform = c.platform AND m.conversation_id = c.conversation_id
        WHERE c.chat_type = 'p2p' AND m.sender_id <> ''
        """
    ).fetchall()
    return {(str(r["platform"]), str(r["sender_id"])) for r in rows}


def list_contacts(
    db: ArchiveDB,
    cfg: AppConfig,
    q: str = "",
    platform: str = "all",
    sort: str = "messages",
    scope: str = "direct",
) -> dict[str, Any]:
    if scope not in ("direct", "group_other", "all"):
        scope = "direct"
    owners = owner_ids(cfg)
    cmap = contact_map(db)
    notes = _load_all_notes(db)
    p2p_set = _p2p_senders(db)
    raw = _raw_identities(db, min_messages=3)
    inter_map = interaction_summary_by_sender(db, cfg)

    groups: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in raw:
        plat, sid = str(r["platform"]), str(r["sender_id"])
        if (plat, sid) in owners:
            continue
        ckey = cmap.get((plat, sid), identity_key(plat, sid))
        groups[ckey].append(r)

    q_norm = (q or "").strip().lower()
    all_matched: list[dict[str, Any]] = []
    for ckey, rows in groups.items():
        rows.sort(key=lambda x: (-int(x["n"]), -int(x["last_ts"] or 0)))
        identities = [
            {
                "platform": str(r["platform"]),
                "sender_id": str(r["sender_id"]),
                "name": str(r["sender_name"] or r["sender_id"]),
                "messages": int(r["n"]),
            }
            for r in rows
        ]
        platforms = sorted({i["platform"] for i in identities})
        if platform in ("feishu", "dingtalk") and platform not in platforms:
            continue

        note = notes.get(ckey) or {}
        display_name = str(note.get("display_name") or "").strip() or identities[0]["name"]
        role = str(note.get("role") or "").strip()
        org = str(note.get("org") or "").strip()
        tags = _parse_tags(str(note.get("tags") or ""))

        if q_norm:
            haystack = " ".join(
                [display_name, role, org, *tags, *(i["name"] for i in identities)]
            ).lower()
            if q_norm not in haystack:
                continue

        total_msgs = sum(int(r["n"]) for r in rows)
        first_candidates = [int(r["first_ts"]) for r in rows if r["first_ts"]]
        first_ts = min(first_candidates) if first_candidates else 0
        last_ts = max(int(r["last_ts"] or 0) for r in rows)
        convs = sum(int(r["convs"]) for r in rows)
        has_p2p = any((i["platform"], i["sender_id"]) in p2p_set for i in identities)

        direct_msgs = 0
        direct_p2p = 0
        direct_group = 0
        direct_last_ts = 0
        for i in identities:
            st = inter_map.get((i["platform"], i["sender_id"]))
            if st:
                direct_msgs += st["direct"]
                direct_p2p += st["direct_p2p"]
                direct_group += st["direct_group"]
                if st["direct_last_ts"] > direct_last_ts:
                    direct_last_ts = st["direct_last_ts"]
        group_other_msgs = max(0, total_msgs - direct_msgs)

        all_matched.append({
            "key": ckey,
            "name": display_name,
            "identities": identities,
            "platforms": platforms,
            "messages": total_msgs,
            "direct_messages": direct_msgs,
            "direct_p2p": direct_p2p,
            "direct_group": direct_group,
            "group_other_messages": group_other_msgs,
            "has_direct": direct_msgs > 0,
            "first_at": _ts_to_str(first_ts),
            "last_at": _ts_to_str(direct_last_ts if (scope == "direct" and direct_last_ts) else last_ts),
            "first_ts": first_ts,
            "last_ts": last_ts,
            "direct_last_ts": direct_last_ts,
            "conversations": convs,
            "has_p2p": has_p2p,
            "avatar_path": _find_avatar(cfg, identities),
            "role": role,
            "org": org,
            "tags": tags,
        })

    direct_count = sum(1 for x in all_matched if x["has_direct"])
    group_other_count = len(all_matched) - direct_count
    scope_counts = {
        "direct": direct_count,
        "group_other": group_other_count,
        "all": len(all_matched),
    }

    if scope == "direct":
        items = [x for x in all_matched if x["has_direct"]]
    elif scope == "group_other":
        items = [x for x in all_matched if not x["has_direct"]]
    else:
        items = all_matched

    if sort == "recent":
        if scope == "direct":
            items.sort(key=lambda x: (-x["direct_last_ts"], -x["direct_messages"]))
        else:
            items.sort(key=lambda x: (-x["last_ts"], -x["messages"]))
    elif sort == "tenure":
        items.sort(key=lambda x: (-(x["last_ts"] - x["first_ts"] if x["first_ts"] else 0), -x["messages"]))
    else:
        if scope == "direct":
            items.sort(key=lambda x: (-x["direct_messages"], -x["direct_last_ts"]))
        else:
            items.sort(key=lambda x: (-x["messages"], -x["last_ts"]))

    for item in items:
        item.pop("first_ts", None)
        item.pop("last_ts", None)
        item.pop("direct_last_ts", None)
    return {"items": items, "total": len(items), "scope": scope, "counts": scope_counts}


def period_breakdown(
    db: ArchiveDB,
    cfg: AppConfig,
    since: str,
    until: str,
    platform: str = "all",
    exclude_bots: bool = False,
    hour: int | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """Return Level-2 breakdown for a date range: top people talked with + top conversations."""
    since_s = (since or "").strip()[:10]
    until_s = (until or "").strip()[:10]
    if not since_s or not until_s:
        raise ValueError("since and until are required")
    try:
        dt_start = datetime.strptime(since_s, "%Y-%m-%d")
        dt_end = datetime.strptime(until_s, "%Y-%m-%d") + timedelta(days=1) - timedelta(seconds=1)
    except ValueError as exc:
        raise ValueError("Invalid date format, expected YYYY-MM-DD") from exc
    if dt_end < dt_start:
        raise ValueError("until must not be earlier than since")

    since_ts = int(dt_start.timestamp())
    until_ts = int(dt_end.timestamp())
    platforms = (platform,) if platform in ("feishu", "dingtalk") else ("feishu", "dingtalk")
    plat_ph = ",".join("?" for _ in platforms)

    conds = [
        f"m.platform IN ({plat_ph})",
        "m.created_ts BETWEEN ? AND ?",
        "m.msg_type <> 'system'",
    ]
    params: list[Any] = [*platforms, since_ts, until_ts]
    if hour is not None:
        conds.append("CAST(substr(m.created_at, 12, 2) AS INTEGER) = ?")
        params.append(int(hour))
    if exclude_bots:
        conds.append(f"NOT {_sender_noise('m')}")
        conds.append(
            "NOT EXISTS (SELECT 1 FROM conversations c2 "
            "WHERE c2.platform=m.platform AND c2.conversation_id=m.conversation_id "
            "AND (COALESCE(c2.is_bot_chat,0)=1 OR COALESCE(c2.name,'') LIKE '%通知群%'))"
        )
    where_sql = " AND ".join(conds)

    # Summary totals
    tot_row = db.conn.execute(
        f"""
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN m.platform='feishu' THEN 1 ELSE 0 END) AS fs,
               SUM(CASE WHEN m.platform='dingtalk' THEN 1 ELSE 0 END) AS dt
        FROM messages m
        WHERE {where_sql}
        """,
        params,
    ).fetchone()
    total_messages = int(tot_row["total"] or 0) if tot_row else 0
    feishu_messages = int(tot_row["fs"] or 0) if tot_row else 0
    dingtalk_messages = int(tot_row["dt"] or 0) if tot_row else 0

    # Top conversations in period
    conv_rows = db.conn.execute(
        f"""
        SELECT m.platform, m.conversation_id,
               COALESCE(c.name, m.conversation_id) AS name,
               COALESCE(c.chat_type, 'unknown') AS chat_type,
               COUNT(*) AS n,
               COUNT(DISTINCT NULLIF(m.sender_id, '')) AS participants
        FROM messages m
        LEFT JOIN conversations c
          ON c.platform = m.platform AND c.conversation_id = m.conversation_id
        WHERE {where_sql}
        GROUP BY m.platform, m.conversation_id
        ORDER BY n DESC
        """,
        params,
    ).fetchall()
    unique_conversations = len(conv_rows)
    conversations_out = [
        {
            "platform": str(r["platform"]),
            "conversation_id": str(r["conversation_id"]),
            "name": str(r["name"] or r["conversation_id"]),
            "chat_type": str(r["chat_type"] or "unknown"),
            "messages": int(r["n"]),
            "participants": int(r["participants"] or 0),
        }
        for r in conv_rows[:limit]
    ]

    # Top people in period (exclude owner and bots/noise, merge linked identities)
    owners = owner_ids(cfg)
    cmap = contact_map(db)
    notes = _load_all_notes(db)
    sender_rows = db.conn.execute(
        f"""
        SELECT m.platform, m.sender_id, m.sender_name,
               COUNT(*) AS n,
               SUM(CASE WHEN COALESCE(c.chat_type, '') = 'p2p' THEN 1 ELSE 0 END) AS p2p_n,
               COUNT(DISTINCT m.conversation_id) AS convs
        FROM messages m
        LEFT JOIN conversations c
          ON c.platform = m.platform AND c.conversation_id = m.conversation_id
        WHERE {where_sql}
          AND m.sender_id <> ''
          AND m.sender_id NOT LIKE 'cli_%'
          AND NOT {_sender_noise('m')}
        GROUP BY m.platform, m.sender_id
        """,
        params,
    ).fetchall()

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in sender_rows:
        plat, sid = str(r["platform"]), str(r["sender_id"])
        if (plat, sid) in owners:
            continue
        ckey = cmap.get((plat, sid), identity_key(plat, sid))
        grouped[ckey].append(dict(r))

    people_all: list[dict[str, Any]] = []
    for ckey, rows in grouped.items():
        rows.sort(key=lambda x: -int(x["n"]))
        identities = [
            {
                "platform": str(r["platform"]),
                "sender_id": str(r["sender_id"]),
                "name": str(r["sender_name"] or r["sender_id"]),
                "messages": int(r["n"]),
            }
            for r in rows
        ]
        note = notes.get(ckey) or {}
        display_name = str(note.get("display_name") or "").strip() or identities[0]["name"]
        total_n = sum(int(r["n"]) for r in rows)
        p2p_n = sum(int(r["p2p_n"] or 0) for r in rows)
        people_all.append({
            "key": ckey,
            "name": display_name,
            "search_name": identities[0]["name"],
            "platforms": sorted({i["platform"] for i in identities}),
            "messages": total_n,
            "p2p_messages": p2p_n,
            "group_messages": max(0, total_n - p2p_n),
            "conversations": sum(int(r["convs"] or 0) for r in rows),
            "avatar_path": _find_avatar(cfg, identities),
            "role": str(note.get("role") or "").strip(),
            "org": str(note.get("org") or "").strip(),
        })

    # Prioritize people with P2P or high message volume
    people_all.sort(key=lambda x: (-x["messages"], -x["p2p_messages"], x["name"]))
    return {
        "since": since_s,
        "until": until_s,
        "hour": hour,
        "total_messages": total_messages,
        "feishu_messages": feishu_messages,
        "dingtalk_messages": dingtalk_messages,
        "unique_people": len(people_all),
        "unique_conversations": unique_conversations,
        "people": people_all[:limit],
        "conversations": conversations_out,
    }


def _normalize_name(name: str) -> str:
    stripped = _PAREN_RE.sub("", name or "").strip()
    cjk = "".join(_CJK_RUN_RE.findall(stripped))
    if cjk:
        return cjk
    return re.sub(r"[^a-z0-9]", "", stripped.lower())


def merge_suggestions(db: ArchiveDB, cfg: AppConfig) -> list[dict[str, Any]]:
    owners = owner_ids(cfg)
    cmap = contact_map(db)
    raw = _raw_identities(db, min_messages=5)

    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in raw:
        plat, sid = str(r["platform"]), str(r["sender_id"])
        if (plat, sid) in owners:
            continue
        name = str(r["sender_name"] or "").strip()
        norm = _normalize_name(name)
        if len(norm) < 2:
            continue
        ckey = cmap.get((plat, sid), identity_key(plat, sid))
        buckets[norm].append({
            "platform": plat,
            "sender_id": sid,
            "name": name,
            "messages": int(r["n"]),
            "contact_key": ckey,
        })

    suggestions: list[dict[str, Any]] = []
    for norm, idents in buckets.items():
        if len({i["platform"] for i in idents}) < 2:
            continue
        if len({i["contact_key"] for i in idents}) < 2:
            continue
        idents.sort(key=lambda x: (-x["messages"], x["platform"]))
        suggestions.append({
            "name": norm,
            "identities": idents,
        })

    suggestions.sort(key=lambda s: -sum(i["messages"] for i in s["identities"]))
    return suggestions


def merge(db: ArchiveDB, target_key: str, source_key: str) -> dict[str, Any]:
    target_key = (target_key or "").strip()
    source_key = (source_key or "").strip()
    if not target_key or not source_key or target_key == source_key:
        raise ValueError("Invalid target_key or source_key")

    with db.conn:
        # Resolve target_key if it is an identity already linked elsewhere
        t_parsed = parse_identity_key(target_key)
        if t_parsed:
            row = db.conn.execute(
                "SELECT contact_key FROM contact_links WHERE platform=? AND sender_id=?",
                t_parsed,
            ).fetchone()
            if row:
                target_key = str(row["contact_key"])

        to_link: set[tuple[str, str]] = set()
        for r in db.conn.execute(
            "SELECT platform, sender_id FROM contact_links WHERE contact_key=?",
            (source_key,),
        ).fetchall():
            to_link.add((str(r["platform"]), str(r["sender_id"])))
        s_parsed = parse_identity_key(source_key)
        if s_parsed:
            to_link.add(s_parsed)
        if t_parsed:
            to_link.add(t_parsed)

        if not to_link:
            raise ValueError("No identities found to merge")

        db.conn.executemany(
            "INSERT OR REPLACE INTO contact_links (platform, sender_id, contact_key) VALUES (?, ?, ?)",
            [(p, sid, target_key) for p, sid in to_link],
        )

        # Move note from source to target only if target has no note yet
        src_note = db.conn.execute(
            "SELECT display_name, role, org, tags, note, updated_at FROM contact_notes WHERE contact_key=?",
            (source_key,),
        ).fetchone()
        if src_note:
            tgt_note = db.conn.execute(
                "SELECT contact_key FROM contact_notes WHERE contact_key=?",
                (target_key,),
            ).fetchone()
            if not tgt_note:
                db.conn.execute(
                    """
                    INSERT INTO contact_notes (contact_key, display_name, role, org, tags, note, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        target_key,
                        src_note["display_name"],
                        src_note["role"],
                        src_note["org"],
                        src_note["tags"],
                        src_note["note"],
                        src_note["updated_at"],
                    ),
                )
            db.conn.execute("DELETE FROM contact_notes WHERE contact_key=?", (source_key,))

    return {"contact_key": target_key, "linked": len(to_link)}


def unmerge(db: ArchiveDB, platform: str, sender_id: str) -> dict[str, Any]:
    platform = (platform or "").strip()
    sender_id = (sender_id or "").strip()
    if not platform or not sender_id:
        raise ValueError("platform and sender_id are required")
    with db.conn:
        cur = db.conn.execute(
            "DELETE FROM contact_links WHERE platform=? AND sender_id=?",
            (platform, sender_id),
        )
    return {"deleted": cur.rowcount, "contact_key": identity_key(platform, sender_id)}


def get_note(db: ArchiveDB, key: str) -> dict[str, Any]:
    row = db.conn.execute(
        "SELECT contact_key, display_name, role, org, tags, note, updated_at FROM contact_notes WHERE contact_key=?",
        (key,),
    ).fetchone()
    if not row:
        return {
            "contact_key": key,
            "display_name": "",
            "role": "",
            "org": "",
            "tags": "",
            "tags_list": [],
            "note": "",
            "updated_at": "",
        }
    d = dict(row)
    d["tags_list"] = _parse_tags(d.get("tags", ""))
    return d


def save_note(db: ArchiveDB, key: str, fields: dict[str, Any]) -> dict[str, Any]:
    key = (key or "").strip()
    if not key:
        raise ValueError("key is required")
    display_name = str(fields.get("display_name") or "").strip()
    role = str(fields.get("role") or "").strip()
    org = str(fields.get("org") or "").strip()
    raw_tags = fields.get("tags")
    if isinstance(raw_tags, list):
        tags = ", ".join(str(t).strip() for t in raw_tags if str(t).strip())
    else:
        tags = str(raw_tags or "").strip()
    note = str(fields.get("note") or "").strip()
    updated_at = now_iso()
    with db.conn:
        db.conn.execute(
            """
            INSERT INTO contact_notes (contact_key, display_name, role, org, tags, note, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(contact_key) DO UPDATE SET
                display_name = excluded.display_name,
                role = excluded.role,
                org = excluded.org,
                tags = excluded.tags,
                note = excluded.note,
                updated_at = excluded.updated_at
            """,
            (key, display_name, role, org, tags, note, updated_at),
        )
    return get_note(db, key)


def _is_placeholder_content(text: str, deleted: int = 0) -> bool:
    if deleted:
        return True
    s = (text or "").strip()
    if not s:
        return True
    if "exceeded the retention period" in s or "This message was recalled" in s:
        return True
    if s.startswith(("[Invalid ", "<forwarded_messages", "[nonsupport]")):
        return True
    return False


def _extract_tokens(text: str, *, collect_neighbors: dict[str, tuple[Counter[str], Counter[str]]] | None = None) -> set[str]:
    if _is_placeholder_content(text):
        return set()
    stripped = text.lstrip()
    if "通话时长" in text or stripped.startswith(("[语音通话", "[视频通话")):
        return set()
    cleaned = _URL_RE.sub(" ", text)
    cleaned = _META_KV_RE.sub(" ", cleaned)
    cleaned = _AT_RE.sub(" ", cleaned)
    cleaned = _BRACKET_RE.sub(" ", cleaned)
    tokens: set[str] = set()
    for run in _CJK_RUN_RE.findall(cleaned):
        for sub in _PARTICLE_SPLIT_RE.split(run):
            length = len(sub)
            if length < 2:
                continue
            for n in (2, 3, 4, 5):
                if length < n:
                    break
                for i in range(length - n + 1):
                    gram = sub[i : i + n]
                    if gram[0] in _EDGE_STOP_CHARS or gram[-1] in _EDGE_STOP_CHARS:
                        continue
                    if gram not in _STOPWORDS:
                        tokens.add(gram)
                        if collect_neighbors is not None:
                            left_c = sub[i - 1] if i > 0 else "^"
                            right_c = sub[i + n] if i + n < length else "$"
                            pair = collect_neighbors.get(gram)
                            if pair is None:
                                pair = (Counter(), Counter())
                                collect_neighbors[gram] = pair
                            pair[0][left_c] += 1
                            pair[1][right_c] += 1
    for word in _ASCII_TOKEN_RE.findall(cleaned):
        w = word.lower()
        if len(w) >= 2 and w not in _STOPWORDS and not w.isdigit():
            tokens.add(w)
    return tokens


def _pick_keywords(
    ta_doc_freq: Counter[str],
    ta_token_docs: int,
    df_bg: Counter[str],
    n_bg: int,
    top_k: int = 24,
    neighbors: dict[str, tuple[Counter[str], Counter[str]]] | None = None,
) -> list[dict[str, Any]]:
    if ta_token_docs <= 0:
        return []
    min_df = 2 if ta_token_docs < 200 else 3
    candidates: dict[str, float] = {}
    for term, cnt in ta_doc_freq.items():
        if cnt < min_df:
            continue
        idf = math.log((n_bg + 1) / (df_bg.get(term, 0) + 1))
        if idf <= 0:
            continue
        is_cjk = "\u3400" <= term[0] <= "\u9fff"
        bonus = (
            1.30 if (is_cjk and len(term) == 5)
            else 1.25 if (is_cjk and len(term) == 4)
            else 1.18 if (is_cjk and len(term) == 3)
            else 1.0
        )
        candidates[term] = (cnt / ta_token_docs) * idf * bonus

    cjk_by_len = {
        n: [t for t in candidates if "\u3400" <= t[0] <= "\u9fff" and len(t) == n]
        for n in (5, 4, 3, 2)
    }
    dropped: set[str] = set()

    # Drop accidental 4-char/5-char glue with weak cohesion vs their 2-char halves
    for n in (5, 4):
        for t in cjk_by_len[n]:
            h1, h2 = t[:2], t[-2:]
            if h1 in ta_doc_freq and h2 in ta_doc_freq:
                if ta_doc_freq[t] / max(1, min(ta_doc_freq[h1], ta_doc_freq[h2])) < 0.25:
                    dropped.add(t)

    # Left/right boundary lock: if a CJK term is almost always preceded or followed by
    # the exact same single CJK character (>= 70%), it is a truncated slice of a longer phrase.
    if neighbors:
        for n in (4, 3, 2):
            for t in cjk_by_len[n]:
                if t in dropped:
                    continue
                pair = neighbors.get(t)
                if not pair:
                    continue
                left_ctr, right_ctr = pair
                total_occ = sum(left_ctr.values())
                if total_occ < 3:
                    continue
                top_l, cnt_l = left_ctr.most_common(1)[0]
                top_r, cnt_r = right_ctr.most_common(1)[0]
                if (top_l != "^" and top_l not in _EDGE_STOP_CHARS and cnt_l / total_occ >= 0.70) or (
                    top_r != "$" and top_r not in _EDGE_STOP_CHARS and cnt_r / total_occ >= 0.70
                ):
                    dropped.add(t)

    # Subsumption: a surviving longer term covering >= 60% of a shorter sub-term absorbs it
    for n in (5, 4, 3):
        for long_t in cjk_by_len[n]:
            if long_t in dropped:
                continue
            long_cnt = ta_doc_freq[long_t]
            for sub_len in range(2, n):
                for i in range(n - sub_len + 1):
                    sub = long_t[i : i + sub_len]
                    if sub in candidates and sub not in dropped:
                        if long_cnt / ta_doc_freq[sub] >= 0.60:
                            dropped.add(sub)

    scored = [
        (score, ta_doc_freq[t], t)
        for t, score in candidates.items()
        if t not in dropped
    ]
    scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
    return [
        {"term": term, "count": cnt, "score": round(score, 5)}
        for score, cnt, term in scored[:top_k]
    ]


def _background_df(db: ArchiveDB) -> tuple[int, Counter[str]]:
    cache_key = str(db.db_path)
    now = time.monotonic()
    with _BG_DF_LOCK:
        cached = _BG_DF_CACHE.get(cache_key)
        if cached and now - cached[0] < _BG_DF_TTL:
            return cached[1], cached[2]

    rows = db.conn.execute(
        f"""
        SELECT m.content
        FROM messages m
        LEFT JOIN conversations c
          ON c.platform = m.platform AND c.conversation_id = m.conversation_id
        WHERE m.msg_type IN ('text', 'post')
          AND m.deleted = 0
          AND m.content <> ''
          AND {HUMAN_MESSAGES_SQL}
        ORDER BY m.created_ts DESC, m.id DESC
        LIMIT 60000
        """
    ).fetchall()
    df: Counter[str] = Counter()
    total_docs = 0
    for (content,) in rows:
        toks = _extract_tokens(str(content))
        if toks:
            total_docs += 1
            df.update(toks)
    with _BG_DF_LOCK:
        _BG_DF_CACHE[cache_key] = (now, total_docs, df)
    return total_docs, df


def _resolve_identities(db: ArchiveDB, key: str) -> tuple[str, list[tuple[str, str]]]:
    key = (key or "").strip()
    if not key:
        return "", []
    cmap = contact_map(db)
    parsed = parse_identity_key(key)
    if parsed and parsed in cmap:
        canonical = cmap[parsed]
    else:
        canonical = key

    idents: set[tuple[str, str]] = set()
    for (plat, sid), ck in cmap.items():
        if ck == canonical:
            idents.add((plat, sid))
    c_parsed = parse_identity_key(canonical)
    if c_parsed:
        # Include canonical itself if not linked to a different key
        if cmap.get(c_parsed, canonical) == canonical:
            idents.add(c_parsed)
    return canonical, sorted(idents)


def _summarize_deltas(deltas_sec: list[int]) -> dict[str, Any]:
    if not deltas_sec:
        return {"median_min": None, "p75_min": None, "within5_ratio": None, "samples": 0}
    ordered = sorted(deltas_sec)
    n = len(ordered)
    med = statistics.median(ordered) / 60.0
    p75_idx = min(n - 1, int(math.floor(0.75 * (n - 1))))
    p75 = ordered[p75_idx] / 60.0
    within5 = sum(1 for d in ordered if d <= 300) / n
    return {
        "median_min": round(med, 1),
        "p75_min": round(p75, 1),
        "within5_ratio": round(within5, 3),
        "samples": n,
    }


def profile(
    db: ArchiveDB,
    cfg: AppConfig,
    key: str,
    range_key: str = "all",
    scope: str = "all",
) -> dict[str, Any]:
    if range_key not in ("all", "12m", "90d"):
        raise ValueError("Invalid range")
    if scope not in ("all", "direct", "group_other"):
        raise ValueError("Invalid scope")

    canonical, idents = _resolve_identities(db, key)
    if not idents:
        raise LookupError("Contact not found")

    ta_clause = "(" + " OR ".join("(m.platform=? AND m.sender_id=?)" for _ in idents) + ")"
    ta_params: list[Any] = []
    for p, sid in idents:
        ta_params.extend([p, sid])

    # All-time metadata & identity breakdown
    ident_rows = db.conn.execute(
        f"""
        SELECT m.platform, m.sender_id, m.sender_name,
               COUNT(*) AS n,
               MIN(NULLIF(m.created_ts, 0)) AS first_ts,
               MAX(m.created_ts) AS last_ts
        FROM messages m
        WHERE {ta_clause} AND m.msg_type <> 'system'
        GROUP BY m.platform, m.sender_id
        """,
        ta_params,
    ).fetchall()
    if not ident_rows:
        raise LookupError("Contact has no messages")

    ident_rows_sorted = sorted(ident_rows, key=lambda r: (-int(r["n"]), -int(r["last_ts"] or 0)))
    identities_out = [
        {
            "platform": str(r["platform"]),
            "sender_id": str(r["sender_id"]),
            "name": str(r["sender_name"] or r["sender_id"]),
            "messages": int(r["n"]),
        }
        for r in ident_rows_sorted
    ]
    all_first_candidates = [int(r["first_ts"]) for r in ident_rows if r["first_ts"]]
    all_first_ts = min(all_first_candidates) if all_first_candidates else 0
    all_last_ts = max(int(r["last_ts"] or 0) for r in ident_rows)
    tenure_days = max(1, (all_last_ts - all_first_ts) // 86400 + 1) if all_first_ts and all_last_ts else 0

    now_dt = datetime.now()
    if range_key == "12m":
        since_ts = int((now_dt - timedelta(days=365)).timestamp())
    elif range_key == "90d":
        since_ts = int((now_dt - timedelta(days=90)).timestamp())
    else:
        since_ts = 0

    range_sql = " AND m.created_ts >= ?" if since_ts > 0 else ""
    base_params = [*ta_params, since_ts] if since_ts > 0 else list(ta_params)

    # Fetch TA messages in range (lightweight columns)
    ta_msgs = db.conn.execute(
        f"""
        SELECT m.platform, m.conversation_id, m.message_id, m.msg_type,
               m.content, m.created_at, m.created_ts, m.reply_to_id, m.deleted
        FROM messages m
        WHERE {ta_clause} AND m.msg_type <> 'system'{range_sql}
        ORDER BY m.platform, m.conversation_id, m.created_ts ASC, m.id ASC
        """,
        base_params,
    ).fetchall()

    # Classify each TA message into direct interaction with owner vs group_other
    owners = owner_ids(cfg)
    all_conv_keys = {(str(r["platform"]), str(r["conversation_id"])) for r in ta_msgs}
    conv_types_map: dict[tuple[str, str], str] = {}
    for plat, cid in all_conv_keys:
        cr = db.conn.execute(
            "SELECT chat_type FROM conversations WHERE platform=? AND conversation_id=?",
            (plat, cid),
        ).fetchone()
        conv_types_map[(plat, cid)] = str(cr["chat_type"]) if cr and cr["chat_type"] else "unknown"

    p2p_convs = [k for k, ct in conv_types_map.items() if ct == "p2p"]
    group_convs = [k for k, ct in conv_types_map.items() if ct != "p2p"]
    active_p2p = owner_participated_p2p(db, cfg, p2p_convs)
    direct_mids_by_conv, _ = direct_message_ids_for_convs(db, cfg, group_convs, since_ts=since_ts)

    direct_p2p = 0
    direct_group = 0
    group_other_total = 0
    scoped_msgs: list[Any] = []
    all_conv_counts: Counter[tuple[str, str]] = Counter()
    all_conv_last_at: dict[tuple[str, str], str] = {}

    for row in ta_msgs:
        plat = str(row["platform"])
        cid = str(row["conversation_id"])
        mid = str(row["message_id"] or "")
        created_at = str(row["created_at"] or "")
        ckey_conv = (plat, cid)

        all_conv_counts[ckey_conv] += 1
        if created_at > all_conv_last_at.get(ckey_conv, ""):
            all_conv_last_at[ckey_conv] = created_at

        if conv_types_map.get(ckey_conv) == "p2p":
            if ckey_conv in active_p2p:
                is_direct = True
                direct_p2p += 1
            else:
                is_direct = False
                group_other_total += 1
        else:
            is_direct = bool(mid and mid in direct_mids_by_conv.get(ckey_conv, ()))
            if is_direct:
                direct_group += 1
            else:
                group_other_total += 1

        if scope == "all" or (scope == "direct" and is_direct) or (scope == "group_other" and not is_direct):
            scoped_msgs.append(row)

    scope_counts = {
        "all": len(ta_msgs),
        "direct": direct_p2p + direct_group,
        "direct_p2p": direct_p2p,
        "direct_group": direct_group,
        "group_other": group_other_total,
    }

    # Overview + Monthly + Rhythm + Style + Keywords + Catchphrases over scoped_msgs
    plat_counts: Counter[str] = Counter()
    active_days_set: set[str] = set()
    scoped_conv_counts: Counter[tuple[str, str]] = Counter()
    daily_map: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    monthly_map: dict[str, dict[str, int]] = defaultdict(lambda: {"feishu": 0, "dingtalk": 0})
    matrix = [[0] * 24 for _ in range(7)]  # Mon=0 .. Sun=6
    day_hours: dict[str, list[int]] = defaultdict(list)
    hour_totals = [0] * 24
    evening_count = 0
    weekend_count = 0
    timed_count = 0

    text_lengths: list[int] = []
    question_count = 0
    text_msg_count = 0
    ta_doc_freq: Counter[str] = Counter()
    ta_neighbors: dict[str, tuple[Counter[str], Counter[str]]] = {}
    ta_token_docs = 0
    catch_counter: Counter[str] = Counter()

    bursts: list[int] = []
    prev_conv: tuple[str, str] | None = None
    prev_ts = 0
    cur_burst = 0
    scoped_msg_keys: set[tuple[str, str]] = set()

    for row in scoped_msgs:
        plat = str(row["platform"])
        cid = str(row["conversation_id"])
        mid = str(row["message_id"] or "")
        mtype = str(row["msg_type"] or "")
        content = str(row["content"] or "")
        created_at = str(row["created_at"] or "")
        cts = int(row["created_ts"] or 0)

        scoped_msg_keys.add((plat, mid))
        plat_counts[plat] += 1
        scoped_conv_counts[(plat, cid)] += 1

        if cts > 0 and len(created_at) >= 13:
            day_str = created_at[:10]
            ym = created_at[:7]
            active_days_set.add(day_str)
            daily_map[day_str][0 if plat == "feishu" else 1] += 1
            monthly_map[ym][plat] += 1
            try:
                dt_obj = datetime.strptime(created_at[:19], "%Y-%m-%d %H:%M:%S")
                wd = dt_obj.weekday()  # Mon=0 .. Sun=6
                hr = dt_obj.hour
                matrix[wd][hr] += 1
                hour_totals[hr] += 1
                day_hours[day_str].append(hr)
                timed_count += 1
                if hr >= 20 or hr < 7:
                    evening_count += 1
                if wd >= 5:
                    weekend_count += 1
            except ValueError:
                pass

            if prev_conv == (plat, cid) and 0 <= cts - prev_ts <= 120:
                cur_burst += 1
            else:
                if cur_burst > 0:
                    bursts.append(cur_burst)
                cur_burst = 1
            prev_conv = (plat, cid)
            prev_ts = cts

        if mtype in ("text", "post") and not _is_placeholder_content(content, int(row["deleted"] or 0)):
            stripped = content.strip()
            text_msg_count += 1
            text_lengths.append(len(stripped))
            if "?" in stripped or "？" in stripped or stripped.endswith(("吗", "呢")):
                question_count += 1
            toks = _extract_tokens(stripped, collect_neighbors=ta_neighbors)
            if toks:
                ta_token_docs += 1
                ta_doc_freq.update(toks)
            if (
                1 <= len(stripped) <= 8
                and not _URL_RE.search(stripped)
                and not _DIGIT_RE.search(stripped)
                and not _BRACKET_RE.fullmatch(stripped)
            ):
                catch_counter[stripped] += 1

    if cur_burst > 0:
        bursts.append(cur_burst)

    # Monthly series (last 24 months in map, or all in range)
    sorted_months = sorted(monthly_map.keys())
    if len(sorted_months) > 24:
        sorted_months = sorted_months[-24:]
    monthly = [
        {
            "month": ym,
            "feishu": monthly_map[ym]["feishu"],
            "dingtalk": monthly_map[ym]["dingtalk"],
            "total": monthly_map[ym]["feishu"] + monthly_map[ym]["dingtalk"],
        }
        for ym in sorted_months
    ]

    # Rhythm summary
    top3_hours = [h for h, c in sorted(enumerate(hour_totals), key=lambda x: (-x[1], x[0]))[:3] if c > 0]
    first_hours = [min(hrs) for hrs in day_hours.values() if hrs]
    last_hours = [max(hrs) for hrs in day_hours.values() if hrs]
    rhythm = {
        "matrix": matrix,
        "top3_hours": top3_hours,
        "evening_ratio": round(evening_count / timed_count, 3) if timed_count else 0.0,
        "weekend_ratio": round(weekend_count / timed_count, 3) if timed_count else 0.0,
        "typical_first_hour": int(round(statistics.median(first_hours))) if first_hours else None,
        "typical_last_hour": int(round(statistics.median(last_hours))) if last_hours else None,
    }

    # Shared conversations (top 10 by TA count across range)
    top_convs_keys = [k for k, _ in all_conv_counts.most_common(10)]
    shared_conversations: list[dict[str, Any]] = []
    if top_convs_keys:
        conv_meta: dict[tuple[str, str], dict[str, Any]] = {}
        for plat, cid in top_convs_keys:
            r = db.conn.execute(
                "SELECT name, chat_type, app_link FROM conversations WHERE platform=? AND conversation_id=?",
                (plat, cid),
            ).fetchone()
            conv_meta[(plat, cid)] = dict(r) if r else {"name": cid, "chat_type": "unknown", "app_link": ""}

        for plat, cid in top_convs_keys:
            plat_owners = [sid for p, sid in owners if p == plat]
            my_count = 0
            if plat_owners:
                ph = ",".join("?" for _ in plat_owners)
                q_params: list[Any] = [plat, cid, *plat_owners]
                r_sql = ""
                if since_ts > 0:
                    r_sql = " AND created_ts >= ?"
                    q_params.append(since_ts)
                my_count = int(
                    db.conn.execute(
                        f"SELECT COUNT(*) FROM messages WHERE platform=? AND conversation_id=? AND sender_id IN ({ph}){r_sql}",
                        q_params,
                    ).fetchone()[0]
                )
            meta = conv_meta[(plat, cid)]
            shared_conversations.append({
                "platform": plat,
                "conversation_id": cid,
                "name": meta["name"] or cid,
                "chat_type": meta["chat_type"] or "unknown",
                "app_link": meta["app_link"] or "",
                "ta_messages": all_conv_counts[(plat, cid)],
                "my_messages": my_count,
                "last_at": all_conv_last_at.get((plat, cid), ""),
            })

    # Responsiveness & initiation (p2p conversations + explicit replies)
    ta_id_set = set(idents)
    ta_to_me: list[int] = []  # me -> TA (TA replies to me)
    me_to_ta: list[int] = []  # TA -> me (I reply to TA)
    ta_started = 0
    me_started = 0

    if all_conv_counts:
        p2p_convs = [k for k in all_conv_counts if conv_types_map.get(k) == "p2p"]

        for plat, cid in p2p_convs:
            q_params = [plat, cid]
            r_sql = ""
            if since_ts > 0:
                r_sql = " AND created_ts >= ?"
                q_params.append(since_ts)
            stream = db.conn.execute(
                f"""
                SELECT sender_id, created_ts
                FROM messages
                WHERE platform=? AND conversation_id=? AND created_ts > 0 AND msg_type <> 'system'{r_sql}
                ORDER BY created_ts ASC, id ASC
                """,
                q_params,
            ).fetchall()

            last_role: str | None = None
            last_ts_in_run = 0
            last_any_ts = 0
            for sid_raw, ts_raw in stream:
                sid = str(sid_raw or "")
                ts = int(ts_raw or 0)
                if (plat, sid) in ta_id_set:
                    role = "ta"
                elif (plat, sid) in owners:
                    role = "me"
                else:
                    role = "other"

                if role in ("ta", "me"):
                    if last_any_ts == 0 or (ts - last_any_ts) >= 4 * 3600:
                        if role == "ta":
                            ta_started += 1
                        else:
                            me_started += 1
                    if last_role and last_role != role:
                        delta = ts - last_ts_in_run
                        if 0 <= delta <= 12 * 3600:
                            if last_role == "me" and role == "ta":
                                ta_to_me.append(delta)
                            elif last_role == "ta" and role == "me":
                                me_to_ta.append(delta)
                    last_role = role
                    last_ts_in_run = ts
                last_any_ts = ts

    # Add explicit reply_to_id pairs
    if owners:
        owner_clause = "(" + " OR ".join("(p.platform=? AND p.sender_id=?)" for _ in owners) + ")"
        owner_params: list[Any] = []
        for p, sid in owners:
            owner_params.extend([p, sid])

        # TA replying to me
        r_params = [*ta_params, *owner_params]
        if since_ts > 0:
            r_params.append(since_ts)
        for (delta,) in db.conn.execute(
            f"""
            SELECT m.created_ts - p.created_ts
            FROM messages m
            JOIN messages p ON p.platform = m.platform AND p.message_id = m.reply_to_id
            WHERE m.reply_to_id <> ''
              AND {ta_clause}
              AND {owner_clause}
              AND m.created_ts > 0 AND p.created_ts > 0{range_sql}
            """,
            r_params,
        ).fetchall():
            if 0 <= int(delta) <= 12 * 3600:
                ta_to_me.append(int(delta))

        # Me replying to TA
        m_owner_clause = "(" + " OR ".join("(m.platform=? AND m.sender_id=?)" for _ in owners) + ")"
        p_ta_clause = "(" + " OR ".join("(p.platform=? AND p.sender_id=?)" for _ in idents) + ")"
        r_params2 = [*owner_params, *ta_params]
        if since_ts > 0:
            r_params2.append(since_ts)
        for (delta,) in db.conn.execute(
            f"""
            SELECT m.created_ts - p.created_ts
            FROM messages m
            JOIN messages p ON p.platform = m.platform AND p.message_id = m.reply_to_id
            WHERE m.reply_to_id <> ''
              AND {m_owner_clause}
              AND {p_ta_clause}
              AND m.created_ts > 0 AND p.created_ts > 0{range_sql}
            """,
            r_params2,
        ).fetchall():
            if 0 <= int(delta) <= 12 * 3600:
                me_to_ta.append(int(delta))

    responsiveness = {
        "ta_replies_me": _summarize_deltas(ta_to_me),
        "me_replies_ta": _summarize_deltas(me_to_ta),
        "initiation": {"ta_started": ta_started, "me_started": me_started},
    }

    # Media mix (attachments joined with scoped TA messages)
    att_counts: Counter[str] = Counter()
    if scoped_msg_keys:
        for plat, mid, kind in db.conn.execute(
            f"""
            SELECT a.platform, a.message_id, a.kind
            FROM attachments a
            JOIN messages m ON m.platform = a.platform AND m.message_id = a.message_id
            WHERE {ta_clause}{range_sql}
            """,
            base_params,
        ).fetchall():
            if (str(plat), str(mid)) in scoped_msg_keys:
                att_counts[str(kind)] += 1

    style = {
        "avg_chars": round(sum(text_lengths) / len(text_lengths), 1) if text_lengths else 0.0,
        "median_chars": round(float(statistics.median(text_lengths)), 1) if text_lengths else 0.0,
        "avg_burst": round(sum(bursts) / len(bursts), 2) if bursts else 0.0,
        "burst3_ratio": round(sum(1 for b in bursts if b >= 3) / len(bursts), 3) if bursts else 0.0,
        "question_ratio": round(question_count / text_msg_count, 3) if text_msg_count else 0.0,
        "media_mix": {
            "text": text_msg_count,
            "image": att_counts["image"],
            "file": att_counts["file"],
            "audio": att_counts["audio"],
            "video": att_counts["video"],
        },
    }

    # Keywords via multi-gram TF-IDF + boundary lock + longest-phrase subsumption
    keywords: list[dict[str, Any]] = []
    if ta_token_docs > 0:
        n_bg, df_bg = _background_df(db)
        keywords = _pick_keywords(ta_doc_freq, ta_token_docs, df_bg, n_bg, top_k=24, neighbors=ta_neighbors)

    catchphrases = [
        {"text": txt, "count": cnt}
        for txt, cnt in catch_counter.most_common(6)
        if cnt >= 3
    ]

    note = get_note(db, canonical)
    display_name = note["display_name"] or identities_out[0]["name"]

    return {
        "key": canonical,
        "name": display_name,
        "range": range_key,
        "scope": scope,
        "scope_counts": scope_counts,
        "avatar_path": _find_avatar(cfg, identities_out),
        "identities": identities_out,
        "note": note,
        "overview": {
            "messages": len(scoped_msgs),
            "feishu": plat_counts["feishu"],
            "dingtalk": plat_counts["dingtalk"],
            "first_at": _ts_to_str(all_first_ts),
            "last_at": _ts_to_str(all_last_ts),
            "active_days": len(active_days_set),
            "conversations": len(scoped_conv_counts),
            "tenure_days": tenure_days,
        },
        "monthly": monthly,
        "daily_counts": dict(daily_map),
        "rhythm": rhythm,
        "shared_conversations": shared_conversations,
        "responsiveness": responsiveness,
        "style": style,
        "keywords": keywords,
        "catchphrases": catchphrases,
    }
