"""Unit and integration tests for chat_archive."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import date
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from chat_archive.config import load_config, write_default_config
from chat_archive.db import ArchiveDB, build_fts_query, parse_timestamp, tokenize_cjk
from chat_archive.exporter import export_markdown
from chat_archive.media import (
    _archived_resource,
    _forward_media_source,
    extract_dingtalk_attachments,
    extract_feishu_attachments,
    scan_and_register_attachments,
)
from chat_archive import sync_dingtalk, sync_feishu
from chat_archive.web.server import create_server


class TestDBAndSearch(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "test.db"
        self.db = ArchiveDB(self.db_path)

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_cjk_tokenization_and_fts_query(self) -> None:
        self.assertEqual(tokenize_cjk("采购订单PO123"), "采 购 订 单 PO123")
        self.assertEqual(build_fts_query("采购 PO123"), '"采 购" AND "PO123"*')

    def test_reply_and_forward_survive_sparse_sync_and_page_boundary(self) -> None:
        parent = {"platform": "dingtalk", "conversation_id": "chat", "message_id": "original",
                  "sender_name": "甲", "content": "原话", "created_at": "2026-01-01 12:00:00"}
        reply = dict(parent, message_id="reply", sender_name="乙", content="收到")
        detail = {"quotedMessage": {"openMessageId": "original", "openConversationId": "chat"},
                  "forwarded": [{"sender": "丙", "text": "[文件]", "resourceRefs": [{"resourceId": "file-1"}]}]}
        self.db.upsert_messages([parent, dict(reply, raw=detail)])
        self.db.upsert_messages([reply])
        latest = self.db.get_messages("dingtalk", "chat", limit=1, order="desc")["items"][0]
        self.assertEqual((latest["quote"]["sender"], latest["quote"]["text"]), ("甲", "原话"))
        self.assertTrue(latest["quote"]["available"])
        self.assertEqual(latest["forward_items"][0]["keys"], ["file-1"])
        original = self.db.get_messages("dingtalk", "chat", around="original", limit=1, order="desc")
        self.assertEqual((original["offset"], original["items"][0]["message_id"]), (1, "original"))

    def test_missing_original_keeps_snapshot_and_feishu_post_keeps_authors(self) -> None:
        missing = sync_dingtalk.normalize_message({"messageId": "r", "conversationId": "a",
            "quotedMessage": {"messageId": "absent", "sender": "甲", "text": "引用快照"}})
        self.db.upsert_messages([missing])
        quote = self.db.get_messages("dingtalk", "a")["items"][0]["quote"]
        self.assertEqual(quote["text"], "引用快照")
        self.assertFalse(quote["available"])
        merged = sync_feishu.normalize_message({"message_id": "f", "chat_id": "a", "msg_type": "merge_forward",
            "reply_to": "absent", "content": "<forwarded_messages>\n[2026-01-01T12:00:00+08:00] 甲:\n    第一行\n    第二行\n</forwarded_messages>"})
        self.db.upsert_messages([merged])
        item = self.db.get_messages("feishu", "a")["items"][0]
        self.assertEqual(item["quote"]["message_id"], "absent")
        self.assertEqual(item["forward_items"][0]["text"], "第一行\n第二行")

    def test_feishu_reactions_refresh_and_withdrawal(self) -> None:
        base = {"chat_id": "chat", "message_id": "original", "content": "消息",
                "sender": {"id": "self", "name": "甲"}}
        snapshot = {"counts": [{"reaction_type": "OK", "count": "2"}],
                    "details": [{"emoji_type": "OK", "operator": {"operator_id": "self"}}]}
        def refresh(extra, stderr=""):
            stdout = json.dumps({"data": {"messages": [{**base, **extra}]}})
            process = SimpleNamespace(returncode=0, stdout=stdout, stderr=stderr)
            with patch.object(sync_feishu.subprocess, "run", return_value=process):
                page = sync_feishu._run_lark(["im", "+chat-messages-list"])
            self.db.upsert_messages([sync_feishu.normalize_message(page["data"]["messages"][0])])
            return self.db.get_messages("feishu", "chat")["items"][0].get("reactions", [])

        expected = [{"emoji": "OK", "count": 2, "names": ["甲"]}]
        self.assertEqual(refresh({"reactions": snapshot}), expected)
        self.assertEqual(refresh({}, "warning: reactions_partial_failed: 1 message"), expected)
        self.assertEqual(refresh({}), [])

    def test_upsert_dedup_and_search(self) -> None:
        self.db.upsert_conversation(
            {
                "platform": "feishu",
                "conversation_id": "oc_1",
                "name": "示例项目群",
                "chat_type": "group",
            }
        )
        self.db.upsert_conversation(
            {
                "platform": "dingtalk",
                "conversation_id": "cid_1",
                "name": "测试用户乙",
                "chat_type": "p2p",
            }
        )

        msgs = [
            {
                "platform": "feishu",
                "conversation_id": "oc_1",
                "message_id": "om_1",
                "sender_id": "u1",
                "sender_name": "测试用户甲",
                "msg_type": "text",
                "content": "请帮忙核对采购订单 PO20261127 的审批流状态",
                "created_at": "2026-11-27 10:15:00",
            },
            {
                "platform": "dingtalk",
                "conversation_id": "cid_1",
                "message_id": "msg_1",
                "sender_id": "d1",
                "sender_name": "测试用户乙",
                "msg_type": "text",
                "content": "好的，下午三点开会同步需求",
                "created_at": "2026-11-27 14:20:00",
            },
        ]
        fetched, inserted = self.db.upsert_messages(msgs)
        self.assertEqual((fetched, inserted), (2, 2))

        # Re-upserting same message_id must update without duplicating
        fetched2, inserted2 = self.db.upsert_messages(msgs)
        self.assertEqual((fetched2, inserted2), (2, 0))

        # Chinese substring FTS search
        res = self.db.search_messages("采购订单")
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["message_id"], "om_1")

        # ASCII prefix FTS search
        res_po = self.db.search_messages("PO2026")
        self.assertEqual(res_po["total"], 1)

        # Platform filter
        res_dt = self.db.search_messages("开会", platform="dingtalk")
        self.assertEqual(res_dt["total"], 1)
        self.assertEqual(res_dt["items"][0]["conversation_name"], "测试用户乙")

    def test_get_dashboard_metrics_and_streaks(self) -> None:
        class Calendar(date):
            @classmethod
            def today(cls):
                return cls(2024, 3, 2)

        with patch("chat_archive.db.date", Calendar):
            empty = self.db.get_dashboard()
            self.assertTrue(all(v in (0, "") for v in empty["kpi"].values()))
            self.assertEqual(len(empty["activity"]["weekly"]), 53)
            self.assertEqual(empty["activity"]["thresholds"], [0] * 4)
            self.assertFalse(any(d["total"] for d in empty["activity"]["daily"]))
            self.assertEqual(self.db.get_dashboard(range_key="all")["kpi"]["total_messages"], 0)

            entries = [
                ("feishu", "room", "2023-12-31", "Ada", ""),
                ("feishu", "room", "2024-02-28", "Ada", ""),
                ("feishu", "room", "2024-02-29", "Ada", ""),
                ("dingtalk", "direct", "2024-02-29", "Ben", ""),
                ("dingtalk", "direct", "2024-03-01", "Ben", ""),
                ("feishu", "room", "2024-03-02", "Service", "app"),
                ("feishu", "room", "2024-03-02", "Ada", "robot"),
                ("feishu", "room", "2024-03-02", "Ada", "bot"),
                ("feishu", "robotroom", "2024-03-02", "Ada", ""),
                ("dingtalk", "notifyroom", "2024-03-02", "Ben", ""),
                ("dingtalk", "direct", "2024-03-02", "值班机器人", ""),
                ("dingtalk", "direct", "2024-03-02", "项目通知", ""),
                ("dingtalk", "direct", "2024-03-02", "HttpClient", ""),
                ("dingtalk", "direct", "2024-03-02", "Bot", ""),
            ]
            for plat, cid, name, kind, bot in [
                ("feishu", "room", "项目组", "group", False),
                ("dingtalk", "direct", "Ben", "p2p", False),
                ("feishu", "robotroom", "助手", "p2p", True),
                ("dingtalk", "notifyroom", "发布通知群", "group", False),
            ]:
                self.db.upsert_conversation(dict(platform=plat, conversation_id=cid, name=name,
                                                 chat_type=kind, is_bot_chat=bot))
            self.db.upsert_messages(dict(platform=p, conversation_id=c, message_id=str(i),
                                         created_at=day, sender_name=s, sender_type=t)
                                    for i, (p,c,day,s,t) in enumerate(entries))
            for mid, status in [("1","downloaded"), ("2","pending"), ("5","downloaded")]:
                self.db.conn.execute("""
                    INSERT INTO attachments(platform,conversation_id,message_id,resource_key,kind,status,size_bytes)
                    VALUES ('feishu','room',?,'a','image',?,123)
                """, (mid, status))
            self.db.conn.commit()

            full = self.db.get_dashboard(range_key="2024")
            self.assertEqual(full["available_years"], ["2024","2023"])
            self.assertEqual(len(full["activity"]["daily"]), 366)
            self.assertEqual(full["kpi"]["total_messages"], len(entries))
            self.assertEqual(full["kpi"]["current_streak_days"], 4)
            self.assertEqual(full["kpi"]["peak_day_date"], "2024-03-02")
            clean = self.db.get_dashboard(range_key="2024", exclude_bots=True)
            k = clean["kpi"]
            self.assertEqual([k[x] for x in ("total_messages","feishu_messages","dingtalk_messages")], [5,3,2])
            self.assertEqual([k[x] for x in ("peak_day_count","longest_streak_days","current_streak_days")], [2,3,3])
            self.assertEqual(k["peak_day_date"], "2024-02-29")
            self.assertEqual((k["media_total"], k["media_downloaded"], k["media_bytes"]), (2,1,123))
            self.assertEqual(clean["attachments_by_kind"][0]["pending"], 1)
            self.assertEqual(clean["platform_breakdown"]["by_chat_type"], {"group":2,"p2p":2})
            self.assertEqual([r["count"] for r in clean["top_senders"]], [2,2])
            self.assertEqual({c["conversation_id"] for c in clean["top_conversations"]}, {"room","direct"})
            a = clean["activity"]
            self.assertEqual(sum(d["total"] for d in a["daily"]), 4)
            self.assertEqual(sum(w["total"] for w in a["weekly"]), 4)
            self.assertEqual(a["cumulative"][-1]["total"], 4)
            old = self.db.get_dashboard("feishu", "2023", True)
            self.assertEqual(old["kpi"]["total_messages"], 3)
            self.assertEqual(old["kpi"]["current_streak_days"], 0)
            self.assertEqual(old["activity"]["cumulative"][-1]["total"], 1)
            self.assertEqual(old["top_senders"], [{"sender_name":"Ada","count":1}])
            entire = self.db.get_dashboard("feishu", "all", True)
            self.assertEqual(entire["platform_breakdown"]["by_chat_type"], {"group":3,"p2p":0})
            self.assertEqual(entire["activity"]["cumulative"][-1]["total"], 3)

            # Direct changes from another importer invalidate both the old and new days.
            with ArchiveDB(self.db_path) as writer:
                iso, ts = parse_timestamp("2024-03-02")
                writer.conn.execute("UPDATE messages SET created_at=?,created_ts=? WHERE message_id='3'", (iso, ts))
                writer.conn.execute("DELETE FROM messages WHERE message_id='0'")
                writer.conn.commit()
            revised = self.db.get_dashboard("all", "2024", True)
            self.assertEqual(revised["kpi"]["total_messages"], 4)
            self.assertEqual(revised["kpi"]["current_streak_days"], 4)
            self.assertEqual(revised["kpi"]["peak_day_count"], 1)
            self.assertEqual(revised["available_years"], ["2024"])

    def test_filtered_media_tracks_external_edits(self) -> None:
        def counts():
            kpi = self.db.get_dashboard(exclude_bots=True, include_hours=False)["kpi"]
            return kpi["media_total"], kpi["media_downloaded"], kpi["media_bytes"]

        with sqlite3.connect(self.db_path) as writer:
            def edit(sql):
                writer.execute(sql)
                writer.commit()

            edit("""INSERT INTO attachments(platform,conversation_id,message_id,resource_key)
                    VALUES('feishu','room','one','file1')""")
            self.assertEqual(counts(), (0, 0, 0))
            self.db.upsert_messages([dict(platform="feishu", conversation_id="room", message_id="one",
                                          sender_name="Ada", created_at="2024-06-21")])
            self.assertEqual(counts(), (1, 0, 0))
            edit("UPDATE attachments SET status='downloaded',size_bytes=125")
            self.assertEqual(counts(), (1, 1, 125))
            edit("UPDATE conversations SET is_bot_chat=1")
            self.assertEqual(counts(), (0, 0, 0))
            edit("UPDATE conversations SET is_bot_chat=0")
            edit("UPDATE messages SET sender_type='robot'")
            self.assertEqual(counts(), (0, 0, 0))
            edit("UPDATE messages SET sender_type='user'")
            self.assertEqual(counts(), (1, 1, 125))
            edit("DELETE FROM attachments")
            self.assertEqual(counts(), (0, 0, 0))

    def test_dashboard_existing_archive_migration(self) -> None:
        # The legacy message schema can predate both the dashboard and conversation metadata.
        self.db.upsert_messages([dict(platform="dingtalk", conversation_id="old",
            message_id="legacy", sender_name="人", created_at="2012-12-31")])
        with sqlite3.connect(self.db_path) as old:
            for trigger in ("dashboard_insert", "dashboard_update", "dashboard_delete"):
                old.execute(f"DROP TRIGGER {trigger}")
            old.execute("DROP TABLE dashboard_message_groups")
            old.execute("DROP TABLE dashboard_dirty_days")
        with ArchiveDB(self.db_path) as migrated:
            result = migrated.get_dashboard(range_key="2012")
            activity = result["activity"]
            self.assertEqual(len(activity["daily"]), 366)
            # A leap year starting on Sunday touches 54 ISO calendar weeks.
            self.assertEqual(len(activity["weekly"]), 54)
            self.assertEqual(activity["daily"][-1]["total"], 1)
            self.assertEqual(activity["weekly"][-1]["total"], 1)
            self.assertEqual(result["kpi"]["total_messages"], 1)

    def test_markdown_export(self) -> None:
        self.db.upsert_conversation(
            {
                "platform": "dingtalk",
                "conversation_id": "cid_abc123456789",
                "name": "研发/测试:群",
                "chat_type": "group",
            }
        )
        self.db.upsert_messages(
            [
                {
                    "platform": "dingtalk",
                    "conversation_id": "cid_abc123456789",
                    "message_id": "m1",
                    "sender_name": "测试用户丙",
                    "content": "第一条消息",
                    "created_at": "2026-10-31 23:50:00",
                },
                {
                    "platform": "dingtalk",
                    "conversation_id": "cid_abc123456789",
                    "message_id": "m2",
                    "sender_name": "测试用户丁",
                    "content": "第二条消息",
                    "created_at": "2026-11-01 09:00:00",
                },
            ]
        )
        out_dir = Path(self.tmp.name) / "md_out"
        result = export_markdown(self.db, out_dir, by_month=True)
        self.assertEqual(result["messages_exported"], 2)
        self.assertEqual(len(result["files_written"]), 2)
        content = Path(result["files_written"][0]).read_text(encoding="utf-8")
        self.assertIn("第一条消息", content)

    def test_dashboard_monthly_and_yearly_comparisons(self) -> None:
        from chat_archive.db import _dashboard_comparisons

        days = {
            "2025-11-05": {"feishu": 10, "dingtalk": 0},
            "2025-12-03": {"feishu": 20, "dingtalk": 0},
            "2025-12-20": {"feishu": 30, "dingtalk": 0},
            "2026-10-15": {"feishu": 40, "dingtalk": 0},
            "2026-11-05": {"feishu": 25, "dingtalk": 5},
            "2026-11-20": {"feishu": 20, "dingtalk": 0},
            "2026-12-05": {"feishu": 36, "dingtalk": 9},
        }
        cmp = _dashboard_comparisons(days, date(2026, 10, 1), date(2026, 12, 9), date(2026, 12, 9))
        # Current partial month 2026-12 (cutoff day 9): 45 vs 2026-11 (1..9 = 30) -> +50.0% MoM;
        # vs 2025-12 (1..9 = 20) -> +125.0% YoY.
        cur_m = cmp["summary"]["current_month"]
        self.assertEqual(cur_m["month"], "2026-12")
        self.assertTrue(cur_m["is_partial"])
        self.assertEqual(cur_m["total"], 45)
        self.assertEqual(cur_m["mom"]["prev_total"], 30)
        self.assertEqual(cur_m["mom"]["pct"], 50.0)
        self.assertEqual(cur_m["yoy"]["prev_total"], 20)
        self.assertEqual(cur_m["yoy"]["pct"], 125.0)
        self.assertEqual(cur_m["yoy"]["prev_full_total"], 50)

        # Last completed month 2026-11: 50 vs 2026-10 (40) -> +25.0% MoM; vs 2025-11 (10) -> +400.0% YoY.
        lfm = cmp["summary"]["last_full_month"]
        self.assertEqual(lfm["month"], "2026-11")
        self.assertFalse(lfm["is_partial"])
        self.assertEqual(lfm["mom"]["pct"], 25.0)
        self.assertEqual(lfm["yoy"]["pct"], 400.0)

        # Current partial year 2026 (through Dec 9): 135 vs 2025 YTD through Dec 9 (30) -> +350.0% YoY.
        cur_y = cmp["summary"]["current_year"]
        self.assertEqual(cur_y["year"], "2026")
        self.assertTrue(cur_y["is_partial"])
        self.assertEqual(cur_y["total"], 135)
        self.assertEqual(cur_y["yoy"]["prev_total"], 30)
        self.assertEqual(cur_y["yoy"]["pct"], 350.0)
        self.assertEqual(cur_y["yoy"]["prev_full_total"], 60)
        self.assertEqual(len(cur_y["months"]), 12)


class TestAdaptersAndConfig(unittest.TestCase):
    def test_feishu_and_dingtalk_normalizers(self) -> None:
        fs_conv = sync_feishu.normalize_conversation(
            {
                "chat_id": "oc_test",
                "chat_mode": "p2p",
                "name": "测试看板",
                "p2p_target_type": "bot",
            }
        )
        self.assertEqual(fs_conv["chat_type"], "p2p")
        self.assertTrue(fs_conv["is_bot_chat"])

        dt_msg = sync_dingtalk.normalize_message(
            {
                "openConversationId": "cid_x",
                "messageId": "msg_x",
                "sender": "测试用户乙",
                "senderId": "u_1",
                "text": "好滴",
                "createTime": "2026-11-27 19:45:55",
                "singleChat": True,
            }
        )
        self.assertEqual(dt_msg["platform"], "dingtalk")
        self.assertEqual(dt_msg["content"], "好滴")
        self.assertEqual(dt_msg["chat_type"], "p2p")

    def test_config_filters(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            write_default_config(cfg_path)
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            raw["sync"]["exclude_bots"] = True
            raw["filters"]["feishu"]["deny_name_patterns"] = ["广告"]
            raw["filters"]["dingtalk"]["allow_name_patterns"] = ["项目"]
            cfg_path.write_text(json.dumps(raw, ensure_ascii=False), encoding="utf-8")

            cfg = load_config(cfg_path)
            self.assertFalse(cfg.should_sync_conversation("feishu", "oc_1", "Bot", is_bot_chat=True))
            self.assertFalse(cfg.should_sync_conversation("feishu", "oc_2", "限时广告群", is_bot_chat=False))
            self.assertTrue(cfg.should_sync_conversation("feishu", "oc_3", "核心研发群", is_bot_chat=False))
            self.assertTrue(cfg.should_sync_conversation("dingtalk", "cid_1", "示例项目群"))
            self.assertFalse(cfg.should_sync_conversation("dingtalk", "cid_2", "闲聊群"))

    def test_parse_timestamp(self) -> None:
        iso_str, ts = parse_timestamp("2026-11-12 11:08")
        self.assertEqual(iso_str, "2026-11-12 11:08:00")
        self.assertGreater(ts, 0)


class TestWebAPI(unittest.TestCase):
    def test_http_endpoints(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            cfg_path = Path(tmp) / "config.json"
            write_default_config(cfg_path)
            cfg = load_config(cfg_path)
            with ArchiveDB(cfg.db_path) as db:
                db.upsert_conversation(
                    {"platform": "feishu", "conversation_id": "oc_w1", "name": "测试群", "chat_type": "group"}
                )
                db.upsert_messages(
                    [
                        {
                            "platform": "feishu",
                            "conversation_id": "oc_w1",
                            "message_id": "om_w1",
                            "sender_name": "测试员",
                            "content": "这是一条用于验证Web接口的归档消息",
                            "created_at": "2026-11-27 20:00:00",
                        }
                    ]
                )

            server = create_server(cfg, host="127.0.0.1", port=0)
            port = server.server_address[1]
            t = threading.Thread(target=server.serve_forever, daemon=True)
            t.start()
            try:
                with urlopen(f"http://127.0.0.1:{port}/api/stats") as r:
                    stats = json.loads(r.read().decode("utf-8"))
                self.assertEqual(stats["total_messages"], 1)

                with urlopen(f"http://127.0.0.1:{port}/api/search?q=%E5%BD%92%E6%A1%A3") as r:
                    search_res = json.loads(r.read().decode("utf-8"))
                self.assertEqual(search_res["total"], 1)

                with urlopen(f"http://127.0.0.1:{port}/") as r:
                    html = r.read().decode("utf-8")
                self.assertIn("Chat Archive", html)

                def dashboard(params):
                    with urlopen(f"http://127.0.0.1:{port}/api/dashboard?{params}") as response:
                        return json.load(response)

                # One slow, identical miss is shared; other filter keys can finish independently.
                entered, release = threading.Event(), threading.Event()
                original = ArchiveDB.get_dashboard
                slow_calls = []
                def slow_dashboard(db, platform, period, *args):
                    if period == "2001":
                        slow_calls.append(period)
                        entered.set()
                        release.wait(10)
                    return original(db, platform, period, *args)

                with patch.object(ArchiveDB, "get_dashboard", slow_dashboard), ThreadPoolExecutor(3) as pool:
                    first_slow = pool.submit(dashboard, "range=2001")
                    try:
                        self.assertTrue(entered.wait(3))
                        same = pool.submit(dashboard, "range=2001")
                        other = pool.submit(dashboard, "range=2002")
                        self.assertEqual(other.result(timeout=3)["range"], "2002")
                    finally:
                        release.set()
                    self.assertEqual(first_slow.result(), same.result())
                    self.assertEqual(len(slow_calls), 1)

                first = dashboard("range=2026")
                self.assertEqual(first["kpi"]["total_messages"], 1)
                with patch.object(ArchiveDB, "_dashboard_hours", side_effect=AssertionError("unexpected hourly scan")):
                    summary = dashboard("range=2026&detail=summary")
                self.assertEqual(summary["activity"], {
                    k: v for k, v in first["activity"].items() if k not in ("hourly", "date_hours", "peak_hour")
                })
                self.assertEqual(summary["kpi"], first["kpi"])
                with patch.object(ArchiveDB, "get_dashboard", side_effect=AssertionError("cache miss")):
                    self.assertEqual(dashboard("range=2026"), first)
                with ArchiveDB(cfg.db_path) as writer:
                    writer.upsert_messages([dict(platform="feishu", conversation_id="oc_w1",
                        message_id="bot", sender_name="助手", sender_type="app", created_at="2026-11-27")])
                human = dashboard("platform=feishu&range=2026&exclude_bots=1")
                self.assertTrue(human["exclude_bots"])
                self.assertEqual(human["kpi"]["total_messages"], 1)
                custom = dashboard("range=custom&since=2026-11-27&until=2026-11-27")
                hours = custom["activity"]["hourly"]
                self.assertEqual(len(hours), 24)
                self.assertEqual(hours[20], {"hour":20, "feishu":1, "dingtalk":0, "total":1})
                self.assertEqual(hours[0]["total"], 1)
                self.assertEqual(custom["activity"]["date_hours"], {"2026-11-27": {"20":[1,0], "0":[1,0]}})
                self.assertEqual(human["activity"]["date_hours"], {"2026-11-27": {"20":[1,0]}})
                self.assertEqual(human["activity"]["hourly"][0]["total"], 0)
                empty = dashboard("range=custom&since=2026-11-26&until=2026-11-26")
                self.assertEqual(sum(h["total"] for h in empty["activity"]["hourly"]), 0)
                self.assertIsNone(empty["activity"]["peak_hour"])
                self.assertEqual(dashboard("platform=dingtalk")["kpi"]["total_messages"], 0)
                with patch("chat_archive.web.server.time.monotonic", return_value=time.monotonic() + 61):
                    self.assertEqual(dashboard("range=2026")["kpi"]["total_messages"], 2)
                with ArchiveDB(cfg.db_path) as writer:
                    writer.upsert_messages([dict(platform="feishu", conversation_id="oc_w1",
                        message_id="fourth", sender_name="测试员", created_at="2026-11-28")])
                two_days = dashboard("range=custom&since=2026-11-27&until=2026-11-28")["activity"]
                self.assertEqual(two_days["date_hours"]["2026-11-27"]["0"], [1,0])
                self.assertEqual(two_days["date_hours"]["2026-11-28"]["0"], [1,0])
                self.assertEqual(two_days["hourly"][0]["total"], 2)
                for query in ("range=invalid", "platform=unknown", "exclude_bots=2", "range=custom",
                              "range=custom&since=2026-12-01&until=2026-11-01"):
                    with self.assertRaises(HTTPError) as error:
                        dashboard(query)
                    self.assertEqual(error.exception.code, 400)

                # The real worker lifecycle with a local stand-in for external media tools.
                entered, release = threading.Event(), threading.Event()
                def media_worker(**kwargs):
                    entered.set()
                    release.wait(5)
                    kwargs["db"].upsert_messages([dict(platform="feishu", conversation_id="oc_w1",
                        message_id="third", sender_name="测试员", created_at="2026-11-28")])
                    return SimpleNamespace(downloaded=0, failed=0, errors=[])
                with patch("chat_archive.web.server.sync_media", side_effect=media_worker):
                    with urlopen(Request(f"http://127.0.0.1:{port}/api/sync-media", data=b"{}")) as r:
                        self.assertEqual(r.status, 202)
                    self.assertTrue(entered.wait(2))
                    try:
                        self.assertEqual(dashboard("range=2026")["kpi"]["total_messages"], 3)
                        with self.assertRaises(HTTPError) as busy:
                            urlopen(Request(f"http://127.0.0.1:{port}/api/sync", data=b"{}"), timeout=2)
                        self.assertEqual(busy.exception.code, 409)
                    finally:
                        release.set()
                    for _ in range(100):
                        with urlopen(f"http://127.0.0.1:{port}/api/sync/status") as r:
                            if not json.load(r)["running"]:
                                break
                        time.sleep(.02)
                    self.assertEqual(dashboard("range=2026")["kpi"]["total_messages"], 4)

                # Verify /media/ serves files and supports HTTP Range requests
                sample_media = cfg.media_dir / "dingtalk" / "cid_1" / "clip.mp4"
                sample_media.parent.mkdir(parents=True, exist_ok=True)
                sample_media.write_bytes(b"0123456789abcdef")
                req = Request(
                    f"http://127.0.0.1:{port}/media/dingtalk/cid_1/clip.mp4",
                    headers={"Range": "bytes=4-9"},
                )
                with urlopen(req) as r:
                    self.assertEqual(r.status, 206)
                    self.assertEqual(r.read(), b"456789")
            finally:
                server.shutdown()
                server.server_close()


class TestMediaExtractionAndExport(unittest.TestCase):
    def test_extract_feishu_and_dingtalk_attachments(self) -> None:
        fs_atts = extract_feishu_attachments(
            {
                "platform": "feishu",
                "conversation_id": "oc_1",
                "message_id": "om_1",
                "msg_type": "post",
                "content": "请看截图\n![Image](img_v3_test_screenshot_001)",
                "deleted": 0,
            }
        )
        self.assertEqual(len(fs_atts), 1)
        self.assertEqual(fs_atts[0]["resource_type"], "image")
        self.assertEqual(fs_atts[0]["kind"], "image")

        fs_video = extract_feishu_attachments(
            {
                "platform": "feishu",
                "conversation_id": "oc_1",
                "message_id": "om_2",
                "msg_type": "media",
                "content": "[Media: demo.mp4 (file_v3_1234567890abcdef)]",
                "deleted": 0,
            }
        )
        self.assertEqual(len(fs_video), 1)
        self.assertEqual(fs_video[0]["resource_type"], "file")
        self.assertEqual(fs_video[0]["kind"], "video")
        self.assertEqual(fs_video[0]["file_name"], "demo.mp4")

        # DingTalk duplicate image refs ($iw + @lQLP) collapse to 1
        dt_img = extract_dingtalk_attachments(
            {
                "platform": "dingtalk",
                "conversation_id": "cid_1",
                "message_id": "msg_1",
                "content": "[图片消息](mediaId=$iwEc123456)",
                "raw_json": json.dumps(
                    {
                        "text": "[图片消息](mediaId=$iwEc123456)",
                        "resourceRefs": [
                            {"resourceId": "$iwEc123456", "resourceIdType": "mediaId"},
                            {"resourceId": "@lQLP987654", "resourceIdType": "mediaId", "contentType": "image"},
                        ],
                    }
                ),
            }
        )
        self.assertEqual(len(dt_img), 1)
        self.assertEqual(dt_img[0]["resource_key"], "@lQLP987654")
        self.assertEqual(dt_img[0]["kind"], "image")

        # DingTalk Drive fileId
        file_id = "test_drive_file_001"
        dt_drive = extract_dingtalk_attachments(
            {
                "platform": "dingtalk",
                "conversation_id": "cid_1",
                "message_id": "msg_2",
                "content": f"[文件] 测试报表.xlsx fileId: {file_id}",
                "raw_json": json.dumps(
                    {
                        "text": f"[文件] 测试报表.xlsx fileId: {file_id}",
                        "resourceRefs": [
                            {
                                "contentType": "file",
                                "name": "测试报表.xlsx",
                                "resourceId": file_id,
                                "resourceIdType": "fileId",
                            }
                        ],
                    }
                ),
            }
        )
        self.assertEqual(len(dt_drive), 1)
        self.assertEqual(dt_drive[0]["resource_type"], "fileId")
        self.assertEqual(dt_drive[0]["file_name"], "测试报表.xlsx")

    def test_dingtalk_shared_folder_is_a_link_and_real_file_is_preserved(self):
        folder = "000000000001"
        url = "https://qr.dingtalk.com/page/yunpan?type=folder&amp;spaceId=0000000000&amp;fileId=" + folder
        bad = {"resourceIdType": "fileId", "resourceId": folder + "&amp;type=folder"}
        file = {"resourceIdType": "fileId", "resourceId": "realFile123"}
        message = {"platform": "dingtalk", "conversation_id": "c", "message_id": "m", "content": url}
        self.assertEqual(extract_dingtalk_attachments(message), [])
        raw = {"text": url, "resourceRefs": [dict(bad, resourceId=folder), bad, file]}
        self.assertEqual([a["resource_key"] for a in extract_dingtalk_attachments(dict(message, raw=raw))],
                         ["realFile123"])
        quoted = {"text": "照片分享链接在这里", "resourceRefs": [bad], "quotedMessage": {"text": url}}
        self.assertEqual(extract_dingtalk_attachments(dict(message, raw=quoted)), [])
        with tempfile.TemporaryDirectory() as tmp, ArchiveDB(Path(tmp) / "test.db") as db:
            db.upsert_messages([message])
            db.upsert_attachments([dict(message, resource_key=bad["resourceId"], resource_type="fileId"),
                                   dict(message, resource_key=file["resourceId"], resource_type="fileId")])
            scan_and_register_attachments(db, "dingtalk")
            self.assertEqual([a["resource_key"] for a in db.list_pending_attachments()], ["realFile123"])
            self.assertEqual(db.conn.execute("SELECT content FROM messages").fetchone()[0], url)

    def test_forwarded_media_belongs_to_child_but_is_listed_on_parent(self):
        ref = {"resourceId": "@test-image", "resourceIdType": "mediaId", "contentType": "image"}
        raw = {"forwarded": [{"messageId": "child", "conversationId": "source-chat",
                              "resourceRefs": [ref]}], "resourceRefs": [ref]}
        media = extract_dingtalk_attachments({"conversation_id": "destination-chat", "message_id": "forward",
                                             "raw": raw})
        self.assertEqual(len(media), 1)
        self.assertEqual((media[0]["message_id"], media[0]["conversation_id"]), ("forward", "destination-chat"))
        self.assertEqual(_forward_media_source(raw, ref["resourceId"]),
                         {"message_id": "child", "conversation_id": "source-chat"})
        self.assertEqual(_forward_media_source(raw, "@unrelated"), {})
        del raw["resourceRefs"]
        self.assertEqual(media, extract_dingtalk_attachments({"conversation_id": "destination-chat",
                                                              "message_id": "forward", "raw": raw}))

    def test_reuse_verified_local_copy_for_a_forward(self):
        with tempfile.TemporaryDirectory() as tmp, ArchiveDB(Path(tmp) / "test.db") as db:
            cfg = SimpleNamespace(media_dir=Path(tmp))
            base = {"platform": "dingtalk", "conversation_id": "one", "message_id": "original",
                    "resource_key": "opaque-file-key", "resource_type": "fileId"}
            db.upsert_attachments([base])
            aid = db.conn.execute("SELECT id FROM attachments").fetchone()[0]
            path = Path(tmp) / "saved.xlsx"
            path.write_bytes(b"workbook")
            db.mark_attachment_downloaded(aid, path.name, path.name, "application/octet-stream", "file", 8)
            forwarded = dict(base, conversation_id="other", message_id="forward")
            self.assertEqual(_archived_resource(db, cfg, forwarded)["local_path"], path.name)
            db.mark_attachment_failed(aid, "late retry")
            self.assertIsNotNone(_archived_resource(db, cfg, forwarded))
            path.write_bytes(b"")
            self.assertIsNone(_archived_resource(db, cfg, forwarded))
            self.assertIsNone(_archived_resource(db, cfg, dict(forwarded, resource_key="12345")))

    def test_scan_register_and_markdown_export_with_media(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            db = ArchiveDB(root / "test.db")
            try:
                db.upsert_conversation(
                    {"platform": "feishu", "conversation_id": "oc_m", "name": "媒体群", "chat_type": "group"}
                )
                db.upsert_messages(
                    [
                        {
                            "platform": "feishu",
                            "conversation_id": "oc_m",
                            "message_id": "om_m1",
                            "sender_name": "测试用户甲",
                            "msg_type": "image",
                            "content": "[Image: img_v3_abcdef123456]",
                            "created_at": "2026-11-27 12:00:00",
                        }
                    ]
                )
                scanned, inserted = scan_and_register_attachments(db)
                self.assertEqual((scanned, inserted), (1, 1))
                pending = db.list_pending_attachments()
                self.assertEqual(len(pending), 1)
                db.mark_attachment_downloaded(
                    att_id=pending[0]["id"],
                    local_path="feishu/oc_m/photo.png",
                    file_name="photo.png",
                    mime_type="image/png",
                    kind="image",
                    size_bytes=2048,
                )
                msgs = db.get_messages("feishu", "oc_m")["items"]
                self.assertEqual(len(msgs[0]["attachments"]), 1)
                self.assertEqual(msgs[0]["attachments"][0]["status"], "downloaded")

                res = export_markdown(
                    db, root / "exports", media_dir=root / "media"
                )
                md = Path(res["files_written"][0]).read_text(encoding="utf-8")
                self.assertIn("![photo.png](", md)
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
