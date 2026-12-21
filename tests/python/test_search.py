# -*- coding: utf-8 -*-
"""Tests for the fast WeChat 4.2 keyword search (FTS LIKE + supplement scan)."""
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "wechat42-search.py"
TS = 1767578400  # 2026-01-05 10:00 (local)


class SearchTest(unittest.TestCase):
    def make_work(self, root: Path) -> Path:
        work = root / "work"
        for sub in ("session", "contact", "message"):
            (work / sub).mkdir(parents=True)

        contact = __import__("sqlite3").connect(work / "contact" / "contact.db")
        contact.execute("create table contact (username text, remark text, nick_name text)")
        contact.execute("insert into contact values ('wxid_me', '我', 'Me')")
        contact.execute("insert into contact values ('wxid_lisi', '李四', 'LS')")
        contact.execute("insert into contact values ('wxid_new', '', '新朋友')")
        contact.execute("create table my_user_info (user_name text, nick_name text)")
        contact.execute("insert into my_user_info values ('wxid_me', 'Me')")
        contact.commit()
        contact.close()

        session = __import__("sqlite3").connect(work / "session" / "session.db")
        session.execute("create table SessionTable (username text, last_timestamp integer, summary text)")
        session.execute("insert into SessionTable values ('123@chatroom', ?, 'hi')", (TS,))
        session.execute("insert into SessionTable values ('wxid_new', ?, 'yo')", (TS + 10,))
        session.commit()
        session.close()

        fts = __import__("sqlite3").connect(work / "message" / "message_fts.db")
        fts.execute(
            "create table message_fts_v4_0 (acontent, message_local_id, sort_seq, "
            "local_type, session_id, sender_id, create_time)"
        )
        fts.execute("create table name2id (username text)")
        # rowid 1 = group, 2 = lisi, 3 = me, 4 = wxid_new
        for rid, username in enumerate(
                ["123@chatroom", "wxid_lisi", "wxid_me", "wxid_new"], start=1):
            fts.execute("insert into name2id(rowid, username) values (?, ?)", (rid, username))
        # Indexed text message mentioning the keyword
        fts.execute(
            "insert into message_fts_v4_0 values (?, ?, ?, ?, ?, ?, ?)",
            ("找老王确认一下", 5, 0, 1, 1, 2, TS + 100),
        )
        # Indexed appmsg file title (title ends with \x08 in WeChat's index)
        fts.execute(
            "insert into message_fts_v4_0 values (?, ?, ?, ?, ?, ?, ?)",
            ("老王报价单.xlsx\x08", 6, 0, (6 << 32) | 49, 1, 2, TS + 200),
        )
        fts.commit()
        fts.close()

        msg = __import__("sqlite3").connect(work / "message" / "message_0.db")
        group_table = "Msg_" + hashlib.md5("123@chatroom".encode()).hexdigest()
        msg.execute(
            f'create table "{group_table}" (local_id integer, local_type integer, '
            "create_time integer, real_sender_id integer, message_content blob)"
        )
        # Non-indexed type (system notice, base 10000) in a session that IS indexed
        msg.execute(
            f'insert into "{group_table}" values (?, ?, ?, ?, ?)',
            (7, 10000, TS + 300, 0, "老王 加入了群聊"),
        )
        # A text row newer than the highest indexed local_id (index lag)
        msg.execute(
            f'insert into "{group_table}" values (?, ?, ?, ?, ?)',
            (8, 1, TS + 400, 2, "老王 刚发的消息"),
        )
        new_table = "Msg_" + hashlib.md5("wxid_new".encode()).hexdigest()
        msg.execute(
            f'create table "{new_table}" (local_id integer, local_type integer, '
            "create_time integer, real_sender_id integer, message_content blob)"
        )
        # Session with no FTS rows at all
        msg.execute(
            f'insert into "{new_table}" values (?, ?, ?, ?, ?)',
            (1, 1, TS + 500, 4, "我也想找老王"),
        )
        msg.commit()
        msg.close()
        return work

    def run_search(self, work: Path, *args):
        res = subprocess.run(
            [sys.executable, str(SCRIPT), "--work-dir", str(work), *args],
            capture_output=True, text=True, encoding="utf-8",
            env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8", "PYTHONUTF8": "1"},
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        return json.loads(res.stdout)

    def test_finds_fts_supplement_and_unindexed_sessions(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = self.make_work(Path(tmp))
            out = Path(tmp) / "search.json"
            data = self.run_search(work, "--query", "老王", "--out", str(out))
            self.assertEqual(data["count"], 5)
            self.assertTrue(out.is_file())
            payload = json.loads(out.read_text(encoding="utf-8"))
            self.assertEqual(payload["schema"], "wechat42-search/v1")
            texts = sorted(m["text"] for m in payload["matches"])
            self.assertIn("找老王确认一下", texts)
            self.assertIn("老王报价单.xlsx", texts)  # \x08 stripped
            self.assertIn("老王 加入了群聊", texts)  # non-indexed type supplement
            self.assertIn("老王 刚发的消息", texts)  # index-lag supplement
            self.assertIn("我也想找老王", texts)  # session without FTS rows
            fts = [m for m in payload["matches"] if m["source"] == "fts"]
            self.assertEqual(len(fts), 2)
            self.assertEqual(fts[0]["session"], "123@chatroom")  # no contact remark -> username
            self.assertEqual(fts[0]["sender"], "李四")
            self.assertTrue(fts[0]["is_group"])
            stats = payload["stats"]
            self.assertEqual(stats["mode"], "fts")
            self.assertEqual(stats["fts_hits"], 2)
            self.assertEqual(stats["supplement_hits"], 3)

    def test_time_range_and_name_hits(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = self.make_work(Path(tmp))
            data = self.run_search(
                work, "--query", "老王",
                "--from", "2026-01-04", "--to", "2026-01-04",
            )
            self.assertEqual(data["count"], 0)
            data = self.run_search(work, "--query", "新朋友")
            hits = [m for m in data["preview"] if m["source"] == "session"]
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["username"], "wxid_new")
            self.assertEqual(hits[0]["text"], "[会话名称/ID 命中]")

    def test_no_supplement_uses_only_fts(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = self.make_work(Path(tmp))
            data = self.run_search(work, "--query", "老王", "--no-supplement")
            self.assertEqual(data["count"], 2)
            self.assertEqual(data["stats"]["supplement_hits"], 0)


if __name__ == "__main__":
    unittest.main()
