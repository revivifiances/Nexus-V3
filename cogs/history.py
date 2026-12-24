"""Passive profile-history tracking + message sniping + db tools.

Ports Nevermore's history.commands (and history_patch schema) onto the
existing tracker/history.db used by the standalone tracker — so
``!history start`` appends to the SAME database, and the standalone
``tracker/track.py`` keeps working alongside it (TrackerStore's
users/snapshots tables are untouched; we only add the extra
*_history tables from Nevermore's extended schema).

Commands (prefix ``!`` by default):
    history start / stop / status     toggle passive tracking
    history <@user>                   full recorded history for a user
    history pull <@user|id>           force-fetch external username history
    history watch/unwatch/watchlist   limit tracking to specific users
    histsnipe [channel]               last deleted message (per channel)
    histedit  [channel]               last pre-edit content
    db info|stats|user|search|top     inspect tracker/history.db
"""

import asyncio
import json
import os
import re
import sqlite3
import time
from datetime import datetime, timezone

import aiohttp
import discord
from discord.ext import commands, tasks

from core import api, handler, store, ui

DB_PATH = store.ROOT / "tracker" / "history.db"
WATCH_FILE = store.ROOT / "tracker" / "watch.txt"

# External username-history providers (free, no key). CrowBots is primary:
# it returns the live profile plus every recorded (username, display name)
# change with timestamps. EpicBots is a names-only fallback.
CROWBOTS_API = "https://crowbots.fr/api/prevname/{user_id}"
EPICBOTS_API = "http://epicbots.xyz/api/prev/read/name?UserId={user_id}"
EXTERNAL_TIMEOUT = 12
EXTERNAL_TTL = 6 * 3600
EXTERNAL_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) NexusV3/1.0",
    "Accept": "application/json",
}

# TrackerStore's base tables (kept byte-identical to tracker/store.py so the
# standalone tracker and this cog share the same history.db seamlessly) plus
# Nevermore's extended schema (history_patch.py).
EXTRA_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    user_id     INTEGER PRIMARY KEY,
    username    TEXT,
    global_name TEXT,
    avatar      TEXT,
    banner      TEXT,
    first_seen  REAL NOT NULL,
    last_seen   REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS nicks (
    user_id   INTEGER NOT NULL,
    guild_id  INTEGER NOT NULL,
    nick      TEXT,
    updated   REAL NOT NULL,
    PRIMARY KEY (user_id, guild_id)
);
CREATE TABLE IF NOT EXISTS snapshots (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id   INTEGER NOT NULL,
    ts        REAL NOT NULL,
    kind      TEXT NOT NULL,
    old       TEXT,
    new       TEXT
);
CREATE INDEX IF NOT EXISTS idx_snap_user ON snapshots (user_id, ts);
CREATE TABLE IF NOT EXISTS name_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL, username TEXT, global_name TEXT, seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_name_history_user ON name_history(user_id);
CREATE TABLE IF NOT EXISTS avatar_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL, avatar TEXT, seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_avatar_history_user ON avatar_history(user_id);
CREATE TABLE IF NOT EXISTS bio_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL, bio TEXT, seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_bio_history_user ON bio_history(user_id);
CREATE TABLE IF NOT EXISTS banner_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL, banner TEXT, banner_color TEXT, seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_banner_history_user ON banner_history(user_id);
CREATE TABLE IF NOT EXISTS server_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id TEXT NOT NULL, guild_id TEXT NOT NULL,
    guild_name TEXT, action TEXT NOT NULL DEFAULT 'join',
    seen_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_server_history_user ON server_history(user_id);
