#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Level 2 native backend for WeChat 4.2 (no weflow-cli).

This implements the small subset of the `weflow-cli` contract that the Node
orchestrator needs:

  check --json
  sessions --json [--limit N]
  contacts --json [--limit N]
  export <talker> json [--media] [--from/--to/--date] --output <dir> --limit N

It reads the already-decrypted 4.2 `work/` directory (created by
wechat42-sandbox.py) through the vendored ChatStore. It does not read WeChat's
source databases, does not send/forward/edit anything, and writes only to the
requested export directory (and the work cache).

The shim `native-weflow.mjs` exposes this as a weflow-cli-compatible command so
`wechat-export.mjs` can keep its existing code path. 4.1 remains on weflow-cli
for now.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from vendor.wechat42.export import ChatStore  # noqa: E402

# Heavy optional helpers (network, sticker crypto, image crypto) are resolved
# lazily on first use: `--version` / `check` / `sessions` / `contacts` and
# text-only exports should not pay their import cost on every process start.
# They stay module-level names so tests and callers can patch them.


def fetch_article(*args, **kwargs):
    from lib.net import fetch_article as impl
    return impl(*args, **kwargs)


def fetch_sticker(*args, **kwargs):
    from lib.net import fetch_sticker as impl
    return impl(*args, **kwargs)


def sticker_cache_dirs(*args, **kwargs):
    from lib.sticker import sticker_cache_dirs as impl
    return impl(*args, **kwargs)


def any_sticker_file(*args, **kwargs):
    from lib.sticker import any_sticker_file as impl
    return impl(*args, **kwargs)


def find_sticker_file(*args, **kwargs):
    from lib.sticker import find_sticker_file as impl
    return impl(*args, **kwargs)


def find_sticker_seed(*args, **kwargs):
    from lib.sticker import find_seed as impl
    return impl(*args, **kwargs)


def derive_sticker_key(*args, **kwargs):
    from lib.sticker import derive_key as impl
    return impl(*args, **kwargs)


def prepare_sticker(*args, **kwargs):
    from lib.sticker import prepare_sticker as impl
    return impl(*args, **kwargs)


def prepare_images(*args, **kwargs):
    from vendor.wechat42.media import prepare_images as impl
    return impl(*args, **kwargs)


def prepare_wxam(*args, **kwargs):
    from vendor.wechat42.media import prepare_wxam as impl
    return impl(*args, **kwargs)


def resolve_ffmpeg(*args, **kwargs):
    from vendor.wechat42.media import resolve_ffmpeg as impl
    return impl(*args, **kwargs)


def _v2_decode():
    from lib import v2_decode
    return v2_decode


def ensure_utf8():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def fail(message: str, code: str = "NATIVE_ERROR", exit_code: int = 1):
    print(json.dumps({"success": False, "code": code, "error": message},
                     ensure_ascii=False))
    return exit_code


def config_path() -> Path:
    explicit = os.environ.get("WEFLOW_NATIVE_CONFIG", "")
    if explicit:
        return Path(explicit)
    return Path.home() / ".wechat-export" / "wechat42.json"


def context():
    cfg_path = config_path()
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise SystemExit(f"无法读取 4.2 配置 {cfg_path}: {exc}")
    work = Path(os.environ.get("WEFLOW_NATIVE_WORK") or cfg.get("workDir") or "").resolve()
    account = Path(os.environ.get("WEFLOW_NATIVE_ACCOUNT") or cfg.get("accountRoot") or "").resolve()
    if not work or not work.is_dir():
        raise SystemExit(f"work/ 不存在: {work}")
    if not account or not account.is_dir():
        raise SystemExit(f"账号目录不存在: {account}")
    return cfg, work, account


def make_store(work: Path, account: Path):
    store = ChatStore(
        str(work),
        images_dir=str(work / "_images"),
        voices_dir=str(work / "_voices"),
        my_wxid="",
        video_roots=[str(account / "msg" / "video"), str(account / "msg" / "attach")],
        video_cache=str(work / "video_index.json"),
    )
    info = store.self_info()
    store.my_wxid = info.get("wxid") or ""
    return store


def export_boundary(store, talker: str, since, until):
    """Newest (create_time, local_id) in the window, independent of parsing.

    Deep audit uses this to pin the export time: messages that arrive after
    the export are newer than this cursor and must not be reported missing.
    """
    db, table = store.find_table(talker)
    if not table:
        return None
    conds, params = [], []
    if since:
        conds.append("create_time >= ?")
        params.append(int(datetime.strptime(since, "%Y-%m-%d").timestamp()))
    if until:
        conds.append("create_time <= ?")
        params.append(int(datetime.strptime(until, "%Y-%m-%d").timestamp()) + 86399)
    where = (" where " + " and ".join(conds)) if conds else ""
    try:
        conn = sqlite3.connect(db)
        try:
            row = conn.execute(
                f'select create_time, local_id from "{table}"{where} '
                'order by create_time desc, local_id desc limit 1', params).fetchone()
        finally:
            conn.close()
    except sqlite3.Error:
        return None
    if not row:
        return None
    return {"createTime": int(row[0]), "localId": int(row[1])}


def safe_name(value: str, fallback: str = "file") -> str:
    name = os.path.basename(str(value or "")).strip() or fallback
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(". ")
    return name[:180] or fallback


def message_type(item):
    kind = item.get("kind") or "text"
    return kind if kind else "text"


def record_media_path(store, record, files):
    """Resolve media embedded in a forwarded chat record to a local file."""
    kind = record.get("kind")
    if kind == "image":
        md5 = str(record.get("md5") or "").lower()
        if md5:
            return store.find_linked_image(md5) or ""
    elif kind == "video":
        md5 = str(record.get("md5") or "").lower()
        if md5:
            index = store.video_index()
            return index.get(md5) or index.get(md5.replace("_raw", "")) or ""
    elif kind == "file":
        title = str(record.get("title") or record.get("text") or "").strip()
        if title:
            return files.get(os.path.basename(title).lower(), "")
    return ""


