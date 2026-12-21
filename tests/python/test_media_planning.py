# -*- coding: utf-8 -*-
"""Tests for month-scoped image planning and narrowed video discovery."""
import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

from vendor.wechat42 import media  # noqa: E402


def load_native():
    spec = importlib.util.spec_from_file_location(
        "native_backend_media", SCRIPTS / "native-backend.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


native = load_native()


def make_dat(path: Path, payload: bytes = b"x"):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)


class ImagePlanningTest(unittest.TestCase):
    def make_attach(self, root: Path) -> Path:
        attach = root / "attach"
        make_dat(attach / "topA" / "2026-01" / "Img" / "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.dat")
        make_dat(attach / "topA" / "2026-02" / "Img" / "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.dat")
        make_dat(attach / "topB" / "2026-01" / "Img" / "cccccccccccccccccccccccccccccccc.dat")
        # date-suffixed variants `_h` / `_t` map to the same md5
        make_dat(attach / "topB" / "2026-02" / "Img" / "dddddddddddddddddddddddddddddddd_h.dat")
        (attach / "topA" / "2026-01" / "Rec").mkdir(parents=True)
        return attach

    def test_list_image_dirs_limits_months(self):
        with tempfile.TemporaryDirectory() as tmp:
            attach = self.make_attach(Path(tmp))
            rels = sorted(rel for _path, rel in media._list_image_dirs(attach, {"2026-01"}))
            self.assertEqual(rels, [
                os.path.join("topA", "2026-01", "Img"),
                os.path.join("topB", "2026-01", "Img"),
            ])
            all_rels = media._list_image_dirs(attach)
            self.assertEqual(len(all_rels), 4)
            missing = media._list_image_dirs(attach, {"2025-12"})
            self.assertEqual(missing, [])

    def test_plan_images_only_scans_months(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attach = self.make_attach(root)
            out = root / "out"
            # bbbb lives in 2026-02 and must not be found when only 2026-01 is scanned
            pending, skipped = media._plan_images(
                attach, out, only_md5s=["bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"], months={"2026-01"})
            self.assertEqual((pending, skipped), ([], 0))
            pending, _ = media._plan_images(
                attach, out, only_md5s=["bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"], months={"2026-02"})
            self.assertEqual([Path(src).name for src, _ in pending],
                             ["bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb.dat"])

    def test_any_month_md5s_falls_back_to_all_months(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attach = self.make_attach(root)
            out = root / "out"
            # dddd_h is in 2026-02; a forwarded record from 2026-01 must still find it
            pending, _ = media._plan_images(
                attach, out,
                only_md5s=["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "dddddddddddddddddddddddddddddddd"],
                months={"2026-01"},
                any_month_md5s=["dddddddddddddddddddddddddddddddd"])
            names = sorted(Path(src).name for src, _ in pending)
            self.assertEqual(names, [
                "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.dat",
                "dddddddddddddddddddddddddddddddd_h.dat",
            ])

    def test_any_month_md5s_outside_only_is_ignored(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attach = self.make_attach(root)
            out = root / "out"
            pending, _ = media._plan_images(
                attach, out, only_md5s=["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],
                months={"2026-01"},
                any_month_md5s=["dddddddddddddddddddddddddddddddd"])
            self.assertEqual([Path(src).name for src, _ in pending],
                             ["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.dat"])

    def test_existing_fresh_output_is_skipped(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attach = self.make_attach(root)
            out = root / "out" / "topA" / "2026-01" / "Img"
            out.mkdir(parents=True)
            src = attach / "topA" / "2026-01" / "Img" / "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.dat"
            decoded = out / "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.jpg"
            decoded.write_bytes(b"jpg")
            os.utime(decoded, (src.stat().st_atime + 10, src.stat().st_mtime + 10))
            pending, skipped = media._plan_images(
                attach, root / "out", only_md5s=["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"],
                months={"2026-01"})
            self.assertEqual((pending, skipped), ([], 1))

    def test_non_standard_layout_falls_back_to_walk(self):
        with tempfile.TemporaryDirectory() as tmp:
            attach = Path(tmp) / "attach"
            make_dat(attach / "odd" / "Img" / "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee.dat")
            rels = media._list_image_dirs(attach, {"2026-01"})
            self.assertEqual([rel for _path, rel in rels], [os.path.join("odd", "Img")])
            pending, _ = media._plan_images(
                attach, Path(tmp) / "out",
                only_md5s=["eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee"], months={"2026-01"})
            self.assertEqual(len(pending), 1)

    def test_prepare_images_skips_key_derivation_when_nothing_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attach = self.make_attach(root)
            out = root / "out" / "topA" / "2026-01" / "Img"
            out.mkdir(parents=True)
            src = attach / "topA" / "2026-01" / "Img" / "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.dat"
            decoded = out / "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa.jpg"
            decoded.write_bytes(b"jpg")
            os.utime(decoded, (src.stat().st_mtime + 10, src.stat().st_mtime + 10))
            with mock.patch.object(media, "derive_image_key",
                                   side_effect=AssertionError("must not derive")):
                result = media.prepare_images(
                    str(attach), str(root / "out"), "wxid", ["123"],
                    only_md5s=["aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"], months={"2026-01"})
            self.assertEqual(result["ok"], 0)
            self.assertEqual(result["skipped"], 1)
            self.assertEqual(result["failed"], 0)

    def test_derive_image_key_prefers_candidate_files(self):
        from Crypto.Cipher import AES
        from Crypto.Util import Padding
        import hashlib
        import struct

        code, wxid = "123", "wxid"
        aes_key = hashlib.md5(f"{code}{wxid}".encode()).hexdigest()[:16].encode()
        plain = b"\xff\xd8\xff\xe0" + b"\x00" * 28
        sealed = AES.new(aes_key, AES.MODE_ECB).encrypt(Padding.pad(plain[:24], 16))
        tail = bytes(b ^ (int(code) & 0xFF) for b in plain[-4:])
        v2 = (media.MAGIC_V2 + struct.pack("<LLx", 24, 4)
              + sealed + plain[24:-4] + tail)
        with tempfile.TemporaryDirectory() as tmp:
            attach = Path(tmp) / "attach"
            # Shallow layout: the fallback glob '*/*/Img/*.dat' cannot see this
            # file, so success proves the candidate list is probed first.
            candidate = attach / "topA" / "Img" / "f.dat"
            make_dat(candidate, v2)
            derived = media.derive_image_key(str(attach), wxid, [code], candidates=[str(candidate)])
            self.assertEqual(derived[0], code)
            self.assertEqual(derived[1], aes_key.decode())
            self.assertEqual(derived[2], int(code) & 0xFF)


class VideoScanTest(unittest.TestCase):
    def test_build_video_index_reads_only_rec_under_attach(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attach = root / "attach"
            rec = attach / "topA" / "2026-01" / "Rec" / "sub"
            rec.mkdir(parents=True)
            (rec / "v.mp4").write_bytes(b"video-1")
            # decoys: an mp4 next to Img must not be indexed under attach
            img = attach / "topA" / "2026-01" / "Img"
            img.mkdir(parents=True)
            (img / "decoy.mp4").write_bytes(b"decoy")
            cache = root / "work" / "video_index.json"
            with mock.patch.object(media, "file_md5", side_effect=lambda p: Path(p).stem):
                index = media.build_video_index([str(attach)], str(cache))
            self.assertEqual(list(index), ["v"])
            self.assertTrue(index["v"].endswith("v.mp4"))

    def test_build_video_index_keeps_unknown_attach_dirs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            attach = root / "attach"
            other = attach / "topA" / "2026-01" / "Other"
            other.mkdir(parents=True)
            (other / "x.mp4").write_bytes(b"video-2")
            cache = root / "video_index.json"
            with mock.patch.object(media, "file_md5", side_effect=lambda p: Path(p).stem):
                index = media.build_video_index([str(attach)], str(cache))
            self.assertIn("x", index)

    def test_video_index_cache_reuses_unchanged_files(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            video = root / "video" / "2026-01"
            video.mkdir(parents=True)
            (video / "a.mp4").write_bytes(b"aaa")
            cache = root / "index.json"
            calls = []
            with mock.patch.object(media, "file_md5",
                                   side_effect=lambda p: (calls.append(p), "md5-a")[1]):
                first = media.build_video_index([str(root / "video")], str(cache))
                second = media.build_video_index([str(root / "video")], str(cache))
            self.assertEqual(len(first), 1)
            self.assertEqual(first, second)
            self.assertEqual(len(calls), 1)


class NativeHelpersTest(unittest.TestCase):
    def test_message_months_uses_local_time(self):
        from datetime import datetime
        ts = int(datetime(2026, 3, 15, 12, 0).timestamp())
        months = native.message_months([
            {"ts": ts},
            {"ts": ts + 20 * 86400},
            {"ts": 0},
            {"ts": "bad"},
            {"no_ts": True},
        ])
        self.assertEqual(months, {"2026-03", "2026-04"})


if __name__ == "__main__":
    unittest.main()
