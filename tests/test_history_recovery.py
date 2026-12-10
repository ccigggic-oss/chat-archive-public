import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from chat_archive.db import ArchiveDB
from chat_archive.history import backfill
from chat_archive.labels import sync_labels


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.db = ArchiveDB(Path(folder.name) / "archive.db")
        self.addCleanup(self.db.close)

    def test_resume_and_confirm_source_end(self):
        msg = dict(platform="dingtalk", conversation_id="cid", message_id="one")
        def run():
            backfill(self.db, "dingtalk", "cid", None, None, 10, 0, self.db.upsert_messages)
        with patch("chat_archive.history.history_batch", side_effect=[
            ([msg], "p2", False), ValueError("provider failure")
        ]):
            with self.assertRaises(ValueError):
                run()
        row = self.db.conn.execute("SELECT status,cursor FROM history_coverage").fetchone()
        self.assertEqual(tuple(row), ("incomplete", "p2"))
        self.assertEqual(self.db.get_conversation("dingtalk","cid")["message_count"], 1)
        with patch("chat_archive.history.history_batch", return_value=([msg], "", True)) as fetch:
            run()
        self.assertEqual(fetch.call_args.args[4], "p2")
        self.assertEqual(self.db.get_conversation("dingtalk","cid")["message_count"], 1)
        self.assertEqual(self.db.conn.execute("SELECT status FROM history_coverage").fetchone()[0], "complete")

    def test_empty_page_cannot_imply_complete(self):
        with patch("chat_archive.history.history_batch", side_effect=[
            ([], "p2", False), ([], "p2", False)
        ]), self.assertRaises(ValueError):
            backfill(self.db, "dingtalk", "cid", None, None, 2, 0, self.db.upsert_messages)
        self.assertEqual(self.db.conn.execute("SELECT status FROM history_coverage").fetchone()[0], "incomplete")

    def test_partial_rows_survive_missing_cursor(self):
        partial = {"messages": [{"messageId": "kept"}], "complete": False, "hasMore": True,
                   "failedCount": 1, "stopReason": "pagination_error"}
        with patch("chat_archive.history.ding._run_dws", return_value=partial):
            with self.assertRaisesRegex(ValueError, "cursor"):
                backfill(self.db, "dingtalk", "cid", None, None, 2, 0, self.db.upsert_messages)
        self.assertEqual(self.db.get_conversation("dingtalk", "cid")["message_count"], 1)

    def test_history_and_search_pages_keep_the_same_snapshot(self):
        def insert(mid, day):
            self.db.upsert_messages([dict(platform="dingtalk", conversation_id="c", message_id=mid,
                                          content="history", created_at=f"2025-01-{day} 12:00:00")])
        insert("older", "01")
        insert("latest", "03")
        snapshot = self.db.conn.execute("SELECT max(id) FROM messages").fetchone()[0]
        insert("late-import", "02")
        history = self.db.get_messages("dingtalk", "c", order="desc", limit=1, offset=1, snapshot_id=snapshot)
        search = self.db.search_messages("history", platform="dingtalk", limit=1, offset=1, snapshot_id=snapshot)
        for result in (history, search):
            self.assertEqual(result["total"], 2)
            self.assertEqual(result["items"][0]["message_id"], "older")

    def test_feishu_same_minute_uses_numeric_source_order_across_pages(self):
        def message(pos):
            return dict(platform="feishu", conversation_id="chat", message_id=f"m{pos}",
                        content=f"message {pos}", created_at="2026-11-30 18:53",
                        raw={"message_position": str(pos)})
        self.db.upsert_messages([message(pos) for pos in (11, 10, 9)])
        self.db.upsert_messages([dict(message(11), raw={})])
        read = self.db.get_messages
        self.assertEqual([m["message_id"] for m in read("feishu", "chat")["items"]], ["m9", "m10", "m11"])
        focused = read("feishu", "chat", order="desc", around="m9", limit=2)
        self.assertEqual((focused["offset"], focused["items"][0]["message_id"]), (2, "m9"))
        self.assertEqual(self.db.search_messages("message")["items"][0]["message_id"], "m11")
        self.assertIn("message 11", self.db.get_conversation("feishu", "chat")["last_message_preview"])

    def test_verified_order_survives_import_from_less_precise_sources(self):
        def message(platform, mid, raw):
            return dict(platform=platform, conversation_id="chat", message_id=mid,
                        content="message", created_at="2026-11-30 18:53:00", raw=raw)

        feishu = [
            message("feishu", "feishu-root", {"message_position": "11", "create_time_ms": "1796035980010"}),
            message("feishu", "feishu-reply", {"message_position": "-3", "thread_message_position": "1",
                                             "create_time_ms": "1796035980001"}),
        ]
        dingtalk = [
            message("dingtalk", "ding-later", {"archive_same_second_order": 2}),
            message("dingtalk", "ding-earlier", {"archive_same_second_order": 1}),
        ]
        self.db.upsert_messages(feishu + dingtalk)
        self.db.upsert_messages([dict(row, raw={}) for row in feishu + dingtalk])
        for platform, expected in (("feishu", ["feishu-reply", "feishu-root"]),
                                   ("dingtalk", ["ding-earlier", "ding-later"])):
            result = self.db.get_messages(platform, "chat")
            self.assertEqual([row["message_id"] for row in result["items"]], expected)

    def test_failed_label_refresh_preserves_prior_memberships(self):
        groups = [{"group_id":"a", "name":"One"}]
        cards = [{"feed_type":"chat", "feed_id":"chat", "chat_name":"Chat"}]
        with patch("chat_archive.labels._feed_list", side_effect=[groups, cards]):
            self.assertEqual(sync_labels(self.db, "feishu"), (1, 1))
        with patch("chat_archive.labels._feed_list", side_effect=[groups, ValueError()]):
            with self.assertRaises(ValueError):
                sync_labels(self.db, "feishu")
        self.assertEqual(self.db.list_conversations(label="feishu/a")[0]["labels"], ["One"])
        self.assertEqual([c["name"] for c in self.db.list_conversations(query="One")], ["Chat"])
        with patch("chat_archive.labels._feed_list", return_value=[]):
            sync_labels(self.db, "feishu")
        self.assertEqual(self.db.list_conversations(label="feishu/a"), [])
