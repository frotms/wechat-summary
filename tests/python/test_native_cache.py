# -*- coding: utf-8 -*-
"""Tests for native-backend cache invalidation helpers."""
import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "native_backend", ROOT / "scripts" / "native-backend.py")
native = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(native)


class NativeCacheTest(unittest.TestCase):
    def test_article_fetch_writes_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            account = root / "account"
            account.mkdir()
            out = root / "out"
            msgs = [{
                "local_id": 1, "ts": 123, "kind": "text",
                "content": {},
                "raw_content": "看这个 https://mp.weixin.qq.com/s/x",
            }]
            with mock.patch.object(native, "fetch_article",
                                   return_value=("<html>x</html>", "标题", "正文")), \
                    mock.patch.dict(os.environ,
                                    {"WEFLOW_NATIVE_FETCH_ARTICLES": "1"}):
                native.write_assets(None, msgs, out, "t", account, work)
            manifest = json.loads(
                (out / "t_assets" / "manifest.json").read_text(encoding="utf-8"))
            entry = manifest["messages"]["1:123"]
            self.assertEqual(entry["kind"], "article")
            self.assertEqual(entry["title"], "标题")
            self.assertTrue((out / entry["path"]).is_file())
            self.assertTrue((out / entry["html"]).is_file())

    def test_sticker_download_writes_manifest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            account = root / "account"
            account.mkdir()
            out = root / "out"
            md5 = "a" * 32
            png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 16
            msgs = [{
                "local_id": 2, "ts": 456, "kind": "sticker",
                "raw_content": f'<emoji md5="{md5}" cdnurl="https://a.qpic.cn/x"/>',
            }]
            with mock.patch.object(native, "prepare_target_stickers", return_value={}), \
                    mock.patch.object(native, "fetch_sticker", return_value=(png, ".png")), \
                    mock.patch.dict(os.environ,
                                    {"WEFLOW_NATIVE_DOWNLOAD_STICKERS": "1"}):
                native.write_assets(None, msgs, out, "t", account, work)
            manifest = json.loads(
                (out / "t_assets" / "manifest.json").read_text(encoding="utf-8"))
            entry = manifest["messages"]["2:456"]
            self.assertEqual(entry["kind"], "sticker")
            self.assertTrue((out / entry["path"]).is_file())

    def test_file_index_ttl_and_force_refresh(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            account = root / "account"
            files = account / "msg" / "file" / "2026-01"
            files.mkdir(parents=True)
            (files / "a.pdf").write_text("a", encoding="utf-8")

            index = native.file_index(work, account)
            self.assertIn("a.pdf", index)

            (files / "b.pdf").write_text("b", encoding="utf-8")
            with mock.patch.dict(os.environ, {"WEFLOW_NATIVE_FILE_INDEX_TTL": "0"}):
                index = native.file_index(work, account)
            self.assertIn("b.pdf", index)

            (files / "c.pdf").write_text("c", encoding="utf-8")
            with mock.patch.dict(os.environ, {"WEFLOW_NATIVE_FILE_INDEX_TTL": "3600"}):
                cached = native.file_index(work, account)
            self.assertNotIn("c.pdf", cached)

            with mock.patch.dict(os.environ, {
                "WEFLOW_NATIVE_FILE_INDEX_TTL": "3600",
                "WEFLOW_NATIVE_REFRESH_FILE_INDEX": "1",
            }):
                refreshed = native.file_index(work, account)
            self.assertIn("c.pdf", refreshed)

    def test_video_index_reuses_fresh_cache_and_refreshes_when_stale(self):
        from types import SimpleNamespace

        class FakeStore:
            def __init__(self, cache):
                self.video_cache = str(cache)
                self.refreshed = 0
                self.loaded = 0

            def refresh_video_index(self):
                self.refreshed += 1

            def video_index(self):
                self.loaded += 1

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache = root / "video_index.json"
            cache.write_text("{}", encoding="utf-8")
            args = SimpleNamespace(refresh_video_index=False)

            store = FakeStore(cache)
            with mock.patch.dict(os.environ, {"WEFLOW_NATIVE_VIDEO_INDEX_TTL": "3600"}):
                native.prepare_video_index(store, args)
            self.assertEqual((store.refreshed, store.loaded), (0, 1))

            old = os.path.getmtime(cache) - 7200
            os.utime(cache, (old, old))
            store = FakeStore(cache)
            with mock.patch.dict(os.environ, {"WEFLOW_NATIVE_VIDEO_INDEX_TTL": "3600"}):
                native.prepare_video_index(store, args)
            self.assertEqual((store.refreshed, store.loaded), (1, 0))

            store = FakeStore(cache)
            with mock.patch.dict(os.environ, {"WEFLOW_NATIVE_REFRESH_VIDEO_INDEX": "1"}):
                native.prepare_video_index(store, args)
            self.assertEqual(store.refreshed, 1)

            store = FakeStore(cache)
            with mock.patch.dict(os.environ, {"WEFLOW_NATIVE_VIDEO_INDEX_TTL": "3600"}):
                native.prepare_video_index(store, SimpleNamespace(refresh_video_index=True))
            self.assertEqual(store.refreshed, 1)

            # missing cache always refreshes
            store = FakeStore(root / "missing.json")
            with mock.patch.dict(os.environ, {"WEFLOW_NATIVE_VIDEO_INDEX_TTL": "3600"}):
                native.prepare_video_index(store, args)
            self.assertEqual((store.refreshed, store.loaded), (1, 0))

    def test_file_index_skips_media_dirs_and_ignored_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            account = root / "account"
            month = account / "msg" / "file" / "2026-01"
            month.mkdir(parents=True)
            (month / "a.pdf").write_text("a", encoding="utf-8")
            (month / "b.tmp").write_text("tmp", encoding="utf-8")
            (month / "c.dat").write_bytes(b"dat")
            # Attach tree: docs live under Rec/<hash>/F/<n>/; Img/image dirs are skipped
            rec = account / "msg" / "attach" / "ab" / "2026-01" / "Rec" / "hash1" / "F" / "1"
            rec.mkdir(parents=True)
            (rec / "doc.docx").write_text("doc", encoding="utf-8")
            (rec / "thumb.thumb").write_bytes(b"t")
            img = account / "msg" / "attach" / "ab" / "2026-01" / "Img"
            img.mkdir(parents=True)
            (img / "pic.jpg").write_bytes(b"jpg")

            index = native.file_index(work, account)
            self.assertIn("a.pdf", index)
            self.assertIn("doc.docx", index)
            self.assertNotIn("b.tmp", index)
            self.assertNotIn("c.dat", index)
            self.assertNotIn("thumb.thumb", index)
            self.assertNotIn("pic.jpg", index)

            # Within TTL the cached index is reused without re-walking.
            (month / "new.pdf").write_text("n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"WEFLOW_NATIVE_FILE_INDEX_TTL": "3600"}):
                cached = native.file_index(work, account)
            self.assertNotIn("new.pdf", cached)

            # Once TTL expires, a directory change invalidates the signature.
            with mock.patch.dict(os.environ, {"WEFLOW_NATIVE_FILE_INDEX_TTL": "0"}):
                refreshed = native.file_index(work, account)
            self.assertIn("new.pdf", refreshed)

    def test_stale_sticker_seed_is_redetected(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            account = root / "account"
            account.mkdir()
            (work / "_native_sticker_seed").write_text("old", encoding="utf-8")
            md5 = "a" * 32
            msgs = [{"kind": "sticker", "raw_content": f'<emoji md5="{md5}"/>'}]

            def fake_prepare(_dirs, _md5, key, _out):
                return (("/tmp/sticker.png", "image/png") if key == b"new"
                        else (None, None))

            with mock.patch.object(native, "sticker_cache_dirs", return_value=["cache"]), \
                    mock.patch.object(native, "any_sticker_file", return_value="sample"), \
                    mock.patch.object(native, "derive_sticker_key",
                                      side_effect=lambda seed, _wxid: seed.encode()), \
                    mock.patch.object(native, "find_sticker_seed", return_value="new"), \
                    mock.patch.object(native, "prepare_sticker", side_effect=fake_prepare):
                result = native.prepare_target_stickers(work, account, msgs)

            self.assertEqual(result, {md5: "/tmp/sticker.png"})
            self.assertEqual(
                (work / "_native_sticker_seed").read_text(encoding="utf-8"), "new")

    def test_cached_sticker_seed_probes_a_cached_message_sticker(self):
        """A message id absent from the sticker cache must not look "stale".

        The cached seed is verified against the first message md5 that
        `find_sticker_file` can actually locate; probing an uncached id used
        to log NATIVE_STICKER_SEED_STALE and rescan process memory (~1 s) on
        every export.
        """
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            work = root / "work"
            work.mkdir()
            account = root / "account"
            account.mkdir()
            (work / "_native_sticker_seed").write_text("cached", encoding="utf-8")
            uncached = "a" * 32
            cached = "b" * 32
            msgs = [
                {"kind": "sticker", "raw_content": f'<emoji md5="{uncached}"/>'},
                {"kind": "sticker", "raw_content": f'<emoji md5="{cached}"/>'},
            ]
            prepared = []

            def fake_find(_dirs, md5):
                return "cache/bb/" + md5 if md5 == cached else ""

            def fake_prepare(_dirs, md5, _key, _out):
                prepared.append(md5)
                return (f"/tmp/{md5}.png", "image/png") if md5 == cached else ("", "")

            with mock.patch.object(native, "sticker_cache_dirs", return_value=["cache"]), \
                    mock.patch.object(native, "any_sticker_file", return_value="cache/aa/" + uncached), \
                    mock.patch.object(native, "find_sticker_file", side_effect=fake_find), \
                    mock.patch.object(native, "derive_sticker_key",
                                      side_effect=lambda seed, _wxid: seed.encode()), \
                    mock.patch.object(native, "find_sticker_seed") as reseed, \
                    mock.patch.object(native, "prepare_sticker", side_effect=fake_prepare):
                result = native.prepare_target_stickers(work, account, msgs)

            reseed.assert_not_called()
            self.assertEqual(result, {cached: f"/tmp/{cached}.png"})
            # The probe is the cached message id, not the uncached first one.
            self.assertEqual(prepared[0], cached)
            self.assertEqual((work / "_native_sticker_seed").read_text(encoding="utf-8"),
                             "cached")


if __name__ == "__main__":
    unittest.main()
