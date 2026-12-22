# -*- coding: utf-8 -*-
"""媒体处理：图片 V2 解密 / WxAM→JPG / 语音 SILK→WAV

优化点：
  1. 增量：已存在且源文件未变化的产物直接跳过
  2. 分块进程池：绕开 GIL，减少任务分发开销
  3. WxAM 优先用 PyAV 进程内解码，失败回退 ffmpeg
  4. 图片与语音并发执行，HEVC 在图片完成后接续
"""
import glob
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import struct
from . import proc
import tempfile
import threading
import wave
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from datetime import datetime


def resolve_ffmpeg(ffmpeg='ffmpeg') -> str:
    """返回可执行的 ffmpeg 路径（支持绝对路径或 PATH，回退到 imageio-ffmpeg 内置二进制）"""
    if ffmpeg and os.path.isfile(ffmpeg):
        return ffmpeg
    found = shutil.which(ffmpeg or 'ffmpeg')
    if found:
        return found
    try:
        import imageio_ffmpeg
        exe = imageio_ffmpeg.get_ffmpeg_exe()
        if exe and os.path.isfile(exe):
            return exe
    except Exception:
        pass
    return ''


def file_md5(path: str, chunk: int = 8 * 1024 * 1024) -> str:
    """分块计算文件 MD5，避免大视频整文件读入内存"""
    h = hashlib.md5()
    with open(path, 'rb') as f:
        for block in iter(lambda: f.read(chunk), b''):
            h.update(block)
    return h.hexdigest()


def ffmpeg_status(ffmpeg='ffmpeg') -> dict:
    """FFmpeg/ffprobe 可用性，供界面提示"""
    path = resolve_ffmpeg(ffmpeg)
    probe = ''
    if path:
        candidate = os.path.join(os.path.dirname(path), 'ffprobe.exe')
        if os.path.isfile(candidate):
            probe = candidate
    probe = probe or shutil.which('ffprobe') or ''
    return {'available': bool(path), 'ffmpeg': path or ffmpeg,
            'ffprobe': probe}

from Crypto.Cipher import AES
from Crypto.Util import Padding

MAGIC_V2 = b'\x07\x08V2\x08\x07'
IMAGE_EXTS = ('.jpg', '.png', '.webp', '.gif')
CHUNK_FILES = 500
# Below this many pending images, decrypt in-process instead of paying the
# ProcessPoolExecutor start-up cost on Windows.
INPROCESS_IMAGE_LIMIT = 24


# ---------------------------------------------------------------- 工具
def _detect(data):
    if data[:3] == b'\xff\xd8\xff':
        return '.jpg'
    if data[:4] == bytes([0x89, 0x50, 0x4E, 0x47]):
        return '.png'
    if data[:4] == b'RIFF':
        return '.webp'
    if data[:4] == b'wxgf':
        return '.hevc'
    if data[:3] == b'GIF':
        return '.gif'
    return '.bin'


def default_workers():
    cpu = os.cpu_count() or 4
    return max(2, min(8, cpu - 1))