def annotate_record_media(store, records, files):
    for record in records or []:
        if record.get("kind") not in ("image", "video", "file"):
            continue
        path = record_media_path(store, record, files)
        if path:
            record["media"] = path
            record["mediaStatus"] = "exported"
        else:
            record["mediaStatus"] = "missing"
            record["missingReason"] = "forward-media-not-local"
    return records


def to_weflow(item, store=None, files=None):
    parsed = item.get("content") or {}
    raw = item.get("raw_content") or ""
    records = parsed.get("records") or []
    if store is not None and records:
        records = annotate_record_media(store, records, files or {})
    return {
        "localId": item.get("local_id"),
        "serverId": item.get("server_id") or "",
        "localType": item.get("local_type"),
        "createTime": item.get("ts"),
        "isSend": 1 if item.get("is_send") else 0,
        "senderUsername": item.get("sender_wxid") or "",
        "sender": item.get("sender") or "",
        "content": raw,
        "rawContent": raw,
        "parsedContent": item.get("text") or "",
        "messageType": message_type(item),
        "mediaKind": item.get("kind") if item.get("kind") in ("image", "file") else "",
        "appUrl": parsed.get("url") or "",
        "appTitle": parsed.get("title") or "",
        "appDescription": parsed.get("des") or "",
        "quote": parsed.get("quote") or None,
        "reply": parsed.get("reply") or "",
        "records": records,
        "isNote": bool(parsed.get("is_note")),
        "amount": parsed.get("amount") or "",
        "lat": parsed.get("lat") or "",
        "lng": parsed.get("lng") or "",
        "cardUsername": parsed.get("username") or "",
    }


def message_months(msgs):
    """Local `YYYY-MM` months touched by these messages."""
    months = set()
    for item in msgs:
        ts = item.get("ts")
        if not ts:
            continue
        try:
            months.add(datetime.fromtimestamp(int(ts)).strftime("%Y-%m"))
        except (OverflowError, OSError, ValueError):
            continue
    return months


_XML_MD5_RE = re.compile(r'(?<![A-Za-z0-9_])(?:full)?md5="([0-9a-fA-F]{32})"')
_IMAGE_STEM_RE = re.compile(r"^[0-9a-fA-F]{32}$")


def _image_base_stem(stem: str) -> str:
    return stem[:-2] if stem[-2:].lower() in ("_h", "_t") else stem


def _dir_names(path: Path, cache: dict):
    """Lower-cased basename -> actual name for one directory (cached)."""
    key = str(path)
    names = cache.get(key)
    if names is None:
        try:
            names = {entry.name.lower(): entry.name for entry in os.scandir(path)
                     if entry.is_file()}
        except OSError:
            names = {}
        cache[key] = names
    return names


def _image_in_dir(directory: Path, stem: str, listing: dict):
    """Locate `<stem>[_h|_t].dat` in one Img dir; '' when absent."""
    names = _dir_names(directory, listing)
    if not names:
        return ""
    for suffix in ("", "_h", "_t"):
        name = names.get(stem + suffix + ".dat")
        if name:
            return str(directory / name)
    return ""


def _hardlink_image_path(store, md5: str, attach: Path, prefer: str = "",
                         dirs=None, exists_cache=None) -> str:
    """Resolve an image hardlink row to an existing attach .dat file.

    A hardlink md5 can point at several cached stems (e.g. `_h` thumbnails
    of different messages); rows whose base stem equals `prefer` (the
    message's own cache stem) win.
    """
    rows = store.hardlink_rows(md5, "image")
    if not rows:
        return ""
    dirs = dirs if dirs is not None else store.hardlink_dirs()
    exists_cache = exists_cache if exists_cache is not None else {}
    fallback = ""
    for name, d1, d2 in rows:
        if not name or not name.lower().endswith(".dat"):
            continue
        top = dirs.get(d1) or ""
        month = dirs.get(d2) or ""
        if not top or not month:
            continue
        path = str(attach / top / month / "Img" / name)
        ok = exists_cache.get(path)
        if ok is None:
            ok = os.path.isfile(path)
            exists_cache[path] = ok
        if not ok:
            continue
        if prefer and _image_base_stem(os.path.splitext(name)[0]).lower() == prefer:
            return path
        if not fallback:
            fallback = path
    return fallback


