# -*- coding: utf-8 -*-
"""Tests for direct image planning, hardlink batching and in-process decrypt."""
import hashlib
import importlib.util
import os
import sqlite3
import struct
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from Crypto.Cipher import AES
from Crypto.Util import Padding

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from vendor.wechat42 import media  # noqa: E402
from vendor.wechat42.export import ChatStore  # noqa: E402

TALKER = "123@chatroom"
TOP = hashlib.md5(TALKER.encode("utf-8")).hexdigest()
TS_JAN = int(datetime(2026, 1, 5, 10, 0).timestamp())
TS_FEB = int(datetime(2026, 2, 10, 10, 0).timestamp())


def load_native():
    spec = importlib.util.spec_from_file_location(
        "native_backend_direct_media", SCRIPTS / "native-backend.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


native = load_native()


def make_dat(path: Path, payload: bytes = b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


def make_v2_jpeg(code: str, wxid: str, payload: bytes) -> bytes:
    aes_key = hashlib.md5(f"{code}{wxid}".encode()).hexdigest()[:16].encode()
    plain = b"\xff\xd8\xff\xe0" + payload
    aes_size, xor_size = 24, 4
    sealed = AES.new(aes_key, AES.MODE_ECB).encrypt(
        Padding.pad(plain[:aes_size], 16))
    tail = bytes(b ^ (int(code) & 0xFF) for b in plain[-xor_size:])
    return (media.MAGIC_V2 + struct.pack("<LLx", aes_size, xor_size)
            + sealed + plain[aes_size:-xor_size] + tail)


class Fixture:
    """Minimal work/account tree with hardlink.db + message/contact DBs."""

    def __init__(self, root: Path):
        self.root = root
        self.work = root / "work"
        self.account = root / "account"
        self.attach = self.account / "msg" / "attach"
        for sub in ("contact", "hardlink", "message", "_images"):
            (self.work / sub).mkdir(parents=True, exist_ok=True)
        self.attach.mkdir(parents=True, exist_ok=True)
        c = sqlite3.connect(self.work / "contact" / "contact.db")
        c.execute("create table contact (username text, remark text, nick_name text)")
        c.execute("insert into contact values ('wxid_me', '我', 'Me')")
        c.commit()
        c.close()
        h = sqlite3.connect(self.work / "hardlink" / "hardlink.db")
        h.execute("create table dir2id (username text primary key)")
        h.execute(
            "create table image_hardlink_info_v4 (md5_hash integer, md5 text, "
            "type integer, file_name text, file_size integer, modify_time integer, "
            "dir1 integer, dir2 integer, _rowid_ integer primary key asc, "
            "extra_buffer blob)")
        h.execute(
            "create table video_hardlink_info_v4 (md5_hash integer, md5 text, "
            "type integer, file_name text, file_size integer, modify_time integer, "
            "dir1 integer, dir2 integer, _rowid_ integer primary key asc, "
            "extra_buffer blob)")
        h.commit()
        h.close()
        self._next_rowid = 1

    def add_dir(self, name: str) -> int:
        rowid = self._next_rowid
        self._next_rowid += 1
        h = sqlite3.connect(self.work / "hardlink" / "hardlink.db")
        h.execute("insert into dir2id(rowid, username) values (?, ?)", (rowid, name))
        h.commit()
        h.close()
        return rowid

    def add_hardlink(self, table: str, md5: str, name: str, d1: int, d2: int):
        h = sqlite3.connect(self.work / "hardlink" / "hardlink.db")
        h.execute(
            f'insert into "{table}" (md5, type, file_name, dir1, dir2) '
            "values (?, 0, ?, ?, ?)", (md5, name, d1, d2))
        h.commit()
        h.close()

    def store(self) -> ChatStore:
        return ChatStore(str(self.work), images_dir=str(self.work / "_images"),
                         voices_dir="", my_wxid="wxid_me")


def plain_image(local_id: int, ts: int, stem: str, xml_md5: str = "") -> dict:
    raw = f'<msg><img aeskey="k" md5="{xml_md5 or stem}" length="100"/></msg>'
    return {
        "local_id": local_id,
        "server_id": f"srv-{local_id}",
        "ts": ts,
        "local_type": 3,
        "kind": "image",
        "image_md5": stem,
        "raw_content": raw,
        "media": "",
        "content": {"kind": "image", "text": "[图片]"},
    }


def record_image(msg_local_id: int, ts: int, md5: str) -> dict:
    return {
        "local_id": msg_local_id,
        "server_id": f"srv-{msg_local_id}",
        "ts": ts,
        "local_type": (19 << 32) | 49,
        "kind": "chat_history",
        "image_md5": "",
        "raw_content": "<msg><appmsg/></msg>",
        "media": "",
        "content": {
            "kind": "chat_history",
            "text": "[聊天记录]",
            "records": [
                {"datatype": 2, "kind": "image", "md5": md5,
                 "thumb_md5": "", "sender": "张三", "text": "[图片]",
                 "media": "", "image_md5": ""},
            ],
        },
    }


class DirectImagePlanTest(unittest.TestCase):
    def test_plain_image_in_message_month_and_fresh_skip(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(Path(tmp))
            stem = "a" * 32
            src = fx.attach / TOP / "2026-01" / "Img" / f"{stem}.dat"
            make_dat(src)
            store = fx.store()
            msgs = [plain_image(1, TS_JAN, stem)]
            md5s, pending, unresolved, aliases = native._prepare_direct_images(
                store, fx.work, fx.account, TALKER, msgs)
            self.assertEqual(md5s, {stem})
            self.assertEqual(pending, [(str(src), str(fx.work / "_images" / TOP / "2026-01" / "Img"))])
            self.assertEqual(unresolved, set())
            self.assertEqual(aliases, {})

            # An existing output newer than the .dat skips the pending entry
            outdir = fx.work / "_images" / TOP / "2026-01" / "Img"
            outdir.mkdir(parents=True)
            decoded = outdir / f"{stem}.jpg"
            decoded.write_bytes(b"jpg")
            later = src.stat().st_mtime + 10
            os.utime(decoded, (later, later))
            md5s, pending, unresolved, aliases = native._prepare_direct_images(
                store, fx.work, fx.account, TALKER, msgs)
            self.assertEqual((md5s, pending, unresolved, aliases), ({stem}, [], set(), {}))

    def test_plain_image_found_in_other_month_with_thumbnail_suffix(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(Path(tmp))
            stem = "b" * 32
            src = fx.attach / TOP / "2026-02" / "Img" / f"{stem}_h.dat"
            make_dat(src)
            store = fx.store()
            # Message claims January, file lives in February
            msgs = [plain_image(1, TS_JAN, stem)]
            md5s, pending, unresolved, aliases = native._prepare_direct_images(
                store, fx.work, fx.account, TALKER, msgs)
            self.assertEqual([p[0] for p in pending], [str(src)])
            self.assertEqual(unresolved, set())
            self.assertEqual(aliases, {})

    def test_plain_image_without_cache_stem_resolves_via_hardlink_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(Path(tmp))
            xml_md5 = "c" * 32
            real_stem = "d" * 32
            d_top = fx.add_dir("someTopDir")
            d_month = fx.add_dir("2026-08")
            src = fx.attach / "someTopDir" / "2026-08" / "Img" / f"{real_stem}_t.dat"
            make_dat(src)
            fx.add_hardlink("image_hardlink_info_v4", xml_md5, f"{real_stem}_t.dat", d_top, d_month)
            store = fx.store()
            # packed_info_data held no stem -> parse fell back to the XML md5
            msgs = [plain_image(1, TS_JAN, xml_md5, xml_md5)]
            md5s, pending, unresolved, aliases = native._prepare_direct_images(
                store, fx.work, fx.account, TALKER, msgs)
            self.assertEqual(md5s, {xml_md5})
            self.assertEqual([p[0] for p in pending], [str(src)])
            self.assertEqual(aliases, {xml_md5: real_stem})

    def test_record_image_resolved_by_hardlink_and_missing_record_is_not_scanned(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(Path(tmp))
            local_md5 = "e" * 32
            absent_md5 = "f" * 32
            d_top = fx.add_dir("recTop")
            d_month = fx.add_dir("2026-08")
            src = fx.attach / "recTop" / "2026-08" / "Img" / "9999.dat"
            make_dat(src)
            fx.add_hardlink("image_hardlink_info_v4", local_md5, "9999.dat", d_top, d_month)
            store = fx.store()
            msgs = [record_image(5, TS_JAN, local_md5)]
            md5s, pending, unresolved, aliases = native._prepare_direct_images(
                store, fx.work, fx.account, TALKER, msgs)
            self.assertEqual(md5s, {local_md5})
            self.assertEqual([p[0] for p in pending], [str(src)])
            self.assertEqual(unresolved, set())

            msgs = [record_image(6, TS_JAN, absent_md5)]
            md5s, pending, unresolved, aliases = native._prepare_direct_images(
                store, fx.work, fx.account, TALKER, msgs)
            self.assertEqual((pending, unresolved), ([], {absent_md5}))

            # prepare_target_images must not launch the whole-tree scan for
            # record-only md5s; unresolved plain stems still fall back.
            fake_v2 = SimpleNamespace(clean_account_id=lambda name: name,
                                      find_codes=lambda: ["123"])
            with mock.patch.object(native, "_v2_decode", return_value=fake_v2), \
                    mock.patch.object(native, "prepare_images") as scan:
                result = native.prepare_target_images(
                    store, fx.work, fx.account, [record_image(7, TS_JAN, absent_md5)], TALKER)
                self.assertEqual(result, {})
                scan.assert_not_called()

            plain_stem = "1" * 32
            with mock.patch.object(native, "_v2_decode", return_value=fake_v2), \
                    mock.patch.object(native, "prepare_images") as scan:
                native.prepare_target_images(
                    store, fx.work, fx.account,
                    [plain_image(8, TS_JAN, plain_stem)], TALKER)
                scan.assert_called_once()
                self.assertEqual(scan.call_args.kwargs["only_md5s"], {plain_stem})


class ResolveMediaTest(unittest.TestCase):
    def test_resolve_media_refreshes_plain_and_record_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(Path(tmp))
            real_stem = "d" * 32
            img_dir = fx.work / "_images" / "someTopDir" / "2026-08" / "Img"
            img_dir.mkdir(parents=True)
            decoded = img_dir / f"{real_stem}.jpg"
            decoded.write_bytes(b"jpg")
            store = fx.store()
            xml_md5 = "c" * 32

            local_md5 = "e" * 32
            rec_decoded = fx.work / "_images" / "recTop" / "2026-08" / "Img" / "9999.jpg"
            rec_decoded.parent.mkdir(parents=True)
            rec_decoded.write_bytes(b"jpg")
            d_top = fx.add_dir("recTop")
            d_month = fx.add_dir("2026-08")
            fx.add_hardlink("image_hardlink_info_v4", local_md5, "9999_h.dat", d_top, d_month)

            msgs = [plain_image(1, TS_JAN, xml_md5, xml_md5)]
            store.resolve_media(msgs, TALKER, {xml_md5: real_stem})
            self.assertEqual(msgs[0]["media"], str(decoded))

            rec_msgs = [record_image(2, TS_JAN, local_md5)]
            store.resolve_media(rec_msgs, TALKER)
            rec = rec_msgs[0]["content"]["records"][0]
            self.assertEqual(rec["media"], str(rec_decoded))
            self.assertEqual(rec["image_md5"], "9999")


class HardlinkCacheTest(unittest.TestCase):
    def test_prefetch_batches_and_caches_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(Path(tmp))
            d_top = fx.add_dir("recTop")
            d_month = fx.add_dir("2026-08")
            md5_a, md5_b, md5_c = "a" * 32, "b" * 32, "c" * 32
            fx.add_hardlink("image_hardlink_info_v4", md5_a, "1", d_top, d_month)
            fx.add_hardlink("image_hardlink_info_v4", md5_a, "aaaa_h.dat", d_top, d_month)
            fx.add_hardlink("image_hardlink_info_v4", md5_b, "bbbb.dat", d_top, d_month)
            store = fx.store()

            executions = []
            real_connect = sqlite3.connect

            def counting_connect(*args, **kwargs):
                conn = real_connect(*args, **kwargs)
                conn.set_trace_callback(executions.append)
                return conn

            with mock.patch("vendor.wechat42.export.sqlite3.connect",
                            side_effect=counting_connect):
                store.prefetch_hardlink({md5_a, md5_b, md5_c}, "image")
                self.assertEqual(len(executions), 1)
                self.assertIn("where md5 in", executions[0])
                # Already cached: no new query
                self.assertEqual(len(store.hardlink_rows(md5_a, "image")), 2)
                self.assertEqual(len(store.hardlink_rows(md5_b, "image")), 1)
                self.assertEqual(store.hardlink_rows(md5_c, "image"), [])
                self.assertEqual(len(executions), 1)
                # hardlink_stem skips the internal-id row and strips _h
                self.assertEqual(store.hardlink_stem(md5_a, "image"), "aaaa")

    def test_find_linked_image_uses_index_and_falls_back_to_md5(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(Path(tmp))
            d_top = fx.add_dir("recTop")
            d_month = fx.add_dir("2026-08")
            md5 = "a" * 32
            fx.add_hardlink("image_hardlink_info_v4", md5, "aaaa_t.dat", d_top, d_month)
            img_a = fx.work / "_images" / "somewhere" / "aaaa.jpg"
            img_a.parent.mkdir(parents=True)
            img_a.write_bytes(b"jpg")

            md5_b = "b" * 32
            fx.add_hardlink("image_hardlink_info_v4", md5_b, "0", d_top, d_month)
            img_b = fx.work / "_images" / "somewhere" / f"{md5_b}.jpg"
            img_b.write_bytes(b"jpg")
            store = fx.store()
            self.assertEqual(store.find_linked_image(md5), str(img_a))
            self.assertEqual(store.find_linked_image(md5_b), str(img_b))

    def test_self_info_cache_tolerates_missing_my_user_info(self):
        with tempfile.TemporaryDirectory() as tmp:
            fx = Fixture(Path(tmp))
            store = fx.store()
            first = store.self_info()
            self.assertEqual(first["wxid"], "wxid_me")
            self.assertEqual(first["nickname"], "我")
            self.assertIsNot(store.self_info(), first)
            self.assertEqual(store.contacts()["wxid_me"], "我")


class DecryptImagesTest(unittest.TestCase):
    def test_small_batch_decrypts_in_process_with_key_from_candidates(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attach = root / "attach"
            stem = "a" * 32
            payload = os.urandom(60)
            src = attach / "topA" / "2026-01" / "Img" / f"{stem}.dat"
            make_dat(src, make_v2_jpeg("123", "wxid", payload))
            outdir = root / "out" / "topA" / "2026-01" / "Img"

            with mock.patch.object(media, "ProcessPoolExecutor",
                                   side_effect=AssertionError("must not spawn a pool")):
                result = media.decrypt_images(
                    [(str(src), str(outdir))], str(attach), "wxid", ["999", "123"])

            self.assertEqual(result["total"], 1)
            self.assertEqual(result["ok"], 1)
            self.assertEqual(result["failed"], 0)
            self.assertEqual(result["formats"], {".jpg": 1})
            decoded = outdir / f"{stem}.jpg"
            self.assertTrue(decoded.is_file())
            self.assertEqual(decoded.read_bytes(), b"\xff\xd8\xff\xe0" + payload)

    def test_empty_batch_returns_zeroes(self):
        self.assertEqual(
            media.decrypt_images([], "/nonexistent", "wxid", ["123"]),
            {"total": 0, "ok": 0, "skipped": 0, "failed": 0, "formats": {}})

    def test_resolve_ffmpeg_falls_back_to_imageio_bundled_binary(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "ffmpeg.exe"
            fake.write_bytes(b"x")
            fake_mod = SimpleNamespace(get_ffmpeg_exe=lambda: str(fake))
            with mock.patch.object(media.shutil, "which", return_value=None), \
                    mock.patch.dict(sys.modules, {"imageio_ffmpeg": fake_mod}):
                self.assertEqual(media.resolve_ffmpeg(), str(fake))
            with mock.patch.object(media.shutil, "which", return_value=None), \
                    mock.patch.dict(sys.modules, {"imageio_ffmpeg": None}):
                self.assertEqual(media.resolve_ffmpeg(), "")
            with mock.patch.object(media.shutil, "which", return_value="/usr/bin/ffmpeg"):
                self.assertEqual(media.resolve_ffmpeg(), "/usr/bin/ffmpeg")


if __name__ == "__main__":
    unittest.main()