def _chunks(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


def _existing_outputs(outdir):
    """stem -> path，用于增量判断"""
    out = {}
    try:
        for name in os.listdir(outdir):
            stem, ext = os.path.splitext(name)
            if ext.lower() in IMAGE_EXTS:
                out.setdefault(stem, os.path.join(outdir, name))
    except OSError:
        pass
    return out


# ---------------------------------------------------------------- 图片密钥
def image_key_candidates(wxid, codes):
    out = []
    for code in codes:
        aes_key = hashlib.md5((code + wxid).encode()).hexdigest()[:16].encode()
        out.append((code, aes_key, int(code) & 0xFF))
    return out


def derive_image_key(attach_dir, wxid, codes, candidates=None):
    """Derive the V2 image key from one sample .dat file.

    `candidates` lets callers hand over .dat files they already plan to
    decrypt, so the common path needs no directory walk at all. Only when
    none of them is a V2 container does it fall back to the recursive glob.
    """
    sample = None

    def probe(path):
        try:
            with open(path, 'rb') as fh:
                head = fh.read(31)
        except OSError:
            return None
        return head[15:31] if head[:6] == MAGIC_V2 else None

    for path in candidates or ():
        sample = probe(path)
        if sample:
            break
    if not sample:
        for f in glob.glob(os.path.join(attach_dir, '*', '*', 'Img', '*.dat')):
            sample = probe(f)
            if sample:
                break
    if not sample:
        return None
    for code, aes_key, xor_key in image_key_candidates(wxid, codes):
        try:
            plain = AES.new(aes_key, AES.MODE_ECB).decrypt(sample)
            if _detect(plain) in IMAGE_EXTS or plain[:4] == b'wxgf':
                return code, aes_key.decode(), xor_key
        except Exception:
            continue
    return None


def decode_dat(path, aes_key_hex, xor_key, cipher=None):
    with open(path, 'rb') as f:
        data = f.read()
    if data[:6] == MAGIC_V2:
        aes_size, xor_size = struct.unpack_from('<LL', data, 6)
        aligned = (aes_size // 16 + 1) * 16
        if 15 + aligned > len(data):
            aligned = aes_size + (-aes_size % 16)
        enc = data[15:15 + aligned]
        c = cipher or AES.new(aes_key_hex.encode(), AES.MODE_ECB)
        dec = c.decrypt(enc)
        try:
            dec = Padding.unpad(dec, AES.block_size)
        except ValueError:
            pass
        raw = data[15 + aligned:len(data) - xor_size]
        tail = data[len(data) - xor_size:]
        return dec + raw + bytes(b ^ xor_key for b in tail)
    return bytes(b ^ xor_key for b in data)


# ---------------------------------------------------------------- 进程池 worker（必须顶层）
def _image_batch_worker(args):
    batch, aes_key_hex, xor_key = args
    cipher = AES.new(aes_key_hex.encode(), AES.MODE_ECB)
    ok = fail = 0
    formats = {}
    for src, outdir in batch:
        try:
            plain = decode_dat(src, aes_key_hex, xor_key, cipher)
            ext = _detect(plain)
            os.makedirs(outdir, exist_ok=True)
            dst = os.path.join(outdir, os.path.splitext(os.path.basename(src))[0] + ext)
            with open(dst, 'wb') as f:
                f.write(plain)
            ok += 1
            formats[ext] = formats.get(ext, 0) + 1
        except Exception:
            fail += 1
    return ok, fail, formats


def _wxam_batch_worker(batch, ffmpeg='ffmpeg'):
    """batch: [(hevc_path, jpg_path)]，优先 PyAV，失败回退 ffmpeg"""
    try:
        import av
        use_av = True
    except Exception:
        av = None
        use_av = False
    ok = fail = 0
    for src, dst in batch:
        done = False
        try:
            with open(src, 'rb') as f:
                data = f.read()
            pos = data.find(b'\x00\x00\x00\x01')
            if pos >= 0 and use_av:
                container = av.open(io.BytesIO(data[pos:]), format='hevc')
                frame = next(container.decode(video=0))
                img = frame.to_image()
                img.save(dst, 'JPEG', quality=92)
                container.close()
                done = True
        except Exception:
            done = False
        if not done:
            try:
                with open(src, 'rb') as f:
                    data = f.read()
                pos = data.find(b'\x00\x00\x00\x01')
                if pos < 0:
                    fail += 1
                    continue
                fd, tmp = tempfile.mkstemp(suffix='.hevc')
                os.close(fd)
                with open(tmp, 'wb') as f:
                    f.write(data[pos:])
                r = proc.run(
                    [ffmpeg, '-y', '-v', 'error', '-f', 'hevc', '-i', tmp,
                     '-frames:v', '1', '-q:v', '2', dst],
                    capture_output=True, timeout=60)
                os.remove(tmp)
                done = r.returncode == 0 and os.path.exists(dst) and os.path.getsize(dst) > 0
            except Exception:
                done = False
        if done:
            ok += 1
        else:
            fail += 1
            if os.path.exists(dst):
                try:
                    os.remove(dst)
                except OSError:
                    pass
    return ok, fail


def _voice_batch_worker(batch):
    """batch: [(out_path, silk_bytes)]"""
    import pilk
    tmpdir = tempfile.mkdtemp(prefix='silk_')
    silk_p = os.path.join(tmpdir, 'a.silk')
    pcm_p = os.path.join(tmpdir, 'a.pcm')
    ok = fail = 0
    for out_path, blob in batch:
        try:
            silk = blob[1:] if blob[:1] == b'\x02' else blob
            if not silk.startswith(b'#!SILK_V3'):
                fail += 1
                continue
            with open(silk_p, 'wb') as f:
                f.write(silk)
            pilk.decode(silk_p, pcm_p, 24000)
            pcm = open(pcm_p, 'rb').read()
            if not pcm:
                fail += 1
                continue
            os.makedirs(os.path.dirname(out_path), exist_ok=True)
            with wave.open(out_path, 'wb') as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(24000)
                w.writeframes(pcm)
            ok += 1
        except Exception:
            fail += 1
    shutil.rmtree(tmpdir, ignore_errors=True)
    return ok, fail


# ---------------------------------------------------------------- 各阶段
def _md5_base(stem):
    return stem[:-2] if stem[-2:].lower() in ('_h', '_t') else stem


def _list_image_dirs(attach_dir, months=None):
    """List (dirpath, rel) for attach `Img` dirs, optionally limited to months.

    WeChat 4.2 layout is fixed: <top>/<YYYY-MM>/Img/*.dat. scandir over that
    shape is far cheaper than os.walk over tens of thousands of dirs, and a
    month filter only stats the month dirs that can contain the target files.
    Unknown layouts fall back to a full os.walk (unfiltered, to stay correct).
    """
    wanted = set(months) if months is not None else None
    out = []

    def structured(want):
        found = []
        try:
            tops = list(os.scandir(attach_dir))
        except OSError:
            return found
        for top in tops:
            if not top.is_dir():
                continue
            try:
                entries = list(os.scandir(top.path))
            except OSError:
                continue
            for mon in entries:
                if not mon.is_dir():
                    continue
                if want is not None and mon.name not in want:
                    continue
                img = os.path.join(mon.path, 'Img')
                if not os.path.isdir(img):
                    continue
                found.append((img, os.path.relpath(img, attach_dir)))
        return found

    out = structured(wanted)
    if out:
        return out
    if wanted is not None and structured(None):
        # Standard layout exists; these months simply have no Img dirs.
        return out
    for dirpath, _dirs, _names in os.walk(attach_dir):
        if os.path.basename(dirpath) == 'Img':
            out.append((dirpath, os.path.relpath(dirpath, attach_dir)))
    return out


def _scan_image_dirs(dirs, out_dir, only):
    pending, skipped = [], 0
    for dirpath, rel in dirs:
        outdir = os.path.join(out_dir, rel)
        existing = _existing_outputs(outdir)
        try:
            names = os.listdir(dirpath)
        except OSError:
            continue
        for n in names:
            if not n.endswith('.dat'):
                continue
            stem = os.path.splitext(n)[0]
            if only is not None and _md5_base(stem).lower() not in only:
                continue
            src = os.path.join(dirpath, n)
            out = existing.get(stem)
            if out and os.path.getmtime(out) >= os.path.getmtime(src):
                skipped += 1
                continue
            pending.append((src, outdir))
    return pending, skipped


def _plan_images(attach_dir, out_dir, only_md5s=None, months=None,
                 any_month_md5s=None):
    """Plan image decryption.

    only_md5s: md5s to decrypt (None = everything).
    months: limit the scan to attach `<YYYY-MM>` dirs; None = all months.
    any_month_md5s: md5s scanned across every month regardless of `months`
        (forwarded chat records carry images from unrelated dates).
    """
    only = {m.lower() for m in only_md5s} if only_md5s is not None else None
    if only is None:
        return _scan_image_dirs(_list_image_dirs(attach_dir, months), out_dir, None)
    any_month = {m.lower() for m in any_month_md5s} if any_month_md5s else set()
    any_month &= only
    if months is None or not any_month:
        return _scan_image_dirs(_list_image_dirs(attach_dir, months), out_dir, only)
    # Month-scoped pass first; forwarded-record md5s are then looked up in
    # every month because their file date can differ from the message date.
    month_only = only - any_month
    pending, skipped = _scan_image_dirs(
        _list_image_dirs(attach_dir, months), out_dir, month_only)
    extra, extra_skipped = _scan_image_dirs(
        _list_image_dirs(attach_dir, None), out_dir, any_month)
    pending.extend(extra)
    skipped += extra_skipped
    return pending, skipped


def _plan_wxam(images_dir, only_md5s=None):
    only = {m.lower() for m in only_md5s} if only_md5s is not None else None
    pending, skipped = [], 0
    for dirpath, _dirs, names in os.walk(images_dir):
        for n in names:
            if not n.lower().endswith('.hevc'):
                continue
            stem = os.path.splitext(n)[0]
            if only is not None and _md5_base(stem).lower() not in only:
                continue
            src = os.path.join(dirpath, n)
            dst = os.path.splitext(src)[0] + '.jpg'
            if os.path.exists(dst) and os.path.getmtime(dst) >= os.path.getmtime(src):
                skipped += 1
                continue
            pending.append((src, dst))
    return pending, skipped


KNOWN_ATTACH_DIRS = ('Img', 'Rec', 'History', 'Ann')


def _video_scan_roots(video_roots):
    """Yield (root, skip_dirs) pairs for video discovery.

    WeChat 4.2 stores videos either directly under msg/video/<YYYY-MM>/ or in
    msg/attach/<top>/<YYYY-MM>/Rec/... . The attach tree has tens of thousands
    of Img/History/Ann dirs that never contain videos, so for an attach root
    we only descend into Rec dirs via scandir (plus a pruned walk if any other
    sub-directory type shows up).
    """
    for root in video_roots or []:
        if not os.path.isdir(root):
            continue
        if os.path.basename(os.path.normpath(root)) != 'attach':
            yield root, ()
            continue
        rec_dirs = []
        standard_only = True
        try:
            tops = list(os.scandir(root))
        except OSError:
            tops = []
        for top in tops:
            if not top.is_dir():
                continue
            try:
                months = list(os.scandir(top.path))
            except OSError:
                continue
            for mon in months:
                if not mon.is_dir():
                    continue
                try:
                    subs = list(os.scandir(mon.path))
                except OSError:
                    continue
                for sub in subs:
                    if not sub.is_dir():
                        continue
                    if sub.name == 'Rec':
                        rec_dirs.append(sub.path)
                    elif sub.name not in KNOWN_ATTACH_DIRS:
                        standard_only = False
        for rec in rec_dirs:
            yield rec, ()
        if not standard_only:
            yield root, ('Img', 'Rec', 'History', 'Ann')


def build_video_index(video_roots, cache_path, progress=None):
    """为本地 mp4 建立「明文 md5 -> 路径」索引（持久化，按 mtime/size 增量）

    微信视频文件名是随机哈希，但消息 XML 的 md5 属性等于加密前文件的 MD5，
    因此需要计算本地文件 md5 才能完成映射。
    """
    cache = {}
    if cache_path and os.path.exists(cache_path):
        try:
            cache = json.load(open(cache_path, encoding='utf-8'))
        except Exception:
            cache = {}
    files = []
    for root, skip in _video_scan_roots(video_roots):
        for dirpath, dirs, names in os.walk(root):
            if skip:
                dirs[:] = [d for d in dirs if d not in skip]
            for n in names:
                if n.lower().endswith('.mp4'):
                    files.append(os.path.join(dirpath, n))
    index = {}
    for i, f in enumerate(files, 1):
        try:
            st = os.stat(f)
        except OSError:
            continue
        ent = cache.get(f)
        if ent and ent.get('mtime') == st.st_mtime and ent.get('size') == st.st_size:
            md5 = ent['md5']
        else:
            try:
                md5 = file_md5(f)
            except OSError:
                continue
            cache[f] = {'mtime': st.st_mtime, 'size': st.st_size, 'md5': md5}
        index[md5] = f
        if progress and i % 20 == 0:
            progress(int(i / len(files) * 100))
    if cache_path:
        try:
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            tmp = cache_path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump(cache, fh, ensure_ascii=False)
            os.replace(tmp, cache_path)
        except OSError:
            pass
    return index


def load_video_index(cache_path):
    """从缓存构建 md5 -> path（不重新计算）"""
    try:
        data = json.load(open(cache_path, encoding='utf-8'))
    except Exception:
        return {}
    return {v['md5']: k for k, v in data.items()
            if v.get('md5') and os.path.exists(k)}


def _probe_codec(ffmpeg, path):
    ffprobe = 'ffprobe'
    d = os.path.dirname(ffmpeg) if ffmpeg else ''
    if d and os.path.exists(os.path.join(d, 'ffprobe.exe')):
        ffprobe = os.path.join(d, 'ffprobe.exe')
    try:
        r = proc.run(
            [ffprobe, '-v', 'error', '-select_streams', 'v:0',
             '-show_entries', 'stream=codec_name', '-of', 'csv=p=0', path],
            capture_output=True, text=True, timeout=20)
        return (r.stdout or '').strip().lower()
    except Exception:
        return ''


def _transcode_one(src, dst, ffmpeg):
    tmp = dst + '.tmp.mp4'
    try:
        r = proc.run(
            [ffmpeg, '-y', '-v', 'error', '-i', src,
             '-c:v', 'libx264', '-preset', 'veryfast', '-crf', '23',
             '-pix_fmt', 'yuv420p',   # 10-bit HDR 源也要转成浏览器可播放的 8-bit
             '-c:a', 'aac', '-movflags', '+faststart', tmp],
            capture_output=True, timeout=600)
        if r.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, dst)
            return True
    except Exception:
        pass
    if os.path.exists(tmp):
        try:
            os.remove(tmp)
        except OSError:
            pass
    return False


def prepare_video_playback(video_index, cache_path, playback_dir, ffmpeg='ffmpeg',
                           workers=4, progress=None, only_md5s=None):
    """把 HEVC 视频转码为 H.264 缓存，保证浏览器/WebView 可播放

    only_md5s 非空时只处理指定视频（导出时按所选会话过滤）。
    codec 结果写回 video_index.json，避免每次重新探测。
    """
    os.makedirs(playback_dir, exist_ok=True)
    cache = {}
    if cache_path and os.path.exists(cache_path):
        try:
            cache = json.load(open(cache_path, encoding='utf-8'))
        except Exception:
            cache = {}
    by_md5 = {v['md5']: k for k, v in cache.items() if v.get('md5')}
    codecs = {v['md5']: v.get('codec', '') for v in cache.values() if v.get('md5')}

    hevc_tasks = []
    hevc = skipped = selected = probe_failed = 0
    for md5, src in video_index.items():
        if only_md5s is not None and md5 not in only_md5s:
            continue
        selected += 1
        codec = codecs.get(md5)
        if not codec:
            codec = _probe_codec(ffmpeg, src)
            codecs[md5] = codec
            p = by_md5.get(md5)
            if p in cache:
                cache[p]['codec'] = codec
        if not codec:
            probe_failed += 1  # ffprobe 缺失/失败，无法判断编码
            continue
        if codec != 'hevc':
            continue
        hevc += 1
        dst = os.path.join(playback_dir, md5 + '.mp4')
        try:
            if os.path.exists(dst) and os.path.getmtime(dst) >= os.path.getmtime(src):
                skipped += 1
                continue
        except OSError:
            pass
        hevc_tasks.append((src, dst))

    if cache_path:
        try:
            tmp = cache_path + '.tmp'
            with open(tmp, 'w', encoding='utf-8') as fh:
                json.dump(cache, fh, ensure_ascii=False)
            os.replace(tmp, cache_path)
        except OSError:
            pass

    ok = fail = 0
    if hevc_tasks:
        if progress:
            progress(0, f'视频转码 0/{len(hevc_tasks)}')
        with ThreadPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_transcode_one, s, d, ffmpeg) for s, d in hevc_tasks]
            for i, f in enumerate(futs, 1):
                if f.result():
                    ok += 1
                else:
                    fail += 1
                if progress:
                    progress(int(i / len(hevc_tasks) * 100),
                             f'视频转码 {i}/{len(hevc_tasks)}')
    return {'selected': selected, 'hevc': hevc, 'transcoded': ok,
            'skipped': skipped, 'failed': fail, 'probe_failed': probe_failed}