def _prepare_direct_images(store, work: Path, account: Path, talker: str, msgs):
    """Plan direct image decryptions for the target.

    Plain image messages carry the cache stem (`image_md5`); their file is
    `attach/<md5(talker)>/<YYYY-MM or any month>/Img/<stem>[_h|_t].dat`.
    Images inside forwarded chat records use the message md5, mapped through
    hardlink.db. Both paths are direct (no attach tree scan, no image key
    derivation when nothing is pending) and only unresolved md5s fall back
    to the generic `prepare_images` scan.

    Returns (md5s_all, pending, unresolved, aliases): md5s_all for WXAM
    conversion, pending [(src_dat, work/_images/<rel>)], unresolved md5s and
    image_md5 -> file base stem.
    """
    attach = account / "msg" / "attach"
    images_dir = work / "_images"
    listing = {}
    top_months = {}

    def months_for(top_hash: str):
        months = top_months.get(top_hash)
        if months is None:
            try:
                months = sorted((entry.name for entry in os.scandir(attach / top_hash)
                                 if entry.is_dir()), reverse=True)
            except OSError:
                months = []
            top_months[top_hash] = months
        return months

    def fresh_output(src: str, outdir: str, stem: str) -> bool:
        """Same freshness rule as _plan_images: an existing output wins."""
        try:
            src_mtime = os.path.getmtime(src)
        except OSError:
            return False
        base = stem
        for suffix in ("", "_h", "_t"):
            for ext in (".jpg", ".png", ".webp", ".gif"):
                out = os.path.join(outdir, base + suffix + ext)
                try:
                    if os.path.getmtime(out) >= src_mtime:
                        return True
                except OSError:
                    continue
        return False

    image_msgs = []
    for item in msgs:
        if item.get("kind") == "image":
            image_msgs.append(("plain", item))
        for record in (item.get("content") or {}).get("records") or []:
            if record.get("kind") == "image":
                image_msgs.append(("record", record))
    if not image_msgs:
        return set(), [], set(), {}

    top_hash = hashlib.md5(talker.encode("utf-8")).hexdigest()
    top_dir = attach / top_hash
    hard_md5s = set()
    for kind, item in image_msgs:
        if kind == "record":
            md5 = str(item.get("md5") or item.get("thumb_md5") or "").lower()
            if md5:
                hard_md5s.add(md5)
        else:
            raw = str(item.get("raw_content") or "")
            if "md5=" in raw:
                match = _XML_MD5_RE.search(raw)
                if match:
                    hard_md5s.add(match.group(1).lower())
    store.prefetch_hardlink(hard_md5s, "image")
    dirs = store.hardlink_dirs()

    md5s = set()
    unresolved = set()
    pending = []
    seen_src = set()
    aliases = {}

    def add_pending(src: str, stem: str):
        if src in seen_src:
            return
        seen_src.add(src)
        rel_dir = os.path.relpath(os.path.dirname(src), str(attach))
        outdir = str(images_dir / rel_dir) if rel_dir else str(images_dir)
        if fresh_output(src, outdir, stem):
            return
        pending.append((src, outdir))

    for kind, item in image_msgs:
        if kind == "record":
            md5 = str(item.get("md5") or item.get("thumb_md5") or "").lower()
            if not md5:
                continue
            md5s.add(md5)
            src = _hardlink_image_path(store, md5, attach, prefer=md5, dirs=dirs)
            if src:
                add_pending(src, _image_base_stem(os.path.splitext(os.path.basename(src))[0]))
            else:
                unresolved.add(md5)
            continue
        stem = str(item.get("image_md5") or "").lower()
        raw = str(item.get("raw_content") or "")
        xml_match = _XML_MD5_RE.search(raw) if "md5=" in raw else None
        xml_md5 = xml_match.group(1).lower() if xml_match else ""
        if not _IMAGE_STEM_RE.match(stem or ""):
            # No cache stem in packed_info_data: message md5 is the only key.
            stem = xml_md5
        if not stem:
            continue
        md5s.add(stem)
        ts = item.get("ts")
        month = ""
        if ts:
            try:
                month = datetime.fromtimestamp(int(ts)).strftime("%Y-%m")
            except (OverflowError, OSError, ValueError):
                month = ""
        src = ""
        if month:
            img_dir = top_dir / month / "Img"
            src = _image_in_dir(img_dir, stem, listing)
        if not src and xml_md5:
            src = _hardlink_image_path(store, xml_md5, attach, prefer=stem,
                                       dirs=dirs)
        if not src:
            # The file's month can differ from the message month; the talker's
            # own top dir is small (~30 months, a few hundred files each).
            for other in months_for(top_hash):
                if other == month:
                    continue
                src = _image_in_dir(top_dir / other / "Img", stem, listing)
                if src:
                    break
        if not src and xml_md5:
            src = _hardlink_image_path(store, xml_md5, attach, dirs=dirs)
        if src:
            base = _image_base_stem(os.path.splitext(os.path.basename(src))[0]).lower()
            if base != stem:
                aliases[stem] = base
            add_pending(src, base)
        else:
            unresolved.add(stem)
    return md5s, pending, unresolved, aliases


def prepare_target_images(store, work: Path, account: Path, msgs, talker: str = ""):
    """Decrypt only the image md5s referenced by these messages.

    Direct resolution handles the common case (plain image in the talker's
    top dir or an image hardlink row) and decrypts only what is missing.
    Unresolved plain-image md5s are handed to the month-scoped generic scan
    (non-standard layouts); forwarded-record images are not scanned across
    the whole attach tree because they are almost never stored locally.
    Returns image_md5 -> decrypted stem aliases for resolve_media.
    """
    attach = account / "msg" / "attach"
    if not attach.is_dir():
        return {}
    aliases = {}
    try:
        v2 = _v2_decode()
        wxid = store.self_info().get("wxid") or v2.clean_account_id(account.name)
        md5s, pending, unresolved, aliases = _prepare_direct_images(
            store, work, account, talker, msgs)
        if not md5s:
            return aliases
        if pending:
            decrypt_images = None
            try:
                from vendor.wechat42.media import decrypt_images as decrypt_images_impl
                decrypt_images = decrypt_images_impl
            except Exception:  # noqa: BLE001
                decrypt_images = None
            if decrypt_images is not None:
                decrypt_images(pending, str(attach), wxid, v2.find_codes())
            else:  # pragma: no cover - vendor module always ships decrypt_images
                prepare_images(str(attach), str(work / "_images"), wxid, v2.find_codes(),
                               only_md5s=md5s, months=message_months(msgs))
        if unresolved and prepare_images:
            # Only plain-image stems can live in a non-standard attach layout;
            # record md5s that hardlink.db did not link are genuinely absent.
            plain_stems = {
                str(item.get("image_md5") or "").lower()
                for item in msgs if item.get("kind") == "image"
            }
            fallback = {md5 for md5 in unresolved if md5 in plain_stems}
            if fallback:
                prepare_images(str(attach), str(work / "_images"), wxid, v2.find_codes(),
                               only_md5s=fallback, months=message_months(msgs))
        # `decrypt_images` writes WXGF/H.265 payloads as .hevc. Convert them to
        # JPEG so the normal image index can find and copy them.
        if prepare_wxam and pending:
            ffmpeg = resolve_ffmpeg() if resolve_ffmpeg else "ffmpeg"
            if ffmpeg:
                prepare_wxam(str(work / "_images"), only_md5s=md5s,
                             ffmpeg=ffmpeg)
            else:
                print("! [NATIVE_WXGF_DECODE_FAILED] 未找到 ffmpeg；WXGF/HEVC 图片将保留原始容器",
                      file=sys.stderr)
        store._image_index = None
    except Exception as exc:  # noqa: BLE001
        print(f"! [NATIVE_IMAGE_DECRYPT_FAILED] {exc}；图片将标记缺失", file=sys.stderr)
    return aliases


