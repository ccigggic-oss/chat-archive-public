"""Unit tests for contact profiling, suggestions, merge/unmerge, and notes."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from chat_archive import contacts
from chat_archive.config import load_config
from chat_archive.db import ArchiveDB


class TestContacts(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.db_path = root / "test.db"
        self.db = ArchiveDB(self.db_path)
        self.cfg = load_config(root / "config.json")
        self.cfg.db_path = self.db_path
        self.cfg.media_dir = root / "media"
        self.cfg.export_dir = root / "exports"
        self.cfg.owner_sender_ids = {
            "feishu": ["ou_me"],
            "dingtalk": ["dt_me"],
        }
        # Seed conversations
        self.db.upsert_conversation({
            "platform": "feishu",
            "conversation_id": "oc_p2p_1",
            "name": "测试联系人甲(Demo)",
            "chat_type": "p2p",
        })
        self.db.upsert_conversation({
            "platform": "dingtalk",
            "conversation_id": "cid_grp_1",
            "name": "项目群",
            "chat_type": "group",
        })

        msgs = [
            # Owner messages (excluded from list)
            {"platform": "feishu", "conversation_id": "oc_p2p_1", "message_id": "m_me1",
             "sender_id": "ou_me", "sender_name": "测试用户", "content": "发票金额确认下", "created_at": "2026-10-01 10:00:00"},
            {"platform": "feishu", "conversation_id": "oc_p2p_1", "message_id": "m_ta1",
             "sender_id": "ou_test_contact", "sender_name": "测试联系人甲(Demo)", "content": "好的发票已核对", "created_at": "2026-10-01 10:03:00"},
            # Next session (gap >= 4h -> TA initiates, me replies in 10 min)
            {"platform": "feishu", "conversation_id": "oc_p2p_1", "message_id": "m_ta2",
             "sender_id": "ou_test_contact", "sender_name": "测试联系人甲(Demo)", "content": "合同审批单号发我下？", "created_at": "2026-10-01 15:00:00"},
            {"platform": "feishu", "conversation_id": "oc_p2p_1", "message_id": "m_me2",
             "sender_id": "ou_me", "sender_name": "测试用户", "content": "CON-2026-001", "created_at": "2026-10-01 15:10:00"},
            # Extra messages for the test contact on Feishu (>=5 for suggestion)
            {"platform": "feishu", "conversation_id": "oc_p2p_1", "message_id": "m_ta3",
             "sender_id": "ou_test_contact", "sender_name": "测试联系人甲(Demo)", "content": "收到", "created_at": "2026-10-01 15:11:00"},
            {"platform": "feishu", "conversation_id": "oc_p2p_1", "message_id": "m_ta4",
             "sender_id": "ou_test_contact", "sender_name": "测试联系人甲(Demo)", "content": "收到", "created_at": "2026-10-02 09:00:00"},
            {"platform": "feishu", "conversation_id": "oc_p2p_1", "message_id": "m_ta5",
             "sender_id": "ou_test_contact", "sender_name": "测试联系人甲(Demo)", "content": "收到", "created_at": "2026-10-02 09:01:00"},
            # the test contact on DingTalk (>=5 for cross-platform suggestion)
            *[
                {"platform": "dingtalk", "conversation_id": "cid_grp_1", "message_id": f"dt_b_{i}",
                 "sender_id": "dt_test_contact", "sender_name": "测试联系人甲", "content": f"钉钉确认结算单 {i}",
                 "created_at": f"2026-10-03 11:0{i}:00"}
                for i in range(5)
            ],
            # Bot with cli_ sender_id (excluded)
            *[
                {"platform": "feishu", "conversation_id": "oc_p2p_1", "message_id": f"bot_cli_{i}",
                 "sender_id": "cli_bot123", "sender_name": "审批助手", "content": "通知",
                 "created_at": f"2026-10-04 10:0{i}:00"}
                for i in range(4)
            ],
            # Bot with 机器人 in name (excluded)
            *[
                {"platform": "dingtalk", "conversation_id": "cid_grp_1", "message_id": f"bot_nm_{i}",
                 "sender_id": "dt_bot_name", "sender_name": "工单机器人", "content": "告警",
                 "created_at": f"2026-10-04 11:0{i}:00"}
                for i in range(4)
            ],
            # Low-count sender (<3 msgs, excluded)
            {"platform": "dingtalk", "conversation_id": "cid_grp_1", "message_id": "low_1",
             "sender_id": "dt_low", "sender_name": "路人甲", "content": "你好", "created_at": "2026-10-04 12:00:00"},
            {"platform": "dingtalk", "conversation_id": "cid_grp_1", "message_id": "low_2",
             "sender_id": "dt_low", "sender_name": "路人甲", "content": "再见", "created_at": "2026-10-04 12:05:00"},
        ]
        self.db.upsert_messages(msgs)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_list_excludes_owner_bots_and_low_count(self) -> None:
        res_all = contacts.list_contacts(self.db, self.cfg, scope="all")
        items = res_all["items"]
        keys = {i["key"] for i in items}
        self.assertEqual(keys, {"feishu:ou_test_contact", "dingtalk:dt_test_contact"})
        feishu_item = next(i for i in items if i["key"] == "feishu:ou_test_contact")
        self.assertTrue(feishu_item["has_p2p"])
        # Default scope="direct" only includes contacts with direct interaction
        res_direct = contacts.list_contacts(self.db, self.cfg)
        self.assertEqual({i["key"] for i in res_direct["items"]}, {"feishu:ou_test_contact"})

    def test_p2p_response_median_and_initiation(self) -> None:
        prof = contacts.profile(self.db, self.cfg, "feishu:ou_test_contact", range_key="all")
        resp = prof["responsiveness"]
        # me 10:00 -> TA 10:03 = 3.0 min; me 15:10 -> TA 15:11 = 1.0 min => median 2.0 min
        self.assertEqual(resp["ta_replies_me"]["samples"], 2)
        self.assertEqual(resp["ta_replies_me"]["median_min"], 2.0)
        # TA 15:00 -> me 15:10 = 10.0 min
        self.assertEqual(resp["me_replies_ta"]["samples"], 1)
        self.assertEqual(resp["me_replies_ta"]["median_min"], 10.0)
        # Initiation: 10:00 me starts (1), 15:00 TA starts (1), next day 09:00 TA starts (1)
        self.assertEqual(resp["initiation"]["me_started"], 1)
        self.assertEqual(resp["initiation"]["ta_started"], 2)

    def test_suggestions_merge_unmerge_and_notes(self) -> None:
        sugs = contacts.merge_suggestions(self.db, self.cfg)
        self.assertEqual(len(sugs), 1)
        self.assertEqual(sugs[0]["name"], "测试联系人甲")
        self.assertEqual({i["platform"] for i in sugs[0]["identities"]}, {"feishu", "dingtalk"})

        # Merge dingtalk into feishu
        contacts.merge(self.db, "feishu:ou_test_contact", "dingtalk:dt_test_contact")
        items = contacts.list_contacts(self.db, self.cfg, scope="all")["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["messages"], 10)
        self.assertEqual(set(items[0]["platforms"]), {"feishu", "dingtalk"})
        # Suggestions should now be empty
        self.assertEqual(contacts.merge_suggestions(self.db, self.cfg), [])

        # Profile aggregates both platforms
        prof = contacts.profile(self.db, self.cfg, "dingtalk:dt_test_contact")
        self.assertEqual(prof["key"], "feishu:ou_test_contact")
        self.assertEqual(prof["overview"]["messages"], 10)
        self.assertEqual(prof["overview"]["feishu"], 5)
        self.assertEqual(prof["overview"]["dingtalk"], 5)

        # Save & load note
        saved = contacts.save_note(self.db, "feishu:ou_test_contact", {
            "display_name": "测试昵称",
            "role": "采购PM",
            "org": "示例公司",
            "tags": "核心接口人, 财务",
            "note": "上午回复快",
        })
        self.assertEqual(saved["display_name"], "测试昵称")
        self.assertEqual(saved["tags_list"], ["核心接口人", "财务"])
        loaded = contacts.get_note(self.db, "feishu:ou_test_contact")
        self.assertEqual(loaded["note"], "上午回复快")

        # Unmerge restores separate contacts
        contacts.unmerge(self.db, "dingtalk", "dt_test_contact")
        items_after = contacts.list_contacts(self.db, self.cfg, scope="all")["items"]
        self.assertEqual(len(items_after), 2)

    def test_multigram_keywords_preserve_3char_terms(self) -> None:
        from collections import Counter
        ta_df: Counter[str] = Counter()
        neighbors: dict[str, tuple[Counter[str], Counter[str]]] = {}
        samples = [
            "供应商的样例库结算单审批状态帮我看下，数字化采购方案发我",
            "这个供应商在样例库里的结算单报错了，今晚周会不开了",
            "请确认供应商开票和样例库推送，数字化采购材料准备下",
            "样例库同步供应商信息失败，数字化采购项目今晚周会正常开",
            "[文件] demo.pptx fileId: abc123456789",
        ]
        for s in samples:
            ta_df.update(contacts._extract_tokens(s, collect_neighbors=neighbors))
        kws = [k["term"] for k in contacts._pick_keywords(ta_df, len(samples), Counter(), 100, neighbors=neighbors)]
        self.assertIn("供应商", kws)
        self.assertIn("样例库", kws)
        self.assertIn("数字化采购", kws)
        self.assertNotIn("数字化采", kws)
        self.assertNotIn("字化采购", kws)
        self.assertNotIn("今晚周", kws)
        self.assertNotIn("fileid", kws)
        self.assertNotIn("应商", kws)
        self.assertNotIn("供应", kws)
        self.assertNotIn("例库", kws)
        self.assertNotIn("样例", kws)
        self.assertNotIn("的样", kws)
        self.assertEqual(
            contacts._extract_tokens("The message has exceeded the retention period and has been deleted."),
            set(),
        )

    def test_profile_scope_direct_vs_group_other(self) -> None:
        # In cid_grp_1 (group), owner speaks at 11:00:30 -> dt_b_0..4 (11:00..11:04) are within 5 min (direct)
        # Add another group message far away in time (18:00:00) -> group_other
        self.db.upsert_messages([
            {"platform": "dingtalk", "conversation_id": "cid_grp_1", "message_id": "dt_me_grp",
             "sender_id": "dt_me", "sender_name": "测试用户", "content": "看下结算单", "created_at": "2026-10-03 11:00:30"},
            {"platform": "dingtalk", "conversation_id": "cid_grp_1", "message_id": "dt_b_other",
             "sender_id": "dt_test_contact", "sender_name": "测试联系人甲", "content": "和别人聊报销流程", "created_at": "2026-10-03 18:00:00"},
        ])
        p_direct = contacts.profile(self.db, self.cfg, "dingtalk:dt_test_contact", scope="direct")
        p_other = contacts.profile(self.db, self.cfg, "dingtalk:dt_test_contact", scope="group_other")
        self.assertEqual(p_direct["scope_counts"]["direct_group"], 5)
        self.assertEqual(p_direct["scope_counts"]["group_other"], 1)
        self.assertEqual(p_direct["overview"]["messages"], 5)
        self.assertEqual(p_other["overview"]["messages"], 1)


if __name__ == "__main__":
    unittest.main()