def _plan_voices(media_db, voices_dir, only_messages=None):
    """only_messages: {(chat_id, local_id)}，用于只转换所选会话的语音"""
    c = sqlite3.connect(media_db)
    names = {rid: u for rid, u in c.execute('select rowid, user_name from Name2Id')}
    rows = c.execute(
        'select chat_name_id, create_time, local_id, voice_data from VoiceInfo '
        'where voice_data is not null').fetchall()
    c.close()
    pending, skipped = [], 0
    for cid, ctime, lid, blob in rows:
        chat_id = names.get(cid, f'id_{cid}')
        if only_messages is not None and (chat_id, lid) not in only_messages:
            continue
        chat = re.sub(r'[\\/:*?"<>|]', '_', chat_id)[:80]
        dt = datetime.fromtimestamp(ctime).strftime('%Y%m%d_%H%M%S')
        out = os.path.join(voices_dir, chat, f'{dt}_{lid}.wav')
        if os.path.exists(out):
            skipped += 1
            continue
        pending.append((out, blob))
    return pending, skipped


def decrypt_images(pending, attach_dir, wxid, codes, workers=None, progress=None):
    """Decrypt explicit [(src, outdir)] image pairs.

    The key is derived from one of the pending files (no directory walk).
    Small batches run in-process: spawning a ProcessPoolExecutor costs
    ~0.15-0.3 s on Windows, which dominates a handful of images.
    """
    workers = workers or default_workers()
    progress = progress or (lambda p, m='': None)
    if not pending:
        return {'total': 0, 'ok': 0, 'skipped': 0, 'failed': 0, 'formats': {}}
    derived = derive_image_key(
        attach_dir, wxid, codes, candidates=[src for src, _ in pending])
    if not derived:
        raise RuntimeError('无法推导图片密钥（kvcomm code 未找到或版本不匹配）')
    _, aes_key, xor_key = derived
    ok = fail = 0
    formats = {}
    if len(pending) < INPROCESS_IMAGE_LIMIT:
        o, fa, fm = _image_batch_worker((pending, aes_key, xor_key))
        ok += o
        fail += fa
        for k, v in fm.items():
            formats[k] = formats.get(k, 0) + v
    else:
        tasks = [(c, aes_key, xor_key) for c in _chunks(pending, CHUNK_FILES)]
        with ProcessPoolExecutor(max_workers=workers) as ex:
            futs = [ex.submit(_image_batch_worker, t) for t in tasks]
            for i, f in enumerate(as_completed(futs), 1):
                o, fa, fm = f.result()
                ok += o
                fail += fa
                for k, v in fm.items():
                    formats[k] = formats.get(k, 0) + v
                progress(i / len(tasks), f'图片 {ok + fail}/{len(pending)}')
    return {'total': len(pending), 'ok': ok, 'skipped': 0, 'failed': fail,
            'formats': formats}