CREATE TABLE IF NOT EXISTS external_fetches (
    user_id TEXT PRIMARY KEY,
    provider TEXT,
    fetched_at REAL NOT NULL,
    entries INTEGER DEFAULT 0
);
"""


def now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def fmt_ts(value) -> str:
    """Normalize a timestamp to ISO-UTC — snapshots store epoch floats,
    the extended *_history tables store ISO strings; sort/format both."""
    try:
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(float(value)))
    except (TypeError, ValueError):
        return str(value or "")


def open_db(path=None) -> sqlite3.Connection:
    """RW connection with the full extended schema applied.

    TrackerStore's ``users`` table predates Nevermore's extended columns,
    so missing ones (bio/banner/...) are added with best-effort ALTERs —
    SQLite raises on duplicates which we swallow.
    """
    path = str(path or DB_PATH)
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    con = sqlite3.connect(path, timeout=10)
    con.row_factory = sqlite3.Row
    con.executescript(EXTRA_SCHEMA)
    for column, kind in (("bio", "TEXT"), ("banner_color", "TEXT"),
                         ("accent_color", "TEXT"), ("avatar_decoration", "TEXT"),
                         ("badges", "TEXT"), ("bot", "INTEGER DEFAULT 0")):
        try:
            con.execute(f"ALTER TABLE users ADD COLUMN {column} {kind}")
        except sqlite3.OperationalError:
            pass
    con.commit()
    return con


def avatar_url(user_id, avatar_hash: str) -> str:
    if not avatar_hash:
        return ""
    ext = "gif" if avatar_hash.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/avatars/{user_id}/{avatar_hash}.{ext}?size=1024"


def banner_url(user_id, banner_hash: str) -> str:
    if not banner_hash:
        return ""
    ext = "gif" if banner_hash.startswith("a_") else "png"
    return f"https://cdn.discordapp.com/banners/{user_id}/{banner_hash}.{ext}?size=1024"


def record_change(con: sqlite3.Connection, table: str, user_id, value,
                  extra: dict = None, *, changed: bool, seen_at: str = None):
    """Append a row to a *_history table when the value actually changed."""
    if not changed:
        return False
    seen_at = seen_at or now_iso()
    user_id = str(user_id)
    if table == "banner_history":
        con.execute(
            "INSERT INTO banner_history (user_id, banner, banner_color, seen_at) VALUES (?, ?, ?, ?)",
            (user_id, value, (extra or {}).get("banner_color"), seen_at),
        )
    elif table == "name_history":
        # ``username`` and ``global_name`` (display name) are separate fields:
        # a username change passes value=username, a display-name change passes
        # value=None with extra={"global_name": ...}.
        con.execute(
            "INSERT INTO name_history (user_id, username, global_name, seen_at)"
            " VALUES (?, ?, ?, ?)",
            (user_id, value, (extra or {}).get("global_name"), seen_at),
        )
    else:
        column = {"avatar_history": "avatar", "bio_history": "bio"}[table]
        con.execute(
            f"INSERT INTO {table} (user_id, {column}, seen_at) VALUES (?, ?, ?)",
            (user_id, value, seen_at),
        )
    return True


_KIND_LABELS = {
    "global_name": "name",
    "banner_color": "banner color",
}


def _text(value) -> str:
    return "" if value is None else str(value).strip()


# --- external history providers ---------------------------------------
def norm_iso(value) -> str:
    """Normalize provider timestamps (with millis/offset) to the DB format."""
    raw = _text(value)
    if not raw:
        return ""
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return raw


def hash_from_cdn_url(url) -> str:
    """Extract the asset hash from a Discord CDN URL."""
    raw = _text(url)
    if not raw:
        return ""
    tail = raw.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
    return tail.rsplit(".", 1)[0] if "." in tail else tail


def parse_crowbots(payload) -> dict:
    """Parse a CrowBots /api/prevname response into profile + history entries."""
    result = {"provider": "crowbots", "profile": None, "entries": []}
    if not isinstance(payload, dict) or not payload.get("success"):
        return result
    raw_profile = payload.get("discordProfile")
    if isinstance(raw_profile, dict) and (raw_profile.get("id") or raw_profile.get("username")):
        badges = []
        for badge in raw_profile.get("badges") or []:
            if isinstance(badge, dict):
                badges.append(_text(badge.get("name") or badge.get("id")))
        result["profile"] = {
            "id": _text(raw_profile.get("id")),
            "username": _text(raw_profile.get("username")),
            "global_name": _text(raw_profile.get("globalName")),
            "avatar": hash_from_cdn_url(raw_profile.get("avatarUrl")),
            "avatar_decoration": hash_from_cdn_url(raw_profile.get("avatarDecorationUrl")),
            "banner": hash_from_cdn_url(raw_profile.get("bannerUrl")),
            "banner_color": _text(raw_profile.get("bannerColor")),
            "bio": _text(raw_profile.get("bio")),
            "clan_tag": _text(raw_profile.get("clanTag")),
            "badges": ",".join(b for b in badges if b),
        }
    for item in payload.get("history") or []:
        if not isinstance(item, dict):
            continue
        username = _text(item.get("name")) or None
        global_name = _text(item.get("profileName")) or None
        seen_at = norm_iso(item.get("timestamp"))
        if seen_at and (username or global_name):
            result["entries"].append(
                {"username": username, "global_name": global_name, "seen_at": seen_at}
            )
    return result


def parse_epicbots(payload, user_id=None) -> dict:
    """Parse an EpicBots prevnames response (names + timestamps only)."""
    result = {"provider": "epicbots", "profile": None, "entries": []}
    if not isinstance(payload, dict):
        return result
    for item in payload.get("Names") or []:
        if not isinstance(item, dict):
            continue
        username = _text(item.get("name")) or None
        seen_at = norm_iso(item.get("timestamp"))
        if username and seen_at:
            result["entries"].append(
                {"username": username, "global_name": None, "seen_at": seen_at}
            )
    return result


async def _get_json(url: str):
    timeout = aiohttp.ClientTimeout(total=EXTERNAL_TIMEOUT)
    async with aiohttp.ClientSession(timeout=timeout, headers=EXTERNAL_HEADERS) as session:
        async with session.get(url) as resp:
            if resp.status != 200:
                return None
            return await resp.json(content_type=None)


async def fetch_external_history(user_id):
    """Try CrowBots first, fall back to EpicBots if CrowBots has nothing."""
    uid = str(user_id)
    try:
        parsed = parse_crowbots(await _get_json(CROWBOTS_API.format(user_id=uid)))
        if parsed["entries"] or parsed["profile"]:
            return parsed
    except Exception:
        pass
    try:
        parsed = parse_epicbots(await _get_json(EPICBOTS_API.format(user_id=uid)), uid)
        if parsed["entries"]:
            return parsed
    except Exception:
        pass
    return None


def merge_external_history(con: sqlite3.Connection, user_id, parsed) -> dict:
    """Merge provider history into name_history/users without duplicating rows."""
    result = {"inserted": 0, "profile_updated": False}
    if not isinstance(parsed, dict):
        return result
    uid = str(user_id)
    existing = {
        (_text(row[0]), _text(row[1]))
        for row in con.execute(
            "SELECT username, global_name FROM name_history WHERE user_id = ?", (uid,)
        )
    }
    batch = set()
    for entry in parsed.get("entries") or []:
        username = _text(entry.get("username")) or None
        global_name = _text(entry.get("global_name")) or None
        seen_at = norm_iso(entry.get("seen_at")) or now_iso()
        pair = (_text(username), _text(global_name))
        if pair in existing or pair in batch:
            continue
        batch.add(pair)
        con.execute(
            "INSERT INTO name_history (user_id, username, global_name, seen_at)"
            " VALUES (?, ?, ?, ?)",
            (uid, username, global_name, seen_at),
        )
        result["inserted"] += 1

    profile = parsed.get("profile")
    if isinstance(profile, dict):
        row = con.execute("SELECT * FROM users WHERE user_id = ?", (uid,)).fetchone()
        seen = now_iso()
        fields = ("username", "global_name", "avatar", "banner", "bio",
                  "banner_color", "avatar_decoration")
        if row is None:
            values = [profile.get(f) or None for f in fields]
            con.execute(
                "INSERT INTO users (user_id, username, global_name, avatar, banner,"
                " bio, banner_color, avatar_decoration, first_seen, last_seen)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (uid, *values, seen, seen),
            )
            result["profile_updated"] = True
        else:
            updates = {}
            for field in fields:
                value = profile.get(field)
                if value and str(row[field] or "") != str(value):
                    updates[field] = value
            if updates:
                clause = ", ".join(f"{k} = ?" for k in updates)
                con.execute(
                    f"UPDATE users SET {clause}, last_seen = ? WHERE user_id = ?",
                    (*updates.values(), seen, uid),
                )
                result["profile_updated"] = True

    con.execute(
        "INSERT INTO external_fetches (user_id, provider, fetched_at, entries)"
        " VALUES (?, ?, ?, ?)"
        " ON CONFLICT(user_id) DO UPDATE SET provider = excluded.provider,"
        " fetched_at = excluded.fetched_at, entries = excluded.entries",
        (uid, parsed.get("provider") or "", time.time(), len(parsed.get("entries") or [])),
    )
    return result


# discord.py-self 1.8.3 predates display names and throws away the
# ``global_name`` field, while the raw gateway payloads still carry it.
# {user_id: {"username": ..., "global_name": ...}} — explicit None values
# mean "we saw the field and it was cleared".
_IDENTITIES = {}


def harvest_identities(obj) -> None:
    """Collect usernames/display names from raw gateway payloads."""
    try:
        if isinstance(obj, dict):
            uid = obj.get("id")
            if uid is not None and ("username" in obj or "global_name" in obj):
                try:
                    uid = int(uid)
                except (TypeError, ValueError):
                    uid = None
                if uid is not None:
                    entry = _IDENTITIES.setdefault(uid, {})
                    if obj.get("username"):
                        entry["username"] = str(obj["username"])
                    if "global_name" in obj:
                        entry["global_name"] = obj["global_name"] or None
                    if len(_IDENTITIES) > 10000:
                        _IDENTITIES.pop(next(iter(_IDENTITIES)))
            for value in obj.values():
                harvest_identities(value)
        elif isinstance(obj, list):
            for value in obj:
                harvest_identities(value)
    except Exception:
        pass


def _short_stamp(ts: str) -> str:
    """'2026-12-13T02:06:29Z' -> '12-13 02:06' (keeps change rows compact)."""
    stamp = _text(ts)
    return stamp[5:16].replace("T", " ") if len(stamp) >= 16 else stamp


def _short_value(value, limit: int) -> str:
    value = _text(value)
    return value if len(value) <= limit else value[:limit - 1] + "…"


# --- history view rendering ------------------------------------------
def _box_card(title: str, lines: list, color: str = None, width: int = 36) -> str:
    """Compact ANSI box, default 36-col interior (matches ui.info_card)."""
    color = color or ui.C
    head = f" ✦ {str(title)[:30]} ✦"[:width - 1]
    out = [f"{color}╭─{head}{'─' * (width - 1 - len(head))}╮{ui.R}"]
    for line in (lines or ["none"]):
        for chunk in ui._wrap_text(str(line), width - 2):
            plain = re.sub(r"\x1b\[[0-9;]*m", "", chunk)
            pad = " " * max(0, width - 2 - len(plain))
            out.append(f"{color}│{ui.R} {chunk}{pad} {color}│{ui.R}")
    out.append(f"{color}╰{'─' * width}╯{ui.R}")
    return ui._ansi_block(*out)


def parse_target(target: str):
    """'<@123456789012345678>' / '123... [page]' -> (id_str, page)."""
    raw = target or ""
    match = re.search(r"\d{15,25}", raw)
    if not match:
        return None, 1
    rest = f"{raw[:match.start()]} {raw[match.end():]}"
    page_match = re.search(r"\b(\d{1,4})\b", rest)
    page = max(1, int(page_match.group(1))) if page_match else 1
    return match.group(0), page


def _collect_entries(user_id, latest: dict, rows: list) -> dict:
    """Group unique recorded values per category, newest first."""
    cats = {key: [] for key in (
        "username", "global_name", "avatar", "banner",
        "banner_color", "bio", "server", "nick",
    )}
    seen = {key: set() for key in cats}

    def add(cat, value, seen_at):
        value = _text(value)
        if not value or value in seen[cat]:
            return
        seen[cat].add(value)
        cats[cat].append({"value": value, "seen_at": _text(seen_at)})

    # First pass: values that were recorded as the new state (true timestamps).
    # Second pass: previous values that never appeared as a new state, so the
    # oldest recorded name/avatar still shows up.
    for row in rows or []:
        kind = _text(row.get("kind"))
        if kind in cats:
            add(kind, row.get("new"), row.get("seen_at"))
        elif kind.startswith("server:"):
            add("server", row.get("new"), row.get("seen_at"))
        elif kind.startswith("nick@"):
            add("nick", row.get("new"), row.get("seen_at"))
    for row in rows or []:
        kind = _text(row.get("kind"))
        if kind in cats:
            add(kind, row.get("old"), row.get("seen_at"))

    if latest:
        latest_seen = fmt_ts(latest.get("last_seen"))
        for cat, field in (
            ("username", "username"), ("global_name", "global_name"),
            ("avatar", "avatar"), ("banner", "banner"),
            ("bio", "bio"),
        ):
            value = _text(latest.get(field))
            if value and value not in seen[cat]:
                seen[cat].add(value)
                cats[cat].insert(0, {"value": value, "seen_at": latest_seen})
        color = _text(latest.get("banner_color") or latest.get("accent_color"))
        if color and color not in seen["banner_color"]:
            seen["banner_color"].add(color)
            cats["banner_color"].insert(0, {"value": color, "seen_at": latest_seen})
    return cats


def _entry_line(entry: dict, limit: int = 26, current=None) -> str:
    stamp = _short_stamp(entry.get("seen_at")) or "--"
    value = _short_value(entry.get("value"), limit)
    mark = "●" if current is not None and _text(entry.get("value")) == _text(current) else " "
    return f"{mark} {stamp}  {value}"


def _section(title: str, entries: list, limit: int, value_limit: int = 26,
             current=None, empty: str = "no recorded history") -> str:
    lines = [_entry_line(e, value_limit, current) for e in (entries or [])[:limit]]
    if len(entries or []) > limit:
        lines.append(f"  … {len(entries) - limit} more")
    if not lines:
        lines = [empty]
    return ui.panel(f"{title} · {len(entries or [])}", lines)


def build_history_view(user_id, label: str, latest: dict, rows: list) -> str:
    """Overview: current profile card, separate name/avatar/banner/bio
    sections, then a hint for the per-category menus."""
    parts = []
    if latest:
        fields = [
            ("username", _text(latest.get("username")) or "none"),
            ("name", _text(latest.get("global_name")) or "none"),
            ("id", str(latest.get("user_id") or user_id)),
        ]
        avatar = avatar_url(user_id, latest.get("avatar"))
        banner = banner_url(user_id, latest.get("banner"))
        fields.append(("avatar", "set" if avatar else "none"))
        fields.append(("banner", "set" if banner else "none"))
        if _text(latest.get("bio")):
            fields.append(("bio", _text(latest["bio"])))
        color = _text(latest.get("banner_color") or latest.get("accent_color"))
        if color:
            fields.append(("color", color))
        if latest.get("first_seen"):
            fields.append(("first seen", fmt_ts(latest["first_seen"])))
        if latest.get("last_seen"):
            fields.append(("last seen", fmt_ts(latest["last_seen"])))
        title = f"HISTORY · {_text(label) or user_id}"[:30]
        parts.append(ui.info_card(title, fields, color=ui.C))
        # Clickable/copyable URLs stay outside the fixed-width code block.
        parts.append(
            f"**avatar** {avatar or 'none'}\n**banner** {banner or 'none'}"
        )
    entries = _collect_entries(user_id, latest, rows)
    if latest or rows:
        parts.append(_section(
            "usernames", entries["username"], 3, 22,
            (latest or {}).get("username")))
        parts.append(_section(
            "display names", entries["global_name"], 3, 22,
            (latest or {}).get("global_name")))
        parts.append(_section(
            "avatars", entries["avatar"], 2, 20,
            (latest or {}).get("avatar")))
        parts.append(_section(
            "banners", entries["banner"], 2, 20,
            (latest or {}).get("banner")))
        if entries["banner_color"]:
            parts.append(_section(
                "banner colors", entries["banner_color"], 2, 20,
                (latest or {}).get("banner_color")))
        if entries["bio"]:
            parts.append(_section(
                "bios", entries["bio"], 1, 28,
                (latest or {}).get("bio")))
        p = ui.prefix()
        parts.append(ui.panel("more", [
            f"{p}history names|avatars|banners|bios|changes",
        ]))
    if not parts:
        return ui.panel(f"history · {label}", ["no recorded history"])
    return "\n".join(parts)


def _paginate(items: list, page: int, per_page: int):
    total = max(1, (len(items) + per_page - 1) // per_page)
    page = max(1, min(int(page or 1), total))
    start = (page - 1) * per_page
    return items[start:start + per_page], page, total


def build_category_menu(category: str, user_id, latest: dict, rows: list,
                        page: int = 1) -> str:
    """Per-category history menus: names, avatars, banners, bios, changes."""
    entries = _collect_entries(user_id, latest, rows)
    latest = latest or {}
    parts = []

    if category == "names":
        per = 10
        user_items, upage, utotal = _paginate(entries["username"], page, per)
        name_items, n2page, n2total = _paginate(entries["global_name"], page, per)
        parts.append(_box_card(
            f"usernames · {len(entries['username'])}",
            [_entry_line(e, 20, latest.get("username")) for e in user_items]
            or ["no recorded usernames"],
            color=ui.C,
        ))
        parts.append(_box_card(
            f"display names · {len(entries['global_name'])}",
            [_entry_line(e, 20, latest.get("global_name")) for e in name_items]
            or ["no recorded display names"],
            color=ui.M,
        ))
        pages = max(utotal, n2total)
        if pages > 1:
            parts.append(ui.panel("page", [
                f"{upage}/{utotal} usernames · {n2page}/{n2total} names"
                f" · {ui.prefix()}history names <@user> <page>",
            ]))
    elif category in ("avatars", "banners"):
        per = 6
        key = "avatar" if category == "avatars" else "banner"
        items, pg, total = _paginate(entries[key], page, per)
        title = "avatars" if category == "avatars" else "banners"
        current = latest.get(key)
        color = ui.Y if category == "avatars" else ui.M
        lines = [_entry_line(e, 20, current) for e in items] or [f"no recorded {title}"]
        parts.append(_box_card(f"{title} · {len(entries[key])}", lines, color=color))
        if category == "banners" and entries["banner_color"]:
            parts.append(_box_card(
                f"banner colors · {len(entries['banner_color'])}",
                [_entry_line(e, 20, latest.get("banner_color"))
                 for e in entries["banner_color"][:6]],
                color=ui.C,
            ))
        urls = []
        for e in items:
            stamp = _short_stamp(e.get("seen_at")) or "--"
            url = (avatar_url(user_id, e["value"]) if category == "avatars"
                   else banner_url(user_id, e["value"]))
            if url:
                urls.append(f"**{stamp}** {url}")
        if urls:
            parts.append("\n".join(urls))
        if total > 1:
            parts.append(ui.panel("page", [
                f"page {pg}/{total} · {ui.prefix()}history {title} <@user> <page>",
            ]))
    elif category == "bios":
        per = 3
        items, pg, total = _paginate(entries["bio"], page, per)
        lines = []
        for e in items:
            stamp = _short_stamp(e.get("seen_at")) or "--"
            value = _short_value(e["value"].replace("\n", " ↵ "), 150)
            lines.append(f"{stamp}  {value}")
        parts.append(_box_card(
            f"bios · {len(entries['bio'])}",
            lines or ["no recorded bios"],
            color=ui.G,
        ))
        if total > 1:
            parts.append(ui.panel("page", [
                f"page {pg}/{total} · {ui.prefix()}history bios <@user> <page>",
            ]))
    elif category == "changes":
        per = 10
        all_rows = []
        for row in rows or []:
            kind = _KIND_LABELS.get(row.get("kind"), row.get("kind"))
            old = _short_value(row.get("old"), 10)
            new = _short_value(row.get("new"), 14) or "—"
            stamp = _short_stamp(row.get("seen_at"))
            all_rows.append(f"{stamp} {kind}: {old} → {new}" if old
                            else f"{stamp} {kind}: {new}")
        items, pg, total = _paginate(all_rows, page, per)
        parts.append(_box_card(
            "recent changes",
            items or ["no recorded changes"],
            color=ui.C,
            width=58,
        ))
        if total > 1:
            parts.append(ui.panel("page", [
                f"page {pg}/{total} · {ui.prefix()}history changes <@user> <page>",
            ]))
        return "\n".join(parts)
    else:
        return ui.panel(f"history · {category}", ["no recorded history"])
    return "\n".join(parts)


def read_watchlist(path=None) -> set:
    path = path or WATCH_FILE
    ids = set()
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if line and not line.startswith("#") and line.isdigit():
                    ids.add(int(line))
    return ids


class History(commands.Cog):
    category = "utilities"

    def __init__(self, bot):
        self.bot = bot
        self._snipe_cache = {}    # channel_id -> last deleted entry
        self._esnipe_cache = {}   # channel_id -> last edited entry
        self._msg_buffer = {}     # message_id -> raw dict (for delete/edit diffs)
        self._queue = asyncio.Queue()
        self._queued = set()
        self._fetched_at = {}
        self._handle = handler.get_handler(bot)
        self._handle.register("message", self._on_message)
        self._handle.register("message_update", self._on_message_update)
        self._handle.register("message_delete", self._on_message_delete)
        self.bot.add_listener(self._on_member_join, "on_member_join")
        self.bot.add_listener(self._on_member_remove, "on_member_remove")
        try:
            self._ensure_schema()
        except Exception as exc:
            print(f"[history] schema init failed: {exc}")
        # Background loops start from on_ready below — cogs load before
        # bot.run() starts the event loop, and tasks.Loop.start() needs a
        # running loop (newer Pythons raise "no running event loop").

    @commands.Cog.listener()
    async def on_ready(self):
        if not self._refresh_loop.is_running():
            self._refresh_loop.start()
        if store.section("history").get("tracking") and not self._worker.is_running():
            self._worker.start()

    def cog_unload(self):
        for task in (getattr(self, "_worker", None), getattr(self, "_refresh_loop", None)):
            try:
                if task and task.is_running():
                    task.cancel()
            except Exception:
                pass
        for kind, cb in (("message", self._on_message),
                         ("message_update", self._on_message_update),
                         ("message_delete", self._on_message_delete)):
            self._handle.unregister(kind, cb)

    # --- schema/db ----------------------------------------------------
    @staticmethod
    def _ensure_schema():
        con = open_db()
        con.close()

    def _tracking(self) -> bool:
        return bool(store.section("history").get("tracking"))

    def _wanted(self, user_id: int) -> bool:
        watch = read_watchlist()
        return not watch or user_id in watch

    # --- gateway hooks -----------------------------------------------
    async def _on_message(self, message):
        if message.author is None:
            return
        if not self._wanted(message.author.id):
            return
        self._msg_buffer[message.id] = {
            "content": (message.content or "")[:2000],
            "author_id": message.author.id,
            "channel_id": message.channel.id,
            "ts": time.time(),
        }
        if len(self._msg_buffer) > 2000:
            for key in list(self._msg_buffer)[:500]:
                self._msg_buffer.pop(key, None)
        if not self._tracking():
            return
        try:
            self._record_gateway(message)
            self._queue_user(message.author.id)
        except Exception as exc:
            print(f"[history] record failed: {exc}")

    async def _on_message_update(self, before, after):
        entry = self._msg_buffer.get(getattr(after, "id", 0))
        if not entry:
            return
        if entry["content"] == (after.content or ""):
            return
        self._esnipe_cache[after.channel.id] = {
            "before": entry["content"],
            "after": (after.content or "")[:500],
            "author": str(after.author),
            "channel_id": after.channel.id,
            "time": datetime.utcnow().isoformat(),
        }
        entry["content"] = (after.content or "")[:2000]

    async def _on_message_delete(self, message):
        entry = self._msg_buffer.pop(getattr(message, "id", 0), None)
        if not entry:
            return
        self._snipe_cache[entry["channel_id"]] = {
            "content": entry["content"],
            "author_id": entry["author_id"],
            "channel_id": entry["channel_id"],
            "time": datetime.utcnow().isoformat(),
        }

    async def _on_member_join(self, member):
        if not self._tracking() or not self._wanted(member.id):
            return
        self._track_server(member, "join")

    async def _on_member_remove(self, member):
        if not self._tracking() or not self._wanted(member.id):
            return
        self._track_server(member, "leave")

    def _track_server(self, member, action: str):
        try:
            con = open_db()
            try:
                con.execute(
                    "INSERT INTO server_history (user_id, guild_id, guild_name, action, seen_at)"
                    " VALUES (?, ?, ?, ?, ?)",
                    (str(member.id), str(member.guild.id), member.guild.name, action, now_iso()),
                )
                con.commit()
            finally:
                con.close()
        except Exception:
            pass

    @commands.Cog.listener()
    async def on_socket_response(self, msg):
        try:
            if isinstance(msg, dict):
                harvest_identities(msg.get("d"))
        except Exception:
            pass

    def _record_gateway(self, message):
        """Upsert latest state from a MESSAGE_CREATE payload we already have."""
        author = message.author
        member = getattr(message, "member", None)
        uid = str(author.id)
        ident = _IDENTITIES.get(author.id, {})
        username = (ident.get("username")
                    or getattr(author, "name", None))
        has_global = "global_name" in ident or hasattr(author, "global_name")
        global_name = (ident["global_name"] if "global_name" in ident
                       else getattr(author, "global_name", None))
        avatar = str(getattr(getattr(author, "avatar", None), "key", None) or
                     getattr(author, "avatar", None) or "")
        nick = getattr(member, "nick", None) if member else None
        con = open_db()
        try:
            seen = now_iso()
            row = con.execute(
                "SELECT username, global_name, avatar FROM users WHERE user_id = ?", (uid,)
            ).fetchone()
            if row is None:
                con.execute(
                    "INSERT INTO users (user_id, username, global_name, avatar, first_seen, last_seen)"
                    " VALUES (?, ?, ?, NULL, ?, ?)",
                    (uid, username, global_name, seen, seen),
                )
            else:
                con.execute("UPDATE users SET last_seen = ? WHERE user_id = ?", (seen, uid))
                if username and (row["username"] or "") != username:
                    con.execute("UPDATE users SET username = ? WHERE user_id = ?",
                                (username, uid))
                    record_change(con, "name_history", uid, username,
                                  changed=True, seen_at=seen)
                if has_global and (row["global_name"] or None) != global_name:
                    con.execute("UPDATE users SET global_name = ? WHERE user_id = ?",
                                (global_name, uid))
                    if global_name:
                        record_change(con, "name_history", uid, None,
                                      {"global_name": global_name},
                                      changed=True, seen_at=seen)
            if avatar and (row is None or row["avatar"] != avatar):
                con.execute("UPDATE users SET avatar = ? WHERE user_id = ?", (avatar, uid))
                record_change(con, "avatar_history", uid, avatar,
                              changed=True, seen_at=seen)
            if nick and isinstance(message.channel, discord.GroupChannel):
                con.execute(
                    "INSERT OR REPLACE INTO nicks (user_id, guild_id, nick, updated)"
                    " VALUES (?, ?, ?, ?)",
                    (uid, str(message.channel.id), nick, time.time()),
                )
            con.commit()
        finally:
            con.close()

    # --- background workers ------------------------------------------
    def _queue_user(self, user_id: int):
        if user_id in self._queued:
            return
        # The REST profile lookup carries the real display name (global_name)
        # that discord.py-self drops; refresh at most every 5 minutes per user.
        if time.time() - self._fetched_at.get(user_id, 0) < 300:
            return
        self._queued.add(user_id)
        self._queue.put_nowait(user_id)

    async def _fetch_profile(self, uid):
        status, body = await api.request("GET", f"/users/{uid}", self.bot.http.token)
        if status != 200 or not isinstance(body, dict):
            return
        con = open_db()
        try:
            seen = now_iso()
            uid_s = str(uid)
            row = con.execute(
                "SELECT username, global_name, avatar, bio, banner, banner_color"
                " FROM users WHERE user_id = ?", (uid_s,)
            ).fetchone()
            if row is None:
                con.execute(
                    "INSERT INTO users (user_id, username, global_name, avatar, bio,"
                    " banner, first_seen, last_seen) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (uid_s, body.get("username"), body.get("global_name"),
                     body.get("avatar"), body.get("bio"), body.get("banner"),
                     seen, seen),
                )
                con.commit()
                return
            username = _text(body.get("username"))
            if username and (row["username"] or "") != username:
                con.execute("UPDATE users SET username = ? WHERE user_id = ?",
                            (username, uid_s))
                record_change(con, "name_history", uid_s, username,
                              changed=True, seen_at=seen)
            if "global_name" in body:
                global_name = body.get("global_name") or None
                if (row["global_name"] or None) != global_name:
                    con.execute("UPDATE users SET global_name = ? WHERE user_id = ?",
                                (global_name, uid_s))
                    if global_name:
                        record_change(con, "name_history", uid_s, None,
                                      {"global_name": global_name},
                                      changed=True, seen_at=seen)
            avatar = _text(body.get("avatar"))
            if avatar and (row["avatar"] or "") != avatar:
                con.execute("UPDATE users SET avatar = ? WHERE user_id = ?",
                            (avatar, uid_s))
                record_change(con, "avatar_history", uid_s, avatar,
                              changed=True, seen_at=seen)
            for key, table in (("bio", "bio_history"), ("banner", "banner_history")):
                value = body.get(key)
                if value and value != row[key]:
                    con.execute(f"UPDATE users SET {key} = ? WHERE user_id = ?",
                                (value, uid_s))
                    record_change(con, table, uid_s, value, changed=True, seen_at=seen)
            color = body.get("accent_color") or body.get("banner_color")
            if color is not None and str(color) != (row["banner_color"] or ""):
                con.execute("UPDATE users SET banner_color = ? WHERE user_id = ?",
                            (str(color), uid_s))
            con.execute("UPDATE users SET last_seen = ? WHERE user_id = ?", (seen, uid_s))
            con.commit()
        finally:
            con.close()

    @tasks.loop(seconds=1.4)
    async def _worker(self):
        """Fetch full profiles (names/avatar/bio/banner/color) for queued users."""
        try:
            uid = await self._queue.get()
        except asyncio.CancelledError:
            raise
        try:
            await self._fetch_profile(uid)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        finally:
            self._queued.discard(uid)
            self._fetched_at[uid] = time.time()

    @tasks.loop(minutes=60.0)
    async def _refresh_loop(self):
        """Re-queue known users for a profile refresh (Nevermore's refresh)."""
        if not self._tracking():
            return
        try:
            con = open_db()
            try:
                ids = [r[0] for r in con.execute("SELECT user_id FROM users").fetchall()]
            finally:
                con.close()
            for uid in ids[:200]:
                try:
                    self._queue_user(int(uid))
                except (TypeError, ValueError):
                    continue
        except Exception:
            pass

    @_refresh_loop.before_loop
    async def _before_refresh(self):
        await self.bot.wait_until_ready()

    async def _enrich_external(self, user_id, force: bool = False):
        """Fetch external username history and merge it; cached for EXTERNAL_TTL."""
        uid = str(user_id)
        con = open_db()
        try:
            if not force:
                row = con.execute(
                    "SELECT fetched_at FROM external_fetches WHERE user_id = ?", (uid,)
                ).fetchone()
                if row is not None:
                    try:
                        if time.time() - float(row[0]) < EXTERNAL_TTL:
                            return None
                    except (TypeError, ValueError):
                        pass
        finally:
            con.close()
        try:
            parsed = await fetch_external_history(uid)
        except Exception:
            parsed = None
        con = open_db()
        try:
            if parsed is None:
                con.execute(
                    "INSERT INTO external_fetches (user_id, provider, fetched_at, entries)"
                    " VALUES (?, '', ?, 0)"
                    " ON CONFLICT(user_id) DO UPDATE SET provider = '',"
                    " fetched_at = excluded.fetched_at, entries = 0",
                    (uid, time.time()),
                )
                con.commit()
                return None
            result = merge_external_history(con, uid, parsed)
            con.commit()
            result["provider"] = parsed.get("provider") or ""
            result["entries"] = len(parsed.get("entries") or [])
            return result
        finally:
            con.close()

    async def _load_history(self, uid: str):
        try:
            await self._enrich_external(uid)
        except Exception:
            pass
        latest = self._latest_row(int(uid))
        rows = self._user_history(int(uid))
        return latest, rows

    # --- commands -----------------------------------------------------
    @commands.group(name="history", aliases=["hist"], invoke_without_command=True,
                    description="Profile history — start tracking or view a user's log")
    async def history(self, ctx, *, target: str = ""):
        if not target:
            await ui.send(ctx, ui.history_menu(self._tracking(), DB_PATH.exists()))
            return
        uid, _ = parse_target(target)
        if not uid:
            await ui.send(ctx, ui.err("history <@user|id>"))
            return
        latest, rows = await self._load_history(uid)
        if not latest and not rows:
            await ui.send(ctx, ui.note(f"no recorded history for {uid} — turn on {ui.prefix()}history start"))
            return
        label = ((latest or {}).get("username") or uid)
        await ui.send(ctx, build_history_view(int(uid), label, latest, rows), 30)

    async def _category_menu(self, ctx, category: str, target: str):
        uid, page = parse_target(target)
        if not uid:
            await ui.send(ctx, ui.err(f"history {category} <@user|id> [page]"))
            return
        latest, rows = await self._load_history(uid)
        if not latest and not rows:
            await ui.send(ctx, ui.note(f"no recorded history for {uid}"))
            return
        text = build_category_menu(category, int(uid), latest, rows, page=page)
        await ui.send(ctx, text, 30)

    @history.command(name="names", aliases=["name"],
                     description="Username + display name history")
    async def history_names(self, ctx, *, target: str = ""):
        await self._category_menu(ctx, "names", target)

    @history.command(name="avatars", aliases=["avatar"],
                     description="Avatar history with URLs")
    async def history_avatars(self, ctx, *, target: str = ""):
        await self._category_menu(ctx, "avatars", target)

    @history.command(name="banners", aliases=["banner"],
                     description="Banner history with URLs")
    async def history_banners(self, ctx, *, target: str = ""):
        await self._category_menu(ctx, "banners", target)

    @history.command(name="bios", aliases=["bio"],
                     description="Bio history")
    async def history_bios(self, ctx, *, target: str = ""):
        await self._category_menu(ctx, "bios", target)

    @history.command(name="changes", aliases=["timeline"],
                     description="Chronological change timeline")
    async def history_changes(self, ctx, *, target: str = ""):
        await self._category_menu(ctx, "changes", target)

    @history.command(name="pull", description="Force-fetch external username history for a user")
    async def history_pull(self, ctx, *, target: str = ""):
        match = re.search(r"\d{5,25}", target or "")
        if not match:
            await ui.send(ctx, ui.err("history pull <@user|id>"))
            return
        uid = match.group(0)
        result = await self._enrich_external(uid, force=True)
        if result is None:
            await ui.send(ctx, ui.note(f"no external history found for {uid}"))
            return
        latest = self._latest_row(int(uid))
        lines = [
            f"provider {result.get('provider') or 'none'}",
            f"entries {result.get('entries', 0)}",
            f"new rows {result.get('inserted', 0)}",
        ]
        if latest:
            lines.append(f"username {latest.get('username') or 'none'}")
            lines.append(f"name {latest.get('global_name') or 'none'}")
        await ui.send(ctx, ui.panel(f"history pull · {uid}", lines), 20)

    def _latest_row(self, user_id: int):
        con = open_db()
        try:
            row = con.execute("SELECT * FROM users WHERE user_id = ?",
                              (str(user_id),)).fetchone()
            return dict(row) if row else None
        finally:
            con.close()

    def _user_history(self, user_id: int, limit: int = 200) -> list:
        con = open_db()
        try:
            rows = []
            # The standalone tracker's change log (epoch ts, kind/old/new) —
            # this is where pre-existing recorded data lives.
            cur = con.execute(
                "SELECT ts, kind, old, new FROM snapshots WHERE user_id = ?"
                " ORDER BY ts DESC LIMIT ?", (int(user_id), limit))
            for r in cur.fetchall():
                rows.append({"seen_at": fmt_ts(r[0]), "kind": r[1],
                             "old": r[2], "new": r[3]})
            # Recorded server nicknames
            cur = con.execute(
                "SELECT nick, updated, guild_id FROM nicks WHERE user_id = ?"
                " ORDER BY updated DESC LIMIT 20", (int(user_id),))
            for r in cur.fetchall():
                rows.append({"seen_at": fmt_ts(r[1]), "kind": f"nick@{r[2]}",
                             "old": "", "new": r[0]})
            # Nevermore-style extended tables (ISO ts)
            for table, kind in (("avatar_history", "avatar"), ("bio_history", "bio"),
                                ("banner_history", "banner"),
                                ("server_history", "server")):
                if table == "server_history":
                    cur = con.execute(
                        "SELECT seen_at, action, guild_name, guild_id FROM server_history"
                        " WHERE user_id = ? ORDER BY seen_at DESC LIMIT ?",
                        (str(user_id), limit))
                elif table == "banner_history":
                    cur = con.execute(
                        "SELECT seen_at, banner, banner_color FROM banner_history"
                        " WHERE user_id = ? ORDER BY seen_at DESC LIMIT ?",
                        (str(user_id), limit))
                else:
                    column = {"avatar_history": "avatar", "bio_history": "bio"}[table]
                    cur = con.execute(
                        f"SELECT seen_at, {column} FROM {table}"
                        " WHERE user_id = ? ORDER BY seen_at DESC LIMIT ?",
                        (str(user_id), limit))
                for row in cur.fetchall():
                    if table == "server_history":
                        rows.append({"seen_at": fmt_ts(row[0]), "kind": f"{kind}:{row[1]}",
                                     "old": row[2] or "", "new": row[3] or ""})
                    elif table == "banner_history":
                        # banner is the image hash; banner_color is a separate
                        # accent value — never label one as the other.
                        seen = fmt_ts(row[0])
                        rows.append({"seen_at": seen, "kind": "banner",
                                     "old": "", "new": row[1] or ""})
                        if row[2]:
                            rows.append({"seen_at": seen, "kind": "banner_color",
                                         "old": "", "new": row[2]})
                    else:
                        rows.append({"seen_at": fmt_ts(row[0]), "kind": kind, "old": "",
                                     "new": row[1] or ""})
            # name_history: only emit real transitions per column (the old
            # gateway hook wrote the same username on every message).
            for column, kind in (("username", "username"),
                                 ("global_name", "global_name")):
                cur = con.execute(
                    "SELECT seen_at, val FROM ("
                    f" SELECT seen_at, id, {column} AS val,"
                    f" LAG({column}) OVER (ORDER BY seen_at, id) AS prev"
                    f" FROM name_history WHERE user_id = ?"
                    f" AND {column} IS NOT NULL AND {column} != ''"
                    ") WHERE prev IS NULL OR prev != val"
                    " ORDER BY seen_at DESC, id DESC LIMIT ?",
                    (str(user_id), limit))
                for row in cur.fetchall():
                    rows.append({"seen_at": fmt_ts(row[0]), "kind": kind,
                                 "old": "", "new": row[1] or ""})
            # Chronological pass: drop repeated writes and fill in the old
            # value from the previous recorded value of the same kind.
            rows.sort(key=lambda r: r["seen_at"])
            last_by_kind = {}
            merged = []
            for r in rows:
                kind = r["kind"]
                old = _text(r.get("old"))
                new = _text(r.get("new"))
                if not new:
                    continue
                if not old:
                    prev = last_by_kind.get(kind)
                    if prev == new:
                        continue
                    if prev:
                        r = dict(r, old=prev)
                last_by_kind[kind] = new
                merged.append(r)
            merged.reverse()
            return merged[:limit]
        finally:
            con.close()

    @history.command(name="start", description="Start tracking profiles into tracker/history.db")
    async def history_start(self, ctx):
        store.update_section("history", {"tracking": True})
        if not self._worker.is_running():
            self._worker.start()
        # Prime with everyone currently cached so history starts populated.
        for member in list(self.bot.get_all_members())[:100]:
            self._queue_user(member.id)
        await ui.send(ctx, ui.ok("history tracking on — writing to tracker/history.db"))

    @history.command(name="stop", description="Stop passive profile tracking")
    async def history_stop(self, ctx):
        store.update_section("history", {"tracking": False})
        if self._worker.is_running():
            self._worker.cancel()
        await ui.send(ctx, ui.ok("history tracking off — existing records kept"))

    @history.command(name="status", description="Show tracker status")
    async def history_status(self, ctx):
        con = open_db()
        try:
            users = con.execute("SELECT COUNT(*) FROM users").fetchone()[0]
            snaps = con.execute("SELECT COUNT(*) FROM snapshots").fetchone()[0]
            nicks = con.execute("SELECT COUNT(*) FROM nicks").fetchone()[0]
            names = con.execute("SELECT COUNT(*) FROM name_history").fetchone()[0]
            avatars = con.execute("SELECT COUNT(*) FROM avatar_history").fetchone()[0]
            bios = con.execute("SELECT COUNT(*) FROM bio_history").fetchone()[0]
            banners = con.execute("SELECT COUNT(*) FROM banner_history").fetchone()[0]
            servers = con.execute("SELECT COUNT(*) FROM server_history").fetchone()[0]
            latest = con.execute(
                "SELECT MAX(ts) FROM snapshots").fetchone()[0]
        finally:
            con.close()
        watch = read_watchlist()
        lines = [
            f"tracking {'on' if self._tracking() else 'off'}",
            f"users {users} · changes {snaps} · nicks {nicks}",
            f"names {names} · avatars {avatars} · bios {bios}",
            f"banners {banners} · servers {servers}",
            f"last recorded {fmt_ts(latest) if latest else 'never'}",
            f"queued {len(self._queued)}",
            f"watchlist {len(watch) or 'everyone'}",
        ]
        await ui.send(ctx, ui.panel("history status", lines))

    @history.command(name="watch", description="Only track these users (id, comma separated)")
    async def history_watch(self, ctx, *, ids: str = ""):
        new = {int(x) for x in ids.replace(",", " ").split() if x.strip().isdigit()}
        if not new:
            await ui.send(ctx, ui.err("history watch <id> [id...]"))
            return
        existing = read_watchlist()
        existing |= new
        WATCH_FILE.parent.mkdir(parents=True, exist_ok=True)
        WATCH_FILE.write_text("\n".join(str(i) for i in sorted(existing)) + "\n")
        await ui.send(ctx, ui.ok(f"watching {len(existing)} user(s)"))

    @history.command(name="unwatch", description="Remove a user from the watchlist")
    async def history_unwatch(self, ctx, *, ids: str = ""):
        drop = {int(x) for x in ids.replace(",", " ").split() if x.strip().isdigit()}
        existing = read_watchlist() - drop
        WATCH_FILE.write_text("\n".join(str(i) for i in sorted(existing)) + "\n")
        await ui.send(ctx, ui.ok(f"watchlist now {len(existing)} user(s)"))

    @history.command(name="watchlist", description="Show the watchlist")
    async def history_watchlist(self, ctx):
        watch = sorted(read_watchlist())
        await ui.send(ctx, ui.panel("watchlist", [str(i) for i in watch[:20]] or ["everyone"]))

    @commands.command(name="histsnipe", aliases=["hs"], description="Last deleted message (history buffer)")
    async def histsnipe(self, ctx, channel_id: int = None):
        cid = channel_id or ctx.channel.id
        entry = self._snipe_cache.get(cid)
        if not entry:
            await ui.send(ctx, ui.note("nothing deleted in this channel yet"))
            return
        author = entry.get("author") or str(entry.get("author_id"))
        lines = [f"author {author}", f"time {entry.get('time')}",
                 f"content {entry.get('content', '')[:300]}"]
        await ui.send(ctx, ui.panel("hist snipe", lines), 15)

    @commands.command(name="histedit", aliases=["he"], description="Last pre-edit message (history buffer)")
    async def histedit(self, ctx, channel_id: int = None):
        cid = channel_id or ctx.channel.id
        entry = self._esnipe_cache.get(cid)
        if not entry:
            await ui.send(ctx, ui.note("no edits recorded for this channel"))
            return
        lines = [f"author {entry.get('author')}", f"time {entry.get('time')}",
                 f"before {entry.get('before', '')[:300]}",
                 f"after {entry.get('after', '')[:300]}"]
        await ui.send(ctx, ui.panel("hist edit", lines), 15)

    # --- db tools -----------------------------------------------------
    @commands.group(name="db", invoke_without_command=True, description="tracker/history.db tools")
    async def db(self, ctx):
        await ui.send(ctx, ui.panel("db", [
            "info · file size, schema",
            "stats · row counts per table",
            "user <@u> · raw record",
            "search <text> · scan history values",
            "top [n] · most recorded users",
        ]))

    @db.command(name="info", description="Database file info")
    async def db_info(self, ctx):
        exists = DB_PATH.exists()
        size = f"{DB_PATH.stat().st_size / 1024:.1f} KB" if exists else "missing"
        tables = []
        if exists:
            con = open_db()
            try:
                tables = [r[0] for r in con.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
            finally:
                con.close()
        lines = [f"path {DB_PATH}", f"size {size}", f"tables {', '.join(tables) or '-'}"]
        await ui.send(ctx, ui.panel("db info", lines))

    @db.command(name="stats", description="Row counts per table")
    async def db_stats(self, ctx):
        con = open_db()
        try:
            tables = [r[0] for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
            lines = [f"{t} {con.execute(f'SELECT COUNT(*) FROM {t}').fetchone()[0]}"
                     for t in sorted(tables)]
        finally:
            con.close()
        await ui.send(ctx, ui.panel("db stats", lines), 12)

    @db.command(name="user", description="Raw stored record for a user")
    async def db_user(self, ctx, user: discord.User = None):
        if user is None:
            await ui.send(ctx, ui.err("db user <@user|id>"))
            return
        con = open_db()
        try:
            row = con.execute("SELECT * FROM users WHERE user_id = ?", (str(user.id),)).fetchone()
        finally:
            con.close()
        if row is None:
            await ui.send(ctx, ui.note(f"{user} not in db — say something while tracking is on"))
            return
        lines = [f"{k} {row[k]}" for k in row.keys() if row[k] not in (None, "")]
        await ui.send(ctx, ui.panel(f"db · {user}", lines), 15)

    @db.command(name="search", description="Search recorded history values")
    async def db_search(self, ctx, *, term: str = ""):
        if not term:
            await ui.send(ctx, ui.err("db search <text>"))
            return
        like = f"%{term}%"
        hits = []
        con = open_db()
        try:
            for table, column in (("users", "username"), ("users", "global_name"),
                                  ("name_history", "username"), ("bio_history", "bio")):
                cur = con.execute(
                    f"SELECT user_id, {column} FROM {table} WHERE {column} LIKE ? LIMIT 10",
                    (like,))
                hits.extend(f"{table}: {r[0]} {r[1]}" for r in cur.fetchall())
        finally:
            con.close()
        await ui.send(ctx, ui.panel(f"search '{term}'", hits[:15] or ["no matches"]), 15)

    @db.command(name="top", description="Most recorded users")
    async def db_top(self, ctx, n: int = 10):
        con = open_db()
        try:
            cur = con.execute(
                "SELECT user_id, COUNT(*) AS c FROM snapshots GROUP BY user_id"
                " ORDER BY c DESC LIMIT ?", (max(1, min(n, 25)),))
            lines = [f"{r[0]} · {r[1]} changes" for r in cur.fetchall()]
        finally:
            con.close()
        await ui.send(ctx, ui.panel("most recorded", lines or ["no snapshots"]), 12)


def setup(bot):
    bot.add_cog(History(bot))