def prepare_target_voices(store, work: Path, target: str, msgs):
    """Decode the target's voice SILK rows to work/_voices."""
    if os.environ.get("WEFLOW_NATIVE_NO_VOICE") == "1":
        return
    voice_ids = {item.get("local_id") for item in msgs if item.get("kind") == "voice"}
    if not voice_ids:
        return
    try:
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "wechat42_media_map", HERE / "wechat42-media-map.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        module.prepare_voice_wavs(work, target, voice_ids)
    except Exception as exc:  # noqa: BLE001
        print(f"! [NATIVE_VOICE_DECODE_FAILED] {exc}；语音将标记缺失", file=sys.stderr)


def sticker_md5(item):
    raw = str(item.get("raw_content") or "")
    match = re.search(r'<emoji\b[^>]*md5="([0-9a-fA-F]{32})"', raw, re.IGNORECASE)
    if not match:
        match = re.search(r'\bmd5="([0-9a-fA-F]{32})"', raw)
    return match.group(1).lower() if match else ""


def prepare_target_stickers(work: Path, account: Path, msgs):
    """Decrypt cached custom stickers to work/_native_stickers."""
    if os.environ.get("WEFLOW_NATIVE_NO_STICKER") == "1":
        return {}
    ids = {sticker_md5(item) for item in msgs if item.get("kind") == "sticker"}
    ids.discard("")
    if not ids:
        return {}
    dirs = sticker_cache_dirs(str(account))
    sample = any_sticker_file(dirs)
    if not sample:
        return {}
    wxid = _v2_decode().clean_account_id(account.name)
    seed_file = work / "_native_sticker_seed"
    seed = ""
    seed_source = "cache"
    try:
        seed = seed_file.read_text(encoding="utf-8").strip()
    except OSError:
        pass
    if not seed:
        seed_source = "process"
        found = find_sticker_seed(wxid, sample)
        if found:
            seed = str(found)
            try:
                seed_file.write_text(seed, encoding="utf-8")
            except OSError:
                pass
    if not seed:
        print("! [NATIVE_STICKER_SEED_MISSING] 没有拿到表情解密 seed；表情将标记缺失。"
              "提示：保持微信运行后重试，或配置 emoticonSeed/--sticker-seed。", file=sys.stderr)
        return {}
    key = derive_sticker_key(seed, wxid)
    out_dir = work / "_native_stickers"
    if seed_source == "cache":
        # Verify the cached seed against a sticker that is actually present in
        # the cache. Probing an arbitrary message md5 used to fail whenever the
        # first message's sticker was not cached (or already decoded in
        # out_dir), logging a false "seed stale" and paying a ~1 s process
        # memory re-scan on every export.
        probe_id = next(
            (md5 for md5 in sorted(ids) if find_sticker_file(dirs, md5)), "")
        if probe_id:
            probe, _mime = prepare_sticker(dirs, probe_id, key, str(out_dir))
        else:
            probe, _mime = prepare_sticker(dirs, os.path.basename(str(sample)),
                                           key, str(out_dir))
        if not probe:
            print("! [NATIVE_STICKER_SEED_STALE] 缓存 seed 无法解密样本；重新探测",
                  file=sys.stderr)
            found = find_sticker_seed(wxid, sample)
            if not found:
                try:
                    seed_file.unlink()
                except OSError:
                    pass
                print("! [NATIVE_STICKER_SEED_MISSING] 旧 seed 失效且无法重新获取；"
                      "表情将标记缺失（保持微信运行或配置 emoticonSeed）", file=sys.stderr)
                return {}
            seed = str(found)
            key = derive_sticker_key(seed, wxid)
            try:
                seed_file.write_text(seed, encoding="utf-8")
            except OSError:
                pass
    result = {}
    for md5 in sorted(ids):
        path, _mime = prepare_sticker(dirs, md5, key, str(out_dir))
        if path:
            result[md5] = path
    return result



FILE_INDEX_SCHEMA = "wechat-export-file-index/v2"

# Folder names under `msg/attach/<top>/<YYYY-MM>/` that hold only decrypted
# images (`.dat`). The file index never accepts `.dat`, so those directories
# are skipped at the directory level (205k files on a real account).
_ATTACH_SKIP_DIRS = {"img", "image"}

# Root-relative basenames that are created by exports / caches, never by
# WeChat's message attachment store.
_IGNORED_BASENAMES = {"thumbs.db", "desktop.ini"}
_IGNORED_SUFFIXES = (".dat", ".mp4", ".thumb", ".db", ".db-wal", ".db-shm", ".tmp", ".part")


def _file_index_roots(account: Path):
    return [account / "msg" / "file", account / "msg" / "attach"]


def _attach_doc_dirs(attach: Path):
    """All attach dirs that can hold documents (recursive, skipping Img).

    Layout is `attach/<top>/<YYYY-MM>/{Img,Rec,History,Ann}`. `Rec` nests
    `<hash>/F/<n>/...` (and an `Img` dir with thumbnails). `Img` dirs hold
    only `.dat` images / thumbnails and are never listed.
    """
    out = []
    if not attach.is_dir():
        return out
    try:
        tops = list(os.scandir(attach))
    except OSError:
        return out
    for top in tops:
        if not top.is_dir():
            continue
        try:
            months = list(os.scandir(top.path))
        except OSError:
            continue
        for month in months:
            if not month.is_dir():
                continue
            try:
                kinds = list(os.scandir(month.path))
            except OSError:
                continue
            for kind in kinds:
                if kind.is_dir():
                    if kind.name.lower() in _ATTACH_SKIP_DIRS:
                        continue
                    out.append(kind.path)
                elif kind.is_file():
                    out.append(month.path)
    return out


def _walk_doc_dir(root):
    """Yield (dirpath, filenames) under a doc dir, skipping nested Img dirs."""
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            continue
        names = []
        for entry in entries:
            if entry.is_dir():
                if entry.name.lower() in _ATTACH_SKIP_DIRS:
                    continue
                stack.append(entry.path)
            elif entry.is_file():
                names.append(entry.name)
        yield current, names


