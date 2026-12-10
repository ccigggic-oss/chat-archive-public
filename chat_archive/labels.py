"""Read the caller's personal feed labels and publish each platform snapshot atomically."""
from . import sync_dingtalk as ding, sync_feishu as lark


def _feed_list(command, key, *extra):
    data = lark._run_lark(["im", command, "--as", "user", *extra, "--page-all",
                           "--page-limit", "1000"], timeout=240)["data"]
    if data.get("has_more") is not False:
        raise ValueError("Incomplete feed group listing")
    return data[key]


def sync_labels(db, platform):
    labels, members, discovered = [], [], []
    if platform == "feishu":
        for group in _feed_list("+feed-group-list", "groups"):
            lid = group["group_id"]
            labels.append((platform, lid, group["name"]))
            for item in _feed_list("+feed-group-list-item", "items", "--feed-group-id", lid):
                if item.get("feed_type") == "chat":
                    cid = item["feed_id"]
                    members.append((platform, lid, cid))
                    discovered.append(dict(platform=platform, conversation_id=cid,
                                           name=item.get("chat_name") or cid))
    else:
        for group in ding._run_dws(["chat", "category", "list"])["result"]["categories"]:
            lid = str(group["categoryId"])
            labels.append((platform, lid, group["title"]))
            result = ding._run_dws(["chat", "category", "list-conversations",
                                    "--category-id", lid])["result"]
            if result.get("retryable") or result.get("hasMore"):
                raise ValueError("Incomplete DingTalk category membership")
            for item in result["conversations"]:
                cid = item["openConversationId"]
                members.append((platform, lid, cid))
                discovered.append(ding.normalize_conversation(item))
    for conv in discovered:
        existing = db.get_conversation(platform, conv["conversation_id"])
        if not existing or (existing["chat_type"] == "unknown" and conv.get("chat_type") in ("group", "p2p")):
            db.upsert_conversation(conv)
    with db.conn:
        db.conn.execute("DELETE FROM chat_label_members WHERE platform=?", (platform,))
        db.conn.execute("DELETE FROM chat_labels WHERE platform=?", (platform,))
        db.conn.executemany("INSERT INTO chat_labels VALUES (?,?,?)", labels)
        db.conn.executemany("INSERT OR IGNORE INTO chat_label_members VALUES (?,?,?)", members)
    return len(labels), len(set(members))