def prepare_images(attach_dir, images_dir, wxid, codes, workers=None,
                   only_md5s=None, progress=None, months=None,
                   any_month_md5s=None):
    """只解密指定 md5 的图片（None 表示全部）"""
    workers = workers or default_workers()
    progress = progress or (lambda p, m='': None)
    pending, skipped = _plan_images(attach_dir, images_dir, only_md5s, months,
                                    any_month_md5s)
    if not pending:
        # Nothing new to decrypt: skip key derivation (and its directory scan).
        progress(1, f'图片完成 0，跳过 {skipped}，失败 0')
        return {'total': skipped, 'ok': 0, 'skipped': skipped, 'failed': 0,
                'formats': {}}
    progress(0, f'图片待解密 {len(pending)}，已跳过 {skipped}')
    result = decrypt_images(pending, attach_dir, wxid, codes,
                            workers=workers, progress=progress)
    result['total'] = len(pending) + skipped
    result['skipped'] = skipped
    progress(1, f'图片完成 {result["ok"]}，跳过 {skipped}，失败 {result["failed"]}')
    return result


def prepare_wxam(images_dir, workers=None, only_md5s=None, progress=None,
                 ffmpeg='ffmpeg'):
    """只转换指定 md5 的 WxAM（.hevc）图片"""
    workers = workers or default_workers()
    progress = progress or (lambda p, m='': None)
    pending, skipped = _plan_wxam(images_dir, only_md5s)
    progress(0, f'WxAM 待转换 {len(pending)}，已跳过 {skipped}')
    ok = fail = 0
    if pending:
        if len(pending) < INPROCESS_IMAGE_LIMIT:
            ok, fail = _wxam_batch_worker(pending, ffmpeg)
        else:
            tasks = list(_chunks(pending, max(50, CHUNK_FILES // 4)))
            with ProcessPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(_wxam_batch_worker, t, ffmpeg) for t in tasks]
                for i, f in enumerate(as_completed(futs), 1):
                    o, fa = f.result()
                    ok += o
                    fail += fa
                    progress(i / len(tasks), f'WxAM {ok + fail}/{len(pending)}')
    progress(1, f'WxAM 完成 {ok}，跳过 {skipped}，失败 {fail}')
    return {'total': len(pending) + skipped, 'ok': ok,
            'skipped': skipped, 'failed': fail}


def prepare_voices(media_db, voices_dir, workers=None, only_messages=None,
                   progress=None):
    """只转换指定 (chat_id, local_id) 的语音"""
    workers = workers or default_workers()
    progress = progress or (lambda p, m='': None)
    if not os.path.exists(media_db):
        return {'error': '未找到 media_0.db'}
    pending, skipped = _plan_voices(media_db, voices_dir, only_messages)
    progress(0, f'语音待转换 {len(pending)}，已跳过 {skipped}')
    tasks = list(_chunks(pending, 100))
    ok = fail = 0
    if tasks:
        with ProcessPoolExecutor(max_workers=max(2, workers // 2)) as ex:
            futs = [ex.submit(_voice_batch_worker, t) for t in tasks]
            for i, f in enumerate(as_completed(futs), 1):
                o, fa = f.result()
                ok += o
                fail += fa
                progress(i / len(tasks), f'语音 {ok + fail}/{len(pending)}')
    progress(1, f'语音完成 {ok}，跳过 {skipped}，失败 {fail}')
    return {'total': len(pending) + skipped, 'ok': ok,
            'skipped': skipped, 'failed': fail}


# ---------------------------------------------------------------- 总编排
class _Progress:
    def __init__(self, cb, weights):
        self.cb = cb
        self.weights = {k: v for k, v in weights.items() if v > 0}
        total_w = sum(self.weights.values()) or 1
        self.weights = {k: v / total_w for k, v in self.weights.items()}
        self.frac = {k: 0.0 for k in self.weights}
        self.msg = {k: '' for k in self.weights}
        self.lock = threading.Lock()

    def report(self, stage, frac, message=''):
        with self.lock:
            self.frac[stage] = max(0.0, min(1.0, frac))
            if message:
                self.msg[stage] = message
            pct = sum(self.frac[k] * self.weights[k] for k in self.weights) * 100
            lines = [v for v in self.msg.values() if v]
        self.cb(int(pct), ' / '.join(lines))


def prepare_media(attach_dir, images_dir, voices_dir, media_db, wxid, codes,
                  workers=None, do_images=True, do_hevc=True,
                  do_voices=True, do_videos=True, video_roots=None,
                  video_cache='', progress=None):
    """并发执行媒体处理，返回统计"""
    workers = workers or default_workers()
    progress = progress or (lambda p, m='': None)

    stages = {}
    if do_images:
        stages['images'] = 55
        stages['hevc'] = 30 if do_hevc else 0
    if do_voices:
        stages['voices'] = 15 if do_images else 100
    if do_videos and video_roots:
        stages['videos'] = 10
    prog = _Progress(progress, stages or {'noop': 1})
    result = {}

    def run_images():
        attach = attach_dir
        derived = derive_image_key(attach, wxid, codes)
        if not derived:
            raise RuntimeError('无法推导图片密钥（kvcomm code 未找到或版本不匹配）')
        _, aes_key, xor_key = derived
        pending, skipped = _plan_images(attach, images_dir)
        prog.report('images', 0, f'图片待解密 {len(pending)}，已跳过 {skipped}')
        tasks = [(c, aes_key, xor_key) for c in _chunks(pending, CHUNK_FILES)]
        ok = fail = 0
        formats = {}
        if tasks:
            with ProcessPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(_image_batch_worker, t) for t in tasks]
                for i, f in enumerate(as_completed(futs), 1):
                    o, fa, fm = f.result()
                    ok += o
                    fail += fa
                    for k, v in fm.items():
                        formats[k] = formats.get(k, 0) + v
                    prog.report('images', i / len(tasks),
                                f'图片 {ok + fail}/{len(pending)}')
        prog.report('images', 1, f'图片完成 {ok}，跳过 {skipped}，失败 {fail}')
        result['images'] = {'total': len(pending) + skipped, 'ok': ok,
                            'skipped': skipped, 'failed': fail, 'formats': formats}

        if do_hevc:
            pending_h, skipped_h = _plan_wxam(images_dir)
            prog.report('hevc', 0, f'WxAM 待转换 {len(pending_h)}，已跳过 {skipped_h}')
            tasks_h = list(_chunks(pending_h, max(50, CHUNK_FILES // 4)))
            okh = failh = 0
            if tasks_h:
                with ProcessPoolExecutor(max_workers=workers) as ex:
                    futs = [ex.submit(_wxam_batch_worker, t) for t in tasks_h]
                    for i, f in enumerate(as_completed(futs), 1):
                        o, fa = f.result()
                        okh += o
                        failh += fa
                        prog.report('hevc', i / len(tasks_h),
                                    f'WxAM {okh + failh}/{len(pending_h)}')
            prog.report('hevc', 1, f'WxAM 完成 {okh}，跳过 {skipped_h}，失败 {failh}')
            result['hevc'] = {'total': len(pending_h) + skipped_h, 'ok': okh,
                              'skipped': skipped_h, 'failed': failh}

    def run_voices():
        if not os.path.exists(media_db):
            result['voices'] = {'error': '未找到 media_0.db'}
            prog.report('voices', 1, '未找到语音数据库')
            return
        pending, skipped = _plan_voices(media_db, voices_dir)
        prog.report('voices', 0, f'语音待转换 {len(pending)}，已跳过 {skipped}')
        tasks = list(_chunks(pending, 100))
        ok = fail = 0
        if tasks:
            with ProcessPoolExecutor(max_workers=max(2, workers // 2)) as ex:
                futs = [ex.submit(_voice_batch_worker, t) for t in tasks]
                for i, f in enumerate(as_completed(futs), 1):
                    o, fa = f.result()
                    ok += o
                    fail += fa
                    prog.report('voices', i / len(tasks), f'语音 {ok + fail}/{len(pending)}')
        prog.report('voices', 1, f'语音完成 {ok}，跳过 {skipped}，失败 {fail}')
        result['voices'] = {'total': len(pending) + skipped, 'ok': ok,
                            'skipped': skipped, 'failed': fail}

    def run_videos():
        if not video_roots:
            prog.report('videos', 1, '未发现视频目录')
            return
        prog.report('videos', 0, '正在建立视频索引...')
        idx = build_video_index(
            video_roots, video_cache,
            progress=lambda p: prog.report('videos', p / 100,
                                           f'视频索引 {p}%'))
        result['videos'] = {'total': len(idx)}
        prog.report('videos', 1,
                    f'视频索引完成，共 {len(idx)} 个（导出时按需转码）')

    with ThreadPoolExecutor(max_workers=3) as ex:
        futures = []
        if do_images:
            futures.append(ex.submit(run_images))
        if do_voices:
            futures.append(ex.submit(run_voices))
        if do_videos and video_roots:
            futures.append(ex.submit(run_videos))
        for f in futures:
            f.result()

    prog.report(next(iter(prog.weights)), 1, '媒体处理完成')
    return result