def _file_index_signature(roots, tracked_dirs):
    """Cheap change detector: stat month dirs + tracked doc dirs only.

    Creating a file in `Rec/<hash>/F/1/` adds a new `<hash>` dir to `Rec`,
    which bumps `Rec`'s mtime; a new `History`/`Ann` file bumps that dir's
    mtime; a new month or top folder bumps the month/top mtime. So statting
    each month dir plus the doc dirs recorded at the last walk catches new
    documents without listing `Img` or descending into `Rec/<hash>/F/*`.
    """
    marks = []
    attach = None
    for root in roots:
        if root.name == "attach":
            attach = root
            break
    if attach is not None and attach.is_dir():
        try:
            tops = list(os.scandir(attach))
        except OSError:
            tops = []
        for top in tops:
            if not top.is_dir():
                continue
            try:
                for month in os.scandir(top.path):
                    if not month.is_dir():
                        continue
                    try:
                        marks.append([month.path, month.stat().st_mtime_ns])
                    except OSError:
                        continue
            except OSError:
                continue
    for path in tracked_dirs or []:
        try:
            marks.append([path, os.stat(path).st_mtime_ns])
        except OSError:
            # A removed dir shows up as a changed signature and forces a walk.
            marks.append([path, 0])
    marks.sort(key=lambda item: item[0])
    return [["attach", len(marks), hashlib.sha1(
        json.dumps(marks, ensure_ascii=False).encode("utf-8")).hexdigest()]]


def _file_tree_marker(root: Path):
    """Walk `msg/file` (15k files) -> (file count, xor of dir mtimes)."""
    files = 0
    marker = 0
    for dp, _dns, names in os.walk(root):
        files += len(names)
        try:
            marker ^= os.stat(dp).st_mtime_ns
        except OSError:
            pass
    return files, marker


def _walk_file_index(roots):
    """Return (index, attach_doc_dirs, file_roots_info)."""
    index = {}
    doc_dirs = []

    def add(dirpath, names):
        for name in names:
            low = name.lower()
            if low in _IGNORED_BASENAMES or low.endswith(_IGNORED_SUFFIXES):
                continue
            index.setdefault(low, os.path.join(dirpath, name))

    for root in roots:
        if not root.is_dir():
            continue
        if root.name == "attach":
            for doc_dir in _attach_doc_dirs(root):
                doc_dirs.append(doc_dir)
                for dirpath, names in _walk_doc_dir(doc_dir):
                    add(dirpath, names)
            continue
        for dirpath, _dirs, names in os.walk(root):
            add(dirpath, names)
    return index, doc_dirs


