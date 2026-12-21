#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Search decrypted WeChat 4.2 databases for keywords.

Fast path: WeChat maintains `message/message_fts.db` (`message_fts_v4_*` FTS5
shards with `acontent` holding the searchable text of text / appmsg / location
/ card messages) and `name2id` (rowid -> username). A plain LIKE over those
shards scans ~450k rows in ~0.2 s, while the old approach parsed every message
of every session through `ChatStore.messages()` (~9 minutes for a full
library). This script therefore:

  1. matches the keyword against `message_fts_v4_*` (all indexed message types),
  2. supplements with a direct SQL scan of the non-indexed message types
     (system/other) across all `Msg_*` tables, and of every message in
     sessions that have no FTS rows at all (WeChat only indexes sessions that
     were opened/synced since the index was introduced),
  3. matches the keyword against session names / IDs from `SessionTable`.

The result keeps the `wechat42-search/v1` JSON shape. `--full` runs the
legacy `ChatStore.messages()` scan instead (slow; use only to verify coverage).

It never touches WeChat's original databases and never extracts keys.

Example:
  python scripts/wechat42-search.py --work-dir <decrypted-work> \
    --query 1684X --from 2026-08-17 --to 2026-11-17 --out search.json
"""
from __future__ import annotations

import argparse
import glob
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

# Base local_type values present in the FTS shards (measured on a full 4.2
# library): 1 text, 49 appmsg, 48 location, 42 card. Everything else must be
# scanned from the message tables.
FTS_BASE_TYPES = {1, 49, 48, 42}
# Media payloads carry no searchable text (their captions are in packed info or
# not indexed at all); skip them in the raw supplement to avoid decoding noise.
SKIP_BASE_TYPES = {3, 34, 43, 47}
MAX_SUPPLEMENT_ROWS = 2_000_000


def ensure_utf8():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def import_store(tool_dir: str = ""):
    if tool_dir:
        tool = Path(tool_dir).resolve()
        if (tool / "app" / "core" / "export.py").is_file():
            sys.path.insert(0, str(tool))
            from app.core.export import ChatStore  # noqa: E402
            return ChatStore
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from vendor.wechat42.export import ChatStore  # noqa: E402
    return ChatStore


def parse_day(text: str):
    if not text:
        return None
    return int(datetime.strptime(text, "%Y-%m-%d").timestamp())


def fmt_time(ts) -> str:
    try:
        ts = int(ts)
    except (TypeError, ValueError):
        return ""
    if ts <= 0:
        return ""
    return datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S")


def clean_text(text) -> str:
    if text is None:
        return ""
    if isinstance(text, (bytes, bytearray)):
        text = bytes(text).decode("utf-8", "replace")
    return str(text).replace("\x08", " ").strip()


_decompressor = None


def decompress(raw) -> str:
    """Decode a message_content value: plain UTF-8 or a zstd frame."""
    global _decompressor
    if raw is None:
        return ""
    if isinstance(raw, (bytes, bytearray)):
        data = bytes(raw)
        if data[:4] == b"\x28\xb5\x2f\xfd":
            try:
                if _decompressor is None:
                    import zstandard as zstd
                    _decompressor = zstd.ZstdDecompressor()
                return _decompressor.decompress(data).decode("utf-8", "replace")
            except Exception:
                return ""
        return data.decode("utf-8", "replace")
    return str(raw)


def read_name_maps(work: Path):
    """username -> display name (remark > nickname), plus self wxid."""
    contacts = {}
    my_wxid = ""
    cdb = work / "contact" / "contact.db"
    if cdb.is_file():
        try:
            conn = sqlite3.connect(f"file:{cdb}?mode=ro", uri=True)
            try:
                for username, remark, nick in conn.execute(
                        "select username, remark, nick_name from contact"):
                    if not username:
                        continue
                    contacts[username] = remark or nick or username
            except sqlite3.Error:
                pass
            try:
                row = conn.execute("select user_name from my_user_info limit 1").fetchone()
                if row and row[0]:
                    my_wxid = row[0]
            except sqlite3.Error:
                pass
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    return contacts, my_wxid


def read_sessions(work: Path):
    """SessionTable rows: username -> {last_time, summary}."""
    out = {}
    sdb = work / "session" / "session.db"
    if not sdb.is_file():
        return out
    try:
        conn = sqlite3.connect(f"file:{sdb}?mode=ro", uri=True)
        try:
            for username, ts, summary in conn.execute(
                    "select username, last_timestamp, summary from SessionTable"):
                if not username or username.endswith("@openim"):
                    continue
                out[username] = {"last_time": int(ts or 0), "summary": summary or ""}
        finally:
            conn.close()
    except sqlite3.Error:
        pass
    return out


def sender_display(names, contacts, my_wxid, sender_username: str) -> str:
    if not sender_username:
        return "系统"
    if my_wxid and sender_username == my_wxid:
        return "我"
    return contacts.get(sender_username) or names.get(sender_username) or sender_username


def _fts_shards(conn):
    """[(index, virtual table, content shadow, aux table)] for message_fts_v4_*."""
    raw = [row[0] for row in conn.execute(
        "select name from sqlite_master where type='table' "
        "and name like 'message_fts_v4_%' order by name")]
    shards = {}
    for name in raw:
        m = re.match(r"^message_fts_v4_(\d+)$", name)
        if m:
            shards.setdefault(int(m.group(1)), {})["table"] = name
            continue
        m = re.match(r"^message_fts_v4_(\d+)_content$", name)
        if m:
            shards.setdefault(int(m.group(1)), {})["content"] = name
            continue
        m = re.match(r"^message_fts_v4_aux_(\d+)$", name)
        if m:
            shards.setdefault(int(m.group(1)), {})["aux"] = name
    out = []
    for idx in sorted(shards):
        entry = shards[idx]
        if entry.get("table"):
            out.append({"table": entry["table"], "content": entry.get("content"), "aux": entry.get("aux")})
    return out


def _content_columns(conn, table):
    """True when the shadow FTS5 content table has the expected c0..c6 layout."""
    try:
        cols = [row[1] for row in conn.execute(f'pragma table_info("{table}")')]
    except sqlite3.Error:
        return None
    if len(cols) != 7 or cols[0] != "c0" or cols[-1] != "c6":
        return None
    return cols


def search_fts(work: Path, needle: str, since_ts, until_ts, max_matches: int):
    """LIKE scan over the FTS shards.

    Returns (hits, covered, max_local_id): `covered` is the set of usernames
    present in the index, `max_local_id[username]` is the highest message
    local_id indexed for that session (anything above it is a message WeChat
    has not indexed yet and needs a direct table scan).
    """
    fts = work / "message" / "message_fts.db"
    hits = []
    covered = set()  # usernames whose messages are in FTS (all types they index)
    max_local_id = {}
    if not fts.is_file():
        return hits, covered, max_local_id
    try:
        conn = sqlite3.connect(f"file:{fts}?mode=ro", uri=True)
    except sqlite3.Error:
        return hits, covered, max_local_id
    try:
        shards = _fts_shards(conn)
        if not shards:
            return hits, covered, max_local_id
        names = {}
        try:
            names = {rid: name for rid, name in conn.execute("select rowid, username from name2id")}
        except sqlite3.Error:
            pass
        # Sessions present in the index (even if this keyword does not hit).
        # The aux shadow table is a plain B-tree keyed by (session_id, ...);
        # reading it is ~10x faster than grouping the FTS5 virtual table.
        for shard in shards:
            source = shard["aux"] or shard["table"]
            try:
                for sid, max_lid in conn.execute(
                        f'select session_id, max(message_local_id) from "{source}" group by session_id'):
                    username = names.get(sid)
                    if not username:
                        continue
                    covered.add(username)
                    if max_lid and int(max_lid) > max_local_id.get(username, 0):
                        max_local_id[username] = int(max_lid)
            except sqlite3.Error:
                continue
        pattern = f"%{escape_like(needle)}%"
        for shard in shards:
            content = shard["content"]
            cols = _content_columns(conn, content) if content else None
            if cols:
                # c0..c6 mirror the FTS5 column order:
                # acontent, message_local_id, sort_seq, local_type, session_id,
                # sender_id, create_time.
                sql = (f'select c1, c3, c4, c5, c6, c0 from "{content}" '
                       f"where c0 like ? escape '\\'")
            else:
                sql = (f'select message_local_id, local_type, session_id, sender_id, create_time, acontent '
                       f'from "{shard["table"]}" where acontent like ? escape \'\\\'')
            params = [pattern]
            if since_ts:
                sql += f" and {('c6' if cols else 'create_time')} >= ?"
                params.append(int(since_ts))
            if until_ts:
                sql += f" and {('c6' if cols else 'create_time')} <= ?"
                params.append(int(until_ts))
            try:
                for lid, ltype, sid, sender_id, ctime, text in conn.execute(sql, params):
                    hits.append({
                        "username": names.get(sid) or "",
                        "sender": names.get(sender_id) or "",
                        "time": int(ctime or 0),
                        "local_id": int(lid or 0),
                        "local_type": int(ltype or 0),
                        "text": clean_text(text),
                        "source": "fts",
                    })
                    if len(hits) >= max_matches:
                        return hits, covered, max_local_id
            except sqlite3.Error:
                continue
    finally:
        conn.close()
    return hits, covered, max_local_id


def escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def table_username_map(work: Path, usernames):
    """md5(username) -> username for all Msg_* tables we can name."""
    mapping = {}
    for username in usernames:
        digest = hashlib.md5(username.encode("utf-8")).hexdigest()
        mapping[f"Msg_{digest}"] = username
    return mapping


def search_supplement(work: Path, needle: str, since_ts, until_ts, covered, max_local_id,
                      contacts, my_wxid, names, existing_keys, max_matches: int):
    """Direct SQL scan of message tables for what FTS does not cover.

    * Sessions with FTS rows: only non-indexed local types, plus rows newer
      than the highest indexed local_id (WeChat indexes with a small lag).
    * Sessions without any FTS rows: all rows are scanned (usually small;
      these sessions were never added to WeChat's own index).
    """
    hits = []
    needle_lower = needle.lower()
    known_names = set(contacts.keys())
    for username in read_sessions(work).keys():
        known_names.add(username)
    table_names = table_username_map(work, known_names)
    scanned_rows = 0
    scanned_tables = 0
    for db_path in sorted(glob.glob(str(work / "message" / "message_*.db"))):
        if os.path.basename(db_path) == "message_fts.db":
            continue
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        except sqlite3.Error:
            continue
        try:
            tables = [row[0] for row in conn.execute(
                "select name from sqlite_master where type='table' and name like 'Msg_%'")]
        except sqlite3.Error:
            conn.close()
            continue
        for table in tables:
            username = table_names.get(table, "")
            has_fts = bool(username) and username in covered
            scanned_tables += 1
            sql = (f'select local_id, local_type, create_time, real_sender_id, message_content '
                   f'from "{table}" where 1=1')
            params = []
            if has_fts:
                sql += (" and ((local_type & 4294967295) not in (1,49,48,42)"
                        " or local_id > ?)")
                params.append(int(max_local_id.get(username, 0)))
            if since_ts:
                sql += " and create_time >= ?"
                params.append(int(since_ts))
            if until_ts:
                sql += " and create_time <= ?"
                params.append(int(until_ts))
            try:
                cursor = conn.execute(sql, params)
            except sqlite3.Error:
                continue
            for lid, ltype, ctime, sender_id, raw in cursor:
                if scanned_rows >= MAX_SUPPLEMENT_ROWS:
                    break
                scanned_rows += 1
                base = int(ltype or 0) & 0xFFFFFFFF
                if base in SKIP_BASE_TYPES:
                    continue
                text = clean_text(decompress(raw))
                if not text or needle_lower not in text.lower():
                    continue
                key = (username, int(lid or 0), int(ctime or 0), text)
                if key in existing_keys:
                    continue
                existing_keys.add(key)
                sender_name = names.get(int(sender_id)) if sender_id else ""
                hits.append({
                    "username": username,
                    "sender": sender_display({}, contacts, my_wxid, sender_name),
                    "time": int(ctime or 0),
                    "local_id": int(lid or 0),
                    "local_type": int(ltype or 0),
                    "text": text,
                    "source": "supplement",
                })
                if len(hits) >= max_matches:
                    conn.close()
                    return hits, {"tables": scanned_tables, "rows": scanned_rows}
        conn.close()
    return hits, {"tables": scanned_tables, "rows": scanned_rows}


def load_name2id(work: Path):
    fts = work / "message" / "message_fts.db"
    names = {}
    if fts.is_file():
        try:
            conn = sqlite3.connect(f"file:{fts}?mode=ro", uri=True)
            try:
                for rid, username in conn.execute("select rowid, username from name2id"):
                    names[rid] = username
            except sqlite3.Error:
                pass
            finally:
                conn.close()
        except sqlite3.Error:
            pass
    return names


def legacy_full_scan(work: Path, tool_dir: str, needle: str, args, max_matches: int):
    """Old ChatStore.messages() scan. Slow (~minutes on a full library)."""
    ChatStore = import_store(tool_dir)
    store = ChatStore(str(work), images_dir=str(work / "_images"), voices_dir=str(work / "_voices"))
    info = store.self_info()
    store.my_wxid = info.get("wxid") or ""
    since_ts = parse_day(args.since) if args.since else None
    sessions = store.sessions()
    sessions.sort(key=lambda s: int(s.get("last_time") or 0), reverse=True)
    if since_ts:
        sessions = [s for s in sessions if int(s.get("last_time") or 0) >= since_ts]
    sessions = sessions[: args.max_sessions]
    matches = []
    scanned = 0
    for session in sessions:
        username = session.get("username") or ""
        name = session.get("name") or username
        if not username:
            continue
        if needle in name.lower() or needle in username.lower():
            matches.append({
                "session": name,
                "username": username,
                "is_group": bool(session.get("is_group")),
                "time": session.get("last_time_text") or "",
                "sender": "",
                "text": "[会话名称/ID 命中]",
                "media": "",
            })
        try:
            msgs = store.messages(username, since=args.since or None, until=args.until or None)
        except Exception as exc:  # noqa: BLE001
            print(f"  ! {name}: {exc}", file=sys.stderr)
            continue
        scanned += 1
        for msg in msgs:
            blob = (str(msg.get("text") or "") + "\n" + json.dumps(
                msg.get("content") or {}, ensure_ascii=False)).lower()
            if needle not in blob:
                continue
            matches.append({
                "session": name,
                "username": username,
                "is_group": bool(session.get("is_group")),
                "time": msg.get("time") or "",
                "sender": msg.get("sender") or "",
                "text": msg.get("text") or "",
                "media": msg.get("media") or "",
            })
            if len(matches) >= max_matches:
                break
        if len(matches) >= max_matches:
            break
    return matches, scanned


def main():
    ensure_utf8()
    started = time.time()
    ap = argparse.ArgumentParser(description="在已解密的微信 4.2 库中搜索关键词")
    ap.add_argument("--tool-dir", default="", help="可选：外部 wechat-exporter 源码目录；缺省用本地 vendor")
    ap.add_argument("--work-dir", required=True)
    ap.add_argument("--query", required=True)
    ap.add_argument("--from", dest="since", default="")
    ap.add_argument("--to", dest="until", default="")
    ap.add_argument("--out", default="")
    ap.add_argument("--max-sessions", type=int, default=800)
    ap.add_argument("--max-matches", type=int, default=500)
    ap.add_argument("--full", action="store_true",
                    help="旧的全量扫描（ChatStore.messages，慢，用于核对覆盖率）")
    ap.add_argument("--no-supplement", action="store_true",
                    help="只用 FTS 索引，不扫描未入索引的消息表")
    args = ap.parse_args()

    work = Path(args.work_dir).resolve()
    query = args.query
    needle = query.lower()
    since_ts = parse_day(args.since) if args.since else None
    until_ts = (parse_day(args.until) + 86399) if args.until else None

    if args.full:
        matches, scanned = legacy_full_scan(work, args.tool_dir, needle, args, args.max_matches)
        _write_result(args, matches, scanned, time.time() - started,
                      {"mode": "full", "fts_hits": 0, "supplement_hits": 0})
        return 0

    contacts, my_wxid = read_name_maps(work)
    sessions = read_sessions(work)
    names = load_name2id(work)

    raw_hits, covered, max_local_id = search_fts(work, needle, since_ts, until_ts, args.max_matches)
    existing_keys = set()
    matches = []
    for hit in raw_hits:
        username = hit["username"]
        session_info = sessions.get(username) or {}
        is_group = username.endswith("@chatroom")
        session_name = contacts.get(username) or username
        text = hit["text"]
        # Group text messages are stored as "wxid:\n<text>"; show the text only.
        for prefix in (hit["sender"] + ":\n", hit["sender"] + ":\r\n") if hit["sender"] else ():
            if text.startswith(prefix):
                text = text[len(prefix):]
                break
        existing_keys.add((username, hit["local_id"], hit["time"], hit["text"]))
        matches.append({
            "session": session_name,
            "username": username,
            "is_group": is_group,
            "time": fmt_time(hit["time"]),
            "sender": sender_display(names, contacts, my_wxid, hit["sender"]),
            "text": text,
            "media": "",
            "source": "fts",
            "_ts": hit["time"],
            "_lid": hit["local_id"],
        })

    supplement = {"tables": 0, "rows": 0}
    supplement_hits = 0
    if not args.no_supplement:
        extra, supplement = search_supplement(
            work, needle, since_ts, until_ts, covered, max_local_id,
            contacts, my_wxid, names,
            existing_keys, max(args.max_matches - len(matches), args.max_matches))
        supplement_hits = len(extra)
        for hit in extra:
            username = hit["username"]
            matches.append({
                "session": contacts.get(username) or username,
                "username": username,
                "is_group": username.endswith("@chatroom"),
                "time": fmt_time(hit["time"]),
                "sender": hit["sender"],
                "text": hit["text"],
                "media": "",
                "source": "supplement",
                "_ts": hit["time"],
                "_lid": hit["local_id"],
            })

    # Session name / ID hits (same semantics as the old scan, but across all
    # sessions instead of only the most recent ones).
    name_hits = 0
    for username, info in sessions.items():
        session_name = contacts.get(username) or username
        if needle in session_name.lower() or needle in username.lower():
            matches.append({
                "session": session_name,
                "username": username,
                "is_group": username.endswith("@chatroom"),
                "time": fmt_time(info.get("last_time")),
                "sender": "",
                "text": "[会话名称/ID 命中]",
                "media": "",
                "source": "session",
                "_ts": -1,
                "_lid": 0,
            })
            name_hits += 1

    # Message hits sorted chronologically, then session-name hits.
    message_hits = [m for m in matches if m["source"] != "session"]
    session_hits = [m for m in matches if m["source"] == "session"]
    message_hits.sort(key=lambda m: (m["_ts"], m["username"], m["_lid"]))
    ordered = message_hits[: args.max_matches] + session_hits
    for item in ordered:
        item.pop("_ts", None)
        item.pop("_lid", None)

    scanned_sessions = len(covered) + len(sessions) - len(set(covered) & set(sessions))
    _write_result(args, ordered, scanned_sessions, time.time() - started, {
        "mode": "fts",
        "fts_hits": len(raw_hits),
        "supplement_hits": supplement_hits,
        "name_hits": name_hits,
        "supplement_tables": supplement.get("tables", 0),
        "supplement_rows": supplement.get("rows", 0),
        "fts_sessions": len(covered),
    })
    return 0


def _write_result(args, matches, scanned, elapsed, stats):
    payload = {
        "schema": "wechat42-search/v1",
        "query": args.query,
        "range": {"since": args.since, "until": args.until},
        "scanned_sessions": scanned,
        "count": len(matches),
        "stats": {**stats, "elapsedSeconds": round(elapsed, 2)},
        "matches": matches,
    }
    if args.out:
        Path(args.out).write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({
        "query": args.query,
        "range": payload["range"],
        "scanned_sessions": scanned,
        "count": len(matches),
        "stats": payload["stats"],
        "out": args.out or None,
        "preview": matches[:30],
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    raise SystemExit(main())