def file_index(work: Path, account: Path):
    """Map lower-case basename -> local path for `msg/file` + attach documents.

    Freshness has two layers:
      1. TTL (`WEFLOW_NATIVE_FILE_INDEX_TTL`, default 600 s): while the cache
         was checked within the TTL it is trusted as-is (no filesystem work).
      2. After the TTL a cheap directory signature (attach month/dirs mtimes
         + a `msg/file` marker) is compared; if unchanged the cache is kept
         and re-marked, otherwise a full walk runs.
    `WEFLOW_NATIVE_REFRESH_FILE_INDEX=1` forces a full rebuild.
    """
    cache = work / "_native_file_index.json"
    roots = _file_index_roots(account)
    root_names = [str(path) for path in roots]
    file_root = roots[0]
    try:
        ttl = max(0, int(os.environ.get("WEFLOW_NATIVE_FILE_INDEX_TTL", "600")))
    except ValueError:
        ttl = 600
    force = os.environ.get("WEFLOW_NATIVE_REFRESH_FILE_INDEX") == "1"
    now = time.time()
    if cache.is_file() and not force:
        try:
            payload = json.loads(cache.read_text(encoding="utf-8"))
            if (payload.get("schema") == FILE_INDEX_SCHEMA
                    and payload.get("roots") == root_names):
                checked = float(payload.get("checkedAt") or payload.get("builtAt") or 0)
                if ttl > 0 and now - checked <= ttl:
                    return payload.get("files") or {}
                file_meta = payload.get("fileRoot") or {}
                marker_ok = False
                if file_root.is_dir():
                    files, marker = _file_tree_marker(file_root)
                    marker_ok = (files == file_meta.get("files")
                                 and marker == file_meta.get("marker"))
                else:
                    marker_ok = file_meta.get("files", 0) == 0
                attach_sig = _file_index_signature(roots, payload.get("docDirs") or [])
                if marker_ok and payload.get("signature") == attach_sig:
                    payload["checkedAt"] = now
                    try:
                        cache.write_text(json.dumps(payload, ensure_ascii=False),
                                         encoding="utf-8")
                    except OSError:
                        pass
                    return payload.get("files") or {}
        except (OSError, ValueError, TypeError) as exc:
            print(f"! [NATIVE_FILE_INDEX_INVALID] 文件索引缓存不可读（{exc}）；已重建",
                  file=sys.stderr)
    index, doc_dirs = _walk_file_index(roots)
    if file_root.is_dir():
        files, marker = _file_tree_marker(file_root)
        file_meta = {"files": files, "marker": marker}
    else:
        file_meta = {"files": 0, "marker": 0}
    signature = _file_index_signature(roots, doc_dirs)
    try:
        cache.write_text(json.dumps({
            "schema": FILE_INDEX_SCHEMA,
            "builtAt": now,
            "checkedAt": now,
            "roots": root_names,
            "signature": signature,
            "fileRoot": file_meta,
            "docDirs": doc_dirs,
            "files": index,
        }, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    return index


def file_for(item, index):
    parsed = item.get("content") or {}
    title = str(parsed.get("title") or "").strip()
    if not title:
        text = str(item.get("text") or "")
        if text.startswith("[文件]"):
            title = text[4:].strip()
    if not title:
        return ""
    return index.get(os.path.basename(title).lower(), "")


def copy_asset(source: str, target_dir: Path, name: str):
    if not source or not os.path.isfile(source):
        return None
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / safe_name(name)
    if target.exists():
        stem, ext = os.path.splitext(target.name)
        target = target_dir / f"{stem}_{os.getpid()}{ext}"
    shutil.copy2(source, target)
    return target


def write_assets(store, msgs, output: Path, talker: str, account: Path, work: Path,
                 files=None):
    assets_name = f"{talker}_assets"
    assets = output / assets_name
    manifest = {
        "schema": "weflow-media-manifest/v2",
        "messages": {},
        "documents": {"written": 0, "copied": 0, "unavailable": 0},
    }
    if files is None:
        files = file_index(work, account)
    v2_codes = None
    wxid = _v2_decode().clean_account_id(account.name)
    images_dir = assets / "images"
    files_dir = assets / "files"
    videos_dir = assets / "videos"
    voices_dir = assets / "voice"
    stickers_dir = assets / "stickers"
    articles_dir = assets / "articles"
    stickers = prepare_target_stickers(work, account, msgs)
    for item in msgs:
        key = f'{item.get("local_id")}:{item.get("ts")}'
        kind = item.get("kind")
        if kind == "image":
            source = item.get("media") or ""
            if not source:
                md5 = str(item.get("image_md5") or "")
                stem = store.hardlink_stem(md5, "image") or md5
                source = store._find_image(stem) or ""  # noqa: SLF001
            target = copy_asset(source, images_dir,
                                f'img_{item.get("local_id")}.{os.path.splitext(source)[1].lstrip(".") or "jpg"}')
            if target:
                manifest["messages"][key] = {
                    "path": f"{assets_name}/images/{target.name}",
                    "kind": "image",
                }
        elif kind == "file":
            source = file_for(item, files)
            title = (item.get("content") or {}).get("title") or item.get("text") or "file"
            target = copy_asset(source, files_dir, title)
            if target:
                manifest["messages"][key] = {
                    "path": f"{assets_name}/files/{target.name}",
                    "kind": "file",
                    "name": target.name,
                    "bytes": target.stat().st_size,
                }
                manifest["documents"]["written"] += 1
        elif kind == "video":
            source = item.get("media") or ""
            md5 = item.get("video_md5") or ""
            if source:
                v2 = _v2_decode()
                try:
                    with open(source, "rb") as handle:
                        is_v2 = handle.read(6) == v2.MAGIC
                except OSError:
                    is_v2 = False
                if is_v2:
                    if v2_codes is None:
                        v2_codes = v2.find_codes()
                    decoded = v2.decode_v2_file(
                        source, str(work / "_videos_v2"), wxid, v2_codes)
                    if decoded:
                        source = decoded
                    else:
                        print("! [NATIVE_V2_VIDEO_DECODE_FAILED] 视频是 V2 加密且无法解码；"
                              "将复制原始字节", file=sys.stderr)
            ext = os.path.splitext(source)[1] or ".mp4"
            target = copy_asset(source, videos_dir,
                                f'video_{item.get("local_id")}_{md5[:12]}{ext}')
            if target:
                entry = {
                    "path": f"{assets_name}/videos/{target.name}",
                    "kind": "video",
                    "name": target.name,
                    "bytes": target.stat().st_size,
                    "md5": md5,
                }
                poster = item.get("poster") or ""
                poster_name = (f'poster_{item.get("local_id")}_{md5[:8]}'
                               f'{os.path.splitext(poster)[1] or ".jpg"}')
                poster_target = copy_asset(poster, images_dir, poster_name)
                if poster_target:
                    entry["poster"] = f"{assets_name}/images/{poster_target.name}"
                manifest["messages"][key] = entry
        elif kind in ("link", "text"):
            if os.environ.get("WEFLOW_NATIVE_FETCH_ARTICLES") != "1":
                continue
            parsed = item.get("content") or {}
            raw = str(item.get("raw_content") or "")
            url = str(parsed.get("url") or "")
            if not url:
                match = re.search(r'https?://mp\.weixin\.qq\.com/[^\s<>"\']+', raw)
                url = match.group(0).rstrip(").,;，。；）") if match else ""
            if "mp.weixin.qq.com" not in url:
                continue
            try:
                page, title, text = fetch_article(url)
            except Exception as exc:  # noqa: BLE001
                print(f"! [NATIVE_ARTICLE_FETCH_FAILED] {exc}", file=sys.stderr)
                continue
            if not text:
                print("! [NATIVE_ARTICLE_EMPTY] 文章抓取成功但未提取到正文",
                      file=sys.stderr)
            digest = hashlib.sha1(url.encode("utf-8")).hexdigest()[:16]
            articles_dir.mkdir(parents=True, exist_ok=True)
            html_path = articles_dir / f"{digest}.html"
            txt_path = articles_dir / f"{digest}.txt"
            html_path.write_text(page, encoding="utf-8", errors="replace")
            txt_path.write_text(text or "", encoding="utf-8")
            manifest["messages"][key] = {
                "path": f"{assets_name}/articles/{txt_path.name}",
                "html": f"{assets_name}/articles/{html_path.name}",
                "kind": "article",
                "title": title or str(parsed.get("title") or ""),
                "url": url,
                "bytes": txt_path.stat().st_size,
            }
        elif kind == "voice":
            if os.environ.get("WEFLOW_NATIVE_NO_VOICE") == "1":
                continue
            source = item.get("media") or ""
            target = copy_asset(source, voices_dir,
                                f'voice_{item.get("local_id")}_{item.get("ts")}.wav')
            if target:
                manifest["messages"][key] = {
                    "path": f"{assets_name}/voice/{target.name}",
                    "kind": "voice",
                    "bytes": target.stat().st_size,
                }
        elif kind == "sticker":
            if os.environ.get("WEFLOW_NATIVE_NO_STICKER") == "1":
                continue
            md5 = sticker_md5(item)
            source = stickers.get(md5, "")
            ext = os.path.splitext(source)[1] or ".png"
            target = copy_asset(source, stickers_dir, f"sticker_{md5}{ext}")
            if not target and os.environ.get("WEFLOW_NATIVE_DOWNLOAD_STICKERS") == "1":
                try:
                    data, ext = fetch_sticker(str(item.get("raw_content") or ""))
                except Exception as exc:  # noqa: BLE001
                    print(f"! [NATIVE_STICKER_DOWNLOAD_FAILED] {exc}", file=sys.stderr)
                    continue
                stickers_dir.mkdir(parents=True, exist_ok=True)
                stem = md5 or hashlib.sha1(data).hexdigest()[:12]
                target = stickers_dir / f"sticker_{stem}{ext}"
                target.write_bytes(data)
            if target:
                manifest["messages"][key] = {
                    "path": f"{assets_name}/stickers/{target.name}",
                    "kind": "sticker",
                    "sticker_md5": md5,
                    "bytes": target.stat().st_size,
                }
    (assets).mkdir(parents=True, exist_ok=True)
    (assets / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"assets": {"dir": assets_name, "items": len(manifest["messages"])}}


def check_payload(work: Path):
    deps = {}
    for name in ("zstandard", "cryptography"):
        try:
            __import__(name)
            deps[name] = True
        except Exception:
            deps[name] = False
    return {
        "success": True,
        "schema": "weflow-check/v1",
        "runtime": {
            "node": {"available": True, "version": ""},
            "python": {"available": True, "version": sys.version.split()[0]},
        },
        "dependencies": {"required": deps, "optional": {}},
        "configuration": {
            "initialized": (work / "message").is_dir(),
            "messageDatabase": (work / "message").is_dir(),
        },
        "wechatClient": {
            "running": True,
            "version": "4.2 (native)",
            "dataDirs": [str(account_from_work(work))] if account_from_work(work) else [],
            "compatibility": {"verdict": "native"},
        },
    }


def account_from_work(work: Path):
    try:
        cfg = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    root = os.environ.get("WEFLOW_NATIVE_ACCOUNT") or cfg.get("accountRoot") or ""
    return str(Path(root).resolve()) if root else ""


def cmd_check():
    _cfg, work, _account = context()
    print(json.dumps(check_payload(work), ensure_ascii=False))
    return 0


def session_rows(work: Path, account: Path, limit: int = 0):
    store = make_store(work, account)
    rows = []
    for item in store.sessions():
        rows.append({
            "username": item.get("username") or "",
            "displayName": item.get("name") or item.get("username") or "",
            "remark": "",
            "nickname": item.get("name") or "",
            "lastTimestamp": int(item.get("last_time") or 0),
            "unreadCount": 0,
            "summary": item.get("summary") or "",
        })
        if limit and len(rows) >= limit:
            break
    return rows


def contact_rows(work: Path, limit: int = 0):
    rows = []
    db = work / "contact" / "contact.db"
    if db.is_file():
        import sqlite3
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
            try:
                for username, remark, nick in conn.execute(
                        "select username, remark, nick_name from contact"):
                    rows.append({
                        "username": username or "",
                        "displayName": remark or nick or username or "",
                        "remark": remark or "",
                        "nickname": nick or "",
                        "alias": "",
                    })
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    if limit:
        rows = rows[:limit]
    return rows


def cmd_sessions(args):
    _cfg, work, account = context()
    limit = int(args.limit or 0)
    print(json.dumps({"success": True, "sessions": session_rows(work, account, limit)},
                     ensure_ascii=False))
    return 0


def cmd_contacts(args):
    _cfg, work, _account = context()
    limit = int(args.limit or 0)
    print(json.dumps({"success": True, "contacts": contact_rows(work, limit)},
                     ensure_ascii=False))
    return 0


def cmd_info(args):
    """check + sessions (+ contacts) in one process.

    Each native command pays ~0.4 s of Python startup + imports; a plain
    export used to spawn --version, check, sessions and contacts separately.
    One `info` call replaces all four.
    """
    _cfg, work, account = context()
    sessions_limit = int(args.sessions_limit or 0)
    payload = {
        "success": True,
        "version": "native-4.2",
        "check": check_payload(work),
        # sessions_limit <= 0 skips the session list (e.g. `--check` only needs
        # the environment payload and should not pay for the session scan).
        "sessions": session_rows(work, account, sessions_limit) if sessions_limit > 0 else [],
    }
    if args.with_contacts:
        payload["contacts"] = contact_rows(work, int(args.contacts_limit or 0))
    print(json.dumps(payload, ensure_ascii=False))
    return 0


def prepare_video_index(store, args):
    """Use the persisted video index unless it is missing or stale.

    `build_video_index` walks msg/video + attach and re-hashes new files; a
    `--media` export does not need that on every run. Refresh only when
    explicitly requested (`--refresh-video-index` / WEFLOW_NATIVE_REFRESH_VIDEO_INDEX)
    or when the cache is older than WEFLOW_NATIVE_VIDEO_INDEX_TTL seconds
    (default 600, same as the file index). `load_video_index` already drops
    entries whose files no longer exist.
    """
    force = (args.refresh_video_index
             or os.environ.get("WEFLOW_NATIVE_REFRESH_VIDEO_INDEX") == "1")
    if force:
        store.refresh_video_index()
        return
    cache = store.video_cache
    try:
        ttl = max(0, int(os.environ.get("WEFLOW_NATIVE_VIDEO_INDEX_TTL", "600")))
    except ValueError:
        ttl = 600
    stale = True
    if cache and os.path.exists(cache):
        try:
            stale = (time.time() - os.path.getmtime(cache)) > ttl
        except OSError:
            stale = True
    if stale:
        store.refresh_video_index()
    else:
        store.video_index()


def _needs_files(msgs):
    """The file index maps attachment basenames -> local docs; only pay for it
    when this export actually has file messages or forwarded records. Note
    forwarded *images/videos* also need it (annotate_record_media resolves
    them through `store`, which uses the image/video index, not this map)."""
    return any(
        item.get("kind") == "file"
        or any(rec.get("kind") == "file"
               for rec in (item.get("content") or {}).get("records") or [])
        for item in msgs
    )


def _export_one(store, work: Path, account: Path, talker: str, args, state):
    """Write one target's message JSON (+ assets) into args.output.

    `state` is shared across targets of `export-many`: the video index is
    refreshed once, the file index is built once on first use and the image
    index reset by a fresh image decrypt is only rebuilt when needed.
    Returns the per-target result dict (the same shape `cmd_export` prints).
    """
    since = args.date or args.since or None
    until = args.date or args.until or None
    limit = int(args.limit or 0) or None
    msgs = store.messages(talker, since=since, until=until, limit=limit)
    boundary = export_boundary(store, talker, since, until)
    if not msgs:
        return {"talker": talker, "success": False, "code": "NO_MESSAGES",
                "error": "未找到消息"}
    if args.media:
        prepare_target_voices(store, work, talker, msgs)
        image_aliases = prepare_target_images(store, work, account, msgs, talker)
        # Media paths on the already-parsed messages are empty on a cold cache
        # (images/voices were decrypted after messages() ran). Refresh them
        # in place instead of re-reading and re-parsing every row.
        store.resolve_media(msgs, talker, image_aliases=image_aliases)
    if _needs_files(msgs) and state.get("files") is None:
        state["files"] = file_index(work, account)
    files = state.get("files") or {}
    rows = [to_weflow(item, store=store, files=files) for item in msgs]
    output = Path(args.output).resolve()
    output.mkdir(parents=True, exist_ok=True)
    path = output / f"{talker}_messages.json"
    coverage = {
        "requestedLimit": int(args.limit or 0),
        "returned": len(rows),
        "mayHaveMore": bool(limit and len(rows) >= limit),
        "boundary": boundary,
    }
    path.write_text(json.dumps({
        "schema": "weflow-message/v1",
        "source": "native-backend",
        "generatedAt": "",
        "coverage": coverage,
        "messages": rows,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    result = {
        "success": True,
        "format": "json",
        "contract": "weflow-v1",
        "talker": talker,
        "path": str(path),
        "count": len(rows),
    }
    if args.media:
        result["media"] = write_assets(store, msgs, output, talker, account, work,
                                       files=files)
    return result


def cmd_export(args):
    _cfg, work, account = context()
    store = make_store(work, account)
    since = args.date or args.since or None
    until = args.date or args.until or None
    limit = int(args.limit or 0) or None
    if args.media or args.refresh_video_index:
        prepare_video_index(store, args)
    state = {"files": None}
    result = _export_one(store, work, account, args.talker, args, state)
    if not result.get("success"):
        print(json.dumps({k: v for k, v in result.items() if k != "talker"},
                         ensure_ascii=False))
        return 1
    # `export` keeps its original result shape (no `talker` key).
    result.pop("talker", None)
    print(json.dumps(result, ensure_ascii=False))
    return 0


def cmd_export_many(args):
    """Export several talkers in one process.

    Every target used to pay its own Python start-up, ChatStore creation,
    table_map/contacts/self_info reads, video index load and file index load
    (~1.0-1.5 s per extra target). One process keeps all of that warm and
    still writes each target's own `<talker>_messages.json` (and assets) into
    --output, so the caller's staging layout is unchanged.
    """
    _cfg, work, account = context()
    store = make_store(work, account)
    if args.media or args.refresh_video_index:
        prepare_video_index(store, args)
    state = {"files": None}
    results = []
    ok = True
    for talker in args.talkers:
        try:
            result = _export_one(store, work, account, talker, args, state)
        except Exception as exc:  # noqa: BLE001
            result = {"talker": talker, "success": False,
                      "code": "EXPORT_FAILED", "error": str(exc)}
        finally:
            # A fresh image decrypt in one target resets the store's image
            # index; drop it after every target so the next one rescans
            # work/_images lazily (and a failed target cannot leave a stale
            # index behind).
            store._image_index = None
        if not result.get("success"):
            ok = False
        results.append(result)
    payload = {"success": ok, "format": "json", "contract": "weflow-v1",
               "results": results}
    if not ok:
        payload["code"] = "EXPORT_MANY_PARTIAL"
        payload["error"] = "部分会话导出失败"
    print(json.dumps(payload, ensure_ascii=False))
    return 0 if ok else 1


def main():
    ensure_utf8()
    if len(sys.argv) >= 2 and sys.argv[1] in ("--version", "-v"):
        print("native-4.2")
        return 0
    argv = sys.argv[1:]
    if not argv:
        return fail("缺少命令")
    command = argv[0]
    if command == "check":
        return cmd_check()
    if command == "media":
        print(json.dumps({"success": True, "total": 0, "rows": []}, ensure_ascii=False))
        return 0
    if command == "sessions":
        ap = argparse.ArgumentParser()
        ap.add_argument("--limit", type=int, default=1000)
        ap.add_argument("--json", action="store_true")
        return cmd_sessions(ap.parse_args(argv[1:]))
    if command == "contacts":
        ap = argparse.ArgumentParser()
        ap.add_argument("--limit", type=int, default=5000)
        ap.add_argument("--json", action="store_true")
        return cmd_contacts(ap.parse_args(argv[1:]))
    if command == "info":
        ap = argparse.ArgumentParser()
        ap.add_argument("--sessions-limit", type=int, default=1000)
        ap.add_argument("--contacts-limit", type=int, default=5000)
        ap.add_argument("--with-contacts", action="store_true")
        ap.add_argument("--json", action="store_true")
        return cmd_info(ap.parse_args(argv[1:]))
    if command == "export":
        ap = argparse.ArgumentParser()
        ap.add_argument("talker")
        ap.add_argument("format", choices=("json",))
        ap.add_argument("--date")
        ap.add_argument("--from", dest="since")
        ap.add_argument("--to", dest="until")
        ap.add_argument("--limit", type=int, default=0)
        ap.add_argument("--output", required=True)
        ap.add_argument("--media", action="store_true")
        ap.add_argument("--refresh-video-index", action="store_true")
        ap.add_argument("--contract", default="weflow-v1")
        ap.add_argument("--non-interactive", action="store_true")
        ap.add_argument("--json", action="store_true")
        return cmd_export(ap.parse_args(argv[1:]))
    if command == "export-many":
        ap = argparse.ArgumentParser()
        ap.add_argument("talkers", nargs="+")
        ap.add_argument("--date")
        ap.add_argument("--from", dest="since")
        ap.add_argument("--to", dest="until")
        ap.add_argument("--limit", type=int, default=0)
        ap.add_argument("--output", required=True)
        ap.add_argument("--media", action="store_true")
        ap.add_argument("--refresh-video-index", action="store_true")
        ap.add_argument("--contract", default="weflow-v1")
        ap.add_argument("--non-interactive", action="store_true")
        ap.add_argument("--json", action="store_true")
        return cmd_export_many(ap.parse_args(argv[1:]))
    return fail(f"不支持的命令: {command}", "UNSUPPORTED_COMMAND")


if __name__ == "__main__":
    raise SystemExit(main())
