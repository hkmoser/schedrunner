#!/usr/bin/env python3
"""
notifications_export.py — Archive macOS notifications to Google Drive.

Reads the Notification Center database kept by usernoted and writes every new
notification to one Markdown file per day:

    My Drive/Private/Notifications/2026-11-29.md

    # Notifications — Sunday, November 29, 2026

    **08:14:02 · Chase** — Purchase alert
    $42.10 at Cafe

Notification Center isn't an archive: a notification is deleted from the
database when it's cleared (on the Mac or the iPhone) or withdrawn by its app.
So this runs continuously with --watch; install_notifications_launchagent.sh
keeps it running.

Messages and WhatsApp are skipped (their exporters already have everything),
and one-time sign-in codes are replaced with "[code hidden]".

Every field (bundle ID, thread, UUID) is kept in a JSON Lines copy of each day
in ~/.notifications_export/days/. That copy is the source of truth: the Drive
files are rendered from it and rewritten whole, which works even when Drive has
made a file online-only.

Usage:
    python3 notifications_export.py              # export new notifications
    python3 notifications_export.py --probe      # show what's in the database (writes nothing)
    python3 notifications_export.py --dry-run    # print what would be written
    python3 notifications_export.py --db PATH    # read a different database file

Needs Full Disk Access, same as the Messages export.
"""

import argparse
import fcntl
import json
import os
import plistlib
import re
import sqlite3
import subprocess
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import export_messages as em
from export_messages import log, drive_replace

# ── Configuration ──────────────────────────────────────────────────────────────
# Where usernoted keeps its database. The first one that exists is used.
# NOTIFICATIONS_DB (env) or --db overrides this.
DB_CANDIDATES = [
    Path.home() / "Library/Group Containers/group.com.apple.usernoted/db2/db",
]


def _legacy_db() -> Path | None:
    """Pre-Sequoia location, under the per-user temp folder."""
    try:
        out = subprocess.run(["getconf", "DARWIN_USER_DIR"],
                             capture_output=True, text=True).stdout.strip()
    except OSError:
        return None
    return Path(out) / "com.apple.notificationcenter/db2/db" if out else None


WORK_DIR    = Path.home() / ".notifications_export"
STATE_FILE  = WORK_DIR / "state.json"
LOCAL_DAYS  = WORK_DIR / "days"
TMP_DB      = Path("/tmp/notifications_export_db.sqlite")
CONFIG_FILE = Path.home() / ".notifications_export_config.json"
OUTPUT_SUBPATH = "My Drive/Private/Notifications"

# Bump when the Drive files' format changes: the next run rewrites every day.
#   2: Markdown (.md) instead of JSON Lines (.jsonl)
DRIVE_FORMAT = 2

# Already archived in full by export_messages.py / whatsapp_export.py.
# Add more in ~/.notifications_export_config.json: {"skip_apps": ["com.example.app"]}
SKIP_APPS = {
    "com.apple.MobileSMS",      # Messages
    "com.apple.iChat",          # Messages (older macOS)
    "net.whatsapp.WhatsApp",    # WhatsApp (App Store app, and the iPhone app)
    "desktop.WhatsApp",         # WhatsApp (older desktop app)
    "WhatsApp",
}

APPLE_EPOCH = em.APPLE_EPOCH


# ── 2FA code masking ───────────────────────────────────────────────────────────
# Only notifications that look like they're about signing in get masked, so
# order numbers, prices and the like in other notifications are left alone.
CODE_CONTEXT = re.compile(
    r"\b(codes?|passcode|verification|verify|otp|one[- ]?time|2fa|two[- ]factor|"
    r"mfa|security|authenticat\w*|log ?in|sign[- ]?in|pin)\b", re.I)

# 4-8 digits, or 3+3 split by a space or dash ("123 456"), optionally with a
# short letter prefix ("G-123456"). Not part of a longer number, phone number,
# price or decimal.
CODE = re.compile(
    r"(?<![\w$€£+])(?<!\d[ -])(?<!\d[.,])"
    r"(?:[A-Z]{1,3}-)?(?:\d{4,8}|\d{3}[ -]\d{3})"
    r"(?![.,]?\d)(?![ -]\d)(?!\w)")

DATE_BEFORE = re.compile(
    r"(,|\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)\w*\.?(\s+\d{1,2})?,?)\s*$", re.I)

CODE_MASK = "[code hidden]"


def mask_codes(text: str) -> str:
    def repl(m: re.Match) -> str:
        s = m.group(0)
        # A year in a date ("Nov 29, 2026") isn't a code.
        if re.fullmatch(r"(19|20)\d\d", s) and DATE_BEFORE.search(text[:m.start()]):
            return s
        return CODE_MASK
    return CODE.sub(repl, text)


def mask_notification(n: dict) -> dict:
    """Mask sign-in codes in title/subtitle/body. Adds "masked": true if any were."""
    fields = ("title", "subtitle", "body")
    if not CODE_CONTEXT.search(" ".join(n.get(f, "") for f in fields)):
        return n
    out = dict(n)
    for f in fields:
        out[f] = mask_codes(n.get(f, ""))
    if any(out[f] != n.get(f, "") for f in fields):
        out["masked"] = True
    return out


# ── Reading the database ───────────────────────────────────────────────────────
def find_db(override: str | None) -> Path:
    if override:
        return Path(override).expanduser()
    if os.environ.get("NOTIFICATIONS_DB"):
        return Path(os.environ["NOTIFICATIONS_DB"]).expanduser()
    candidates = list(DB_CANDIDATES)
    legacy = _legacy_db()
    if legacy:
        candidates.append(legacy)
    for p in candidates:
        try:
            if p.exists():
                return p
        except PermissionError:
            return p   # exists but blocked: ensure_readable() says so
    return candidates[0]


def ensure_readable(db: Path) -> None:
    """Exit 1 if the database is missing, 2 if macOS blocks it (Full Disk Access)."""
    try:
        with open(db, "rb") as f:
            f.read(16)
    except FileNotFoundError:
        log(f"ERROR: Notification Center database not found at {db}.")
        log("       Run with --probe on the Mac to check, or point --db / "
            "NOTIFICATIONS_DB at the right file.")
        sys.exit(1)
    except PermissionError:
        log("ERROR: cannot read the Notification Center database — macOS blocks it "
            "without Full Disk Access. Grant FDA to whatever starts this job.")
        log("       Nothing was exported. See README → Full Disk Access.")
        sys.exit(2)
    except OSError as e:
        log(f"ERROR: cannot read the Notification Center database: {e}")
        sys.exit(2)


def open_snapshot(db: Path) -> sqlite3.Connection:
    """Copy the live DB (journal included) to /tmp and open the copy."""
    em.snapshot_db(db, TMP_DB)
    conn = sqlite3.connect(TMP_DB)
    conn.row_factory = sqlite3.Row
    return conn


def _unarchive(obj):
    """Turn an NSKeyedArchiver plist into plain dicts/lists/strings."""
    objects = obj["$objects"]

    def resolve(v, depth=0):
        if depth > 50:
            return None
        if isinstance(v, plistlib.UID):
            v = objects[v.data]
            if v == "$null":
                return None
        if isinstance(v, dict):
            if "NS.keys" in v and "NS.objects" in v:
                return {resolve(k, depth + 1): resolve(o, depth + 1)
                        for k, o in zip(v["NS.keys"], v["NS.objects"])}
            if "NS.objects" in v:
                return [resolve(o, depth + 1) for o in v["NS.objects"]]
            if "NS.string" in v:
                return v["NS.string"]
            if "NS.time" in v:
                return v["NS.time"]
            return {k: resolve(x, depth + 1) for k, x in v.items() if k != "$class"}
        if isinstance(v, list):
            return [resolve(o, depth + 1) for o in v]
        return v

    return resolve(obj["$top"].get("root", next(iter(obj["$top"].values()))))


def decode_data(blob: bytes | None) -> dict:
    """The record's plist as a dict ({} if it can't be read)."""
    if not blob:
        return {}
    try:
        obj = plistlib.loads(blob)
    except Exception:
        return {}
    if isinstance(obj, dict) and "$archiver" in obj:
        try:
            obj = _unarchive(obj)
        except Exception:
            return {}
    return obj if isinstance(obj, dict) else {}


def _text(v) -> str:
    if v is None:
        return ""
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return str(v).strip()


def _first(d: dict, *keys):
    for k in keys:
        if d.get(k) not in (None, ""):
            return d[k]
    return None


def apple_time(v) -> datetime | None:
    if isinstance(v, datetime):
        return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v
    if isinstance(v, (int, float)) and v > 0:
        return datetime.fromtimestamp(v + APPLE_EPOCH, tz=timezone.utc)
    return None


def table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def read_records(conn: sqlite3.Connection) -> list[dict]:
    """Every notification in the database, oldest first, decoded."""
    rcols = table_columns(conn, "record")
    if not rcols:
        raise RuntimeError("no 'record' table — the database layout has changed; "
                           "run --probe and share the output")
    acols = table_columns(conn, "app")
    has_app = "app_id" in rcols and {"app_id", "identifier"} <= acols

    want = [c for c in ("rec_id", "uuid", "data", "delivered_date", "request_date")
            if c in rcols]
    sel = ", ".join(f"r.{c}" for c in want)
    if has_app:
        sql = (f"SELECT {sel}, a.identifier AS bundle_id FROM record r "
               f"LEFT JOIN app a ON a.app_id = r.app_id")
    else:
        sql = f"SELECT {sel}, NULL AS bundle_id FROM record r"
    if "rec_id" in rcols:
        sql += " ORDER BY r.rec_id"

    out = []
    for row in conn.execute(sql):
        keys = row.keys()
        data = decode_data(row["data"] if "data" in keys else None)
        req = data.get("req") if isinstance(data.get("req"), dict) else data

        uuid = row["uuid"] if "uuid" in keys else None
        if isinstance(uuid, bytes):
            uuid = uuid.hex() if len(uuid) == 16 else uuid.decode("utf-8", "replace")
        uuid = _text(uuid or data.get("uuid"))
        if isinstance(data.get("uuid"), bytes) and not uuid:
            uuid = data["uuid"].hex()
        if not uuid and "rec_id" in keys:
            uuid = f"rec-{row['rec_id']}"

        when = None
        for k in ("delivered_date", "request_date"):
            if k in keys and row[k]:
                when = apple_time(row[k])
                break
        when = when or apple_time(data.get("date")) or apple_time(req.get("date"))

        n = {
            "when": when,
            "bundle_id": _text(row["bundle_id"] or data.get("app")),
            "title": _text(_first(req, "titl", "title")),
            "subtitle": _text(_first(req, "subt", "subtitle")),
            "body": _text(_first(req, "body", "message")),
            "uuid": uuid,
            "rec_id": row["rec_id"] if "rec_id" in keys else None,
        }
        thread = _text(_first(req, "thre", "threadIdentifier"))
        if thread:
            n["thread"] = thread
        out.append(n)
    return out


# ── App names ──────────────────────────────────────────────────────────────────
# macOS's own agents ("_system_center_:com.apple.x") have no app a person would
# recognise, so they get a plain name.
SYSTEM_AGENT_NAMES = {
    "com.apple.tmhelperagent": "Time Machine",
    "com.apple.diskarbitration.diskarbitrationagent": "Disks",
}

APP_FOLDERS = [
    Path("/Applications"), Path("/Applications/Utilities"),
    Path("/System/Applications"), Path("/System/Applications/Utilities"),
    Path.home() / "Applications", Path("/System/Library/CoreServices"),
]
_installed: dict[str, str] | None = None


def installed_apps() -> dict[str, str]:
    """{lowercased bundle ID: display name} for apps in the usual folders."""
    global _installed
    if _installed is None:
        _installed = {}
        for folder in APP_FOLDERS:
            try:
                apps = list(folder.glob("*.app"))
            except OSError:
                continue
            for app in apps:
                try:
                    with open(app / "Contents/Info.plist", "rb") as f:
                        p = plistlib.load(f)
                except Exception:
                    continue
                bid = p.get("CFBundleIdentifier")
                name = p.get("CFBundleDisplayName") or p.get("CFBundleName") or app.stem
                if bid:
                    _installed.setdefault(str(bid).lower(), str(name))
    return _installed


def _spotlight_name(bundle_id: str) -> str | None:
    try:
        res = subprocess.run(
            ["mdfind", f'kMDItemCFBundleIdentifier == "{bundle_id}"c'],
            capture_output=True, text=True, timeout=10)
    except Exception:
        return None
    for line in res.stdout.splitlines():
        try:
            with open(Path(line) / "Contents/Info.plist", "rb") as f:
                p = plistlib.load(f)
        except Exception:
            continue
        name = p.get("CFBundleDisplayName") or p.get("CFBundleName")
        if name:
            return str(name)
    return None


def lookup_app_name(bundle_id: str) -> str:
    """The app's display name, else a guess from the bundle ID.

    Tries the app folders first (Tahoe lowercases the IDs it stores, so they're
    compared ignoring case), then Spotlight for apps installed elsewhere.
    """
    if not bundle_id:
        return "Unknown app"
    system = bundle_id.startswith("_system_center_:")
    bundle_id = bundle_id.split(":", 1)[-1] if system else bundle_id
    if bundle_id.lower() in SYSTEM_AGENT_NAMES:
        return SYSTEM_AGENT_NAMES[bundle_id.lower()]
    if sys.platform == "darwin":
        name = installed_apps().get(bundle_id.lower()) or _spotlight_name(bundle_id)
        if name:
            return name
    if system:
        return "macOS"
    # Apps mirrored from an iPhone aren't installed here: use the ID's last part.
    parts = [p for p in bundle_id.split(".")
             if p.lower() not in {"app", "ios", "iphone", "mobile", "client", "com", "net", "org"}]
    tail = parts[-1] if parts else bundle_id
    return tail[:1].upper() + tail[1:]


# ── State ──────────────────────────────────────────────────────────────────────
def load_state() -> dict:
    try:
        s = json.loads(STATE_FILE.read_text())
    except (OSError, ValueError):
        s = {}
    s.setdefault("seen", {})
    if isinstance(s["seen"], list):   # older state: just the IDs
        s["seen"] = {u: None for u in s["seen"]}
    s.setdefault("pending_days", [])
    s.setdefault("app_names", {})
    return s


def save_state(state: dict) -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    os.replace(tmp, STATE_FILE)


def load_skip_apps() -> set[str]:
    skip = {b.lower() for b in SKIP_APPS}
    try:
        cfg = json.loads(CONFIG_FILE.read_text())
        skip |= {str(b).lower() for b in cfg.get("skip_apps", [])}
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log(f"Note: couldn't read {CONFIG_FILE} ({e}); using the default skip list.")
    return skip


def is_skipped(bundle_id: str, skip: set[str]) -> bool:
    """Bundle IDs are matched ignoring case: Tahoe stores them lowercased."""
    return (bundle_id or "").lower() in skip


# ── Output ─────────────────────────────────────────────────────────────────────
def to_line(n: dict, app_name: str) -> dict:
    """The JSON object written for one notification (local time, key order fixed)."""
    when = n["when"].astimezone() if n["when"] else None
    line = {
        "time": when.isoformat(timespec="seconds") if when else None,
        "app": app_name,
        "bundle_id": n["bundle_id"],
        "title": n["title"],
        "subtitle": n["subtitle"],
        "body": n["body"],
    }
    if n.get("thread"):
        line["thread"] = n["thread"]
    if n.get("masked"):
        line["masked"] = True
    line["uuid"] = n["uuid"]
    return line


def day_of(line: dict) -> str:
    return line["time"][:10] if line.get("time") else "undated"


def append_local(day: str, lines: list[dict]) -> str:
    """Add lines to the local day file, keep it in time order, return its text."""
    LOCAL_DAYS.mkdir(parents=True, exist_ok=True)
    path = LOCAL_DAYS / f"{day}.jsonl"
    existing = []
    if path.exists():
        for raw in path.read_text(encoding="utf-8").splitlines():
            try:
                existing.append(json.loads(raw))
            except ValueError:
                pass
    have = {e.get("uuid") for e in existing}
    merged = existing + [l for l in lines if l["uuid"] not in have]
    merged.sort(key=lambda l: l.get("time") or "")
    text = "".join(json.dumps(l, ensure_ascii=False) + "\n" for l in merged)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return text


def render_markdown(day: str, lines: list[dict]) -> str:
    """One day's notifications as the Markdown written to Drive."""
    try:
        d = datetime.strptime(day, "%Y-%m-%d")
        heading = f"{d:%A, %B} {d.day}, {d.year}"
    except ValueError:
        heading = day
    out = [f"# Notifications — {heading}", ""]
    for l in lines:
        clock = l["time"][11:19] if l.get("time") else "--:--:--"
        title = l.get("title") or ("Voicemail" if l.get("bundle_id") == "com.apple.mobilephone" else "")
        head = f"**{clock} · {l.get('app') or 'Unknown app'}**"
        out.append(f"{head} — {title}" if title else head)
        for text in (l.get("subtitle"), l.get("body")):
            # Blank lines inside a body would split the entry in two.
            text = "\n".join(x for x in (text or "").splitlines() if x.strip())
            if text:
                out.append(text)
        out.append("")
    return "\n".join(out)


def read_local_day(day: str) -> list[dict]:
    path = LOCAL_DAYS / f"{day}.jsonl"
    lines = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        try:
            lines.append(json.loads(raw))
        except ValueError:
            pass
    return lines


def local_days() -> list[str]:
    return sorted(p.stem for p in LOCAL_DAYS.glob("*.jsonl")) if LOCAL_DAYS.is_dir() else []


def upload_days(days: list[str]) -> list[str]:
    """Rewrite these days' Drive files from the local copies. Returns days that failed."""
    if not days:
        return []
    try:
        out_dir = em.find_drive_dir(OUTPUT_SUBPATH)
    except RuntimeError as e:
        log(f"ERROR: {e} Kept locally; will upload next run.")
        return list(days)
    em.enable_dataless_materialization()
    failed = []
    for day in sorted(days):
        if not (LOCAL_DAYS / f"{day}.jsonl").exists():
            continue
        try:
            drive_replace(out_dir / f"{day}.md", render_markdown(day, read_local_day(day)))
            # The older JSON Lines version of this day, if there is one.
            (out_dir / f"{day}.jsonl").unlink(missing_ok=True)
        except OSError as e:
            log(f"  {day}.md: couldn't write to Drive ({e}); will retry next run.")
            failed.append(day)
    return failed


# ── Commands ───────────────────────────────────────────────────────────────────
def probe(db: Path) -> None:
    """Print the database layout and a few masked samples, to check a new macOS."""
    print(f"Database: {db}")
    ensure_readable(db)
    conn = open_snapshot(db)
    tables = [r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name")]
    print("\nTables:")
    for t in tables:
        n = conn.execute(f'SELECT COUNT(*) FROM "{t}"').fetchone()[0]
        print(f"  {t} ({n} rows): {', '.join(sorted(table_columns(conn, t)))}")

    records = read_records(conn)
    skip = load_skip_apps()
    counts: dict[str, int] = {}
    for r in records:
        counts[r["bundle_id"]] = counts.get(r["bundle_id"], 0) + 1
    print(f"\nNotifications by app ({len(records)} total):")
    for b, c in sorted(counts.items(), key=lambda x: -x[1]):
        print(f"  {c:5}  {b or '(unknown)'}{'   [skipped]' if is_skipped(b, skip) else ''}")

    if "record" in tables and "data" in table_columns(conn, "record"):
        row = conn.execute("SELECT data FROM record ORDER BY rowid DESC LIMIT 1").fetchone()
        if row:
            d = decode_data(row["data"])
            print(f"\nPlist keys in the newest record: {sorted(d)}")
            if isinstance(d.get("req"), dict):
                print(f"  req keys: {sorted(d['req'])}")

    print("\nNewest 3 (as they'd be written, body cut to 60 chars):")
    for r in [r for r in records if not is_skipped(r["bundle_id"], skip)][-3:]:
        r = mask_notification(r)
        line = to_line(r, r["bundle_id"])
        line["body"] = line["body"][:60]
        print("  " + json.dumps(line, ensure_ascii=False))
    conn.close()
    TMP_DB.unlink(missing_ok=True)


# ── Tracking removals and misses ───────────────────────────────────────────────
def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts).astimezone().isoformat(timespec="seconds")


def track_changes(state: dict, records: list[dict], now: float) -> list[dict]:
    """Events for notifications that left the database, or never got read.

    removed: was in the database last run and isn't now (cleared on the iPhone,
      withdrawn by its app, or trimmed). lifetime_s is from delivery until this
      run noticed, so it's at most one poll interval long.
    missed: record numbers that appeared and disappeared between two runs, so
      their contents were never read. A number SQLite reuses can hide a miss
      (when the newest notification is deleted), so this can undercount.

    Updates state["max_rec"].
    """
    events = []
    current = {r["uuid"] for r in records}
    for uuid, info in state["seen"].items():
        if uuid in current or not info:
            continue
        events.append({"event": "removed", "time": _iso(now), "app": info.get("app"),
                       "lifetime_s": round(now - info["t"]) if info.get("t") else None})

    ids = {r["rec_id"] for r in records if isinstance(r.get("rec_id"), int)}
    top = max(ids, default=0)
    if isinstance(state.get("max_rec"), int) and top > state["max_rec"]:
        missed = sorted(set(range(state["max_rec"] + 1, top + 1)) - ids)
        if missed:
            events.append({"event": "missed", "time": _iso(now),
                           "count": len(missed), "rec_ids": missed[:50]})
    if any(isinstance(r.get("rec_id"), int) for r in records) or not records:
        state["max_rec"] = top
    return events


def write_events(events: list[dict]) -> None:
    if not events:
        return
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    with open(WORK_DIR / "events.jsonl", "a", encoding="utf-8") as f:
        for e in events:
            f.write(json.dumps(e, ensure_ascii=False) + "\n")


def _fmt_secs(s: float) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if s >= size:
            return f"{s / size:.1f}{unit}"
    return f"{s:.0f}s"


def stats() -> None:
    """Summarise ~/.notifications_export/events.jsonl: how long notifications last, and any misses."""
    removed, missed = [], 0
    try:
        lines = (WORK_DIR / "events.jsonl").read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        lines = []
    for raw in lines:
        try:
            e = json.loads(raw)
        except ValueError:
            continue
        if e.get("event") == "removed" and e.get("lifetime_s") is not None:
            removed.append(e)
        elif e.get("event") == "missed":
            missed += e.get("count", 0)
    since = json.loads(lines[0]).get("time", "?") if lines else "-"
    print(f"Since {since}:")
    print(f"  Missed (came and went between checks): {missed}")
    print(f"  Removed from Notification Center: {len(removed)}")
    if not removed:
        return
    life = sorted(e["lifetime_s"] for e in removed)
    print(f"  Time in Notification Center before removal: "
          f"median {_fmt_secs(life[len(life) // 2])}, shortest {_fmt_secs(life[0])}")
    for label, limit in (("10 seconds", 10), ("1 minute", 60), ("10 minutes", 600),
                         ("1 hour", 3600), ("1 day", 86400)):
        n = sum(1 for x in life if x <= limit)
        print(f"    gone within {label:>10}: {n:5}  ({100 * n / len(life):.0f}%)")
    by_app: dict[str, list[int]] = {}
    for e in removed:
        by_app.setdefault(e.get("app") or "?", []).append(e["lifetime_s"])
    print("  By app (count, median):")
    for app, xs in sorted(by_app.items(), key=lambda x: -len(x[1])):
        xs.sort()
        print(f"    {len(xs):5}  {_fmt_secs(xs[len(xs) // 2]):>6}  {app}")


# ── Export ─────────────────────────────────────────────────────────────────────
@contextmanager
def export_lock():
    """One export at a time, so a manual run can't collide with --watch."""
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    with open(WORK_DIR / "lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def export(db: Path, dry_run: bool = False) -> int:
    with export_lock():
        return _export(db, dry_run)


def _export(db: Path, dry_run: bool) -> int:
    global _installed
    _installed = None   # pick up apps installed since the last run
    ensure_readable(db)
    state = load_state()
    skip = load_skip_apps()
    seen = set(state["seen"])

    conn = open_snapshot(db)
    try:
        records = read_records(conn)
    finally:
        conn.close()
        TMP_DB.unlink(missing_ok=True)

    new = [r for r in records if r["uuid"] not in seen and not is_skipped(r["bundle_id"], skip)]
    by_day: dict[str, list[dict]] = {}
    for r in new:
        b = r["bundle_id"]
        if b not in state["app_names"]:
            state["app_names"][b] = lookup_app_name(b)
        line = to_line(mask_notification(r), state["app_names"][b])
        by_day.setdefault(day_of(line), []).append(line)

    if dry_run:
        for day, lines in sorted(by_day.items()):
            print(f"── {day}.md (new entries only) ──")
            print(render_markdown(day, lines))
        log(f"Dry run: {len(new)} new notification(s); nothing written.")
        return 0

    for day, lines in by_day.items():
        append_local(day, lines)

    now = time.time()
    events = track_changes(state, records, now)
    write_events(events)
    for e in events:
        if e["event"] == "missed":
            log(f"WARNING: {e['count']} notification(s) were deleted before they "
                f"could be read (record {', '.join(map(str, e['rec_ids'][:10]))}).")

    # Everything in the database is now handled (written or skipped). Only what's
    # still there is remembered: once usernoted deletes a notification it never
    # comes back, so this stays as small as the database.
    state["seen"] = {
        r["uuid"]: state["seen"].get(r["uuid"]) or
                   {"t": r["when"].timestamp() if r["when"] else now, "app": r["bundle_id"]}
        for r in records}
    pending = set(state["pending_days"]) | set(by_day)
    upgrading = state.get("drive_format") != DRIVE_FORMAT
    if upgrading:
        pending |= set(local_days())   # rewrite every day in the new format
    pending = sorted(pending)
    state["pending_days"] = pending
    save_state(state)

    failed = upload_days(pending)
    state["pending_days"] = failed
    if upgrading and not failed:
        state["drive_format"] = DRIVE_FORMAT
        if len(pending) > len(by_day):
            log(f"Rewrote {len(pending)} day file(s) on Drive as Markdown.")
    save_state(state)

    if not new and not failed:
        return 0   # runs on every database change: keep the log quiet
    skipped = sum(1 for r in records if r["uuid"] not in seen and is_skipped(r["bundle_id"], skip))
    log(f"{len(new)} new notification(s) across {len(by_day)} day file(s)"
        f"{f', {skipped} skipped (Messages/WhatsApp etc.)' if skipped else ''}"
        f"{f'; {len(failed)} day file(s) waiting to upload' if failed else ''}.")
    return 1 if failed else 0


# ── Watch mode ─────────────────────────────────────────────────────────────────
FULL_CHECK_SECS = 300   # export anyway this often, whatever the files say
RETRY_SECS = 60         # retry uploads / an unreadable database this often


def watch(db: Path, interval: float = 2.0, max_loops: int | None = None,
          sleep=time.sleep) -> None:
    """Export whenever the database files change. Runs until stopped.

    Checks the size and modified time of the database and its journal every
    `interval` seconds. That's cheap, and unlike file-change notifications it
    can't miss the in-place writes SQLite makes to its journal.
    """
    log(f"Watching {db} (every {interval:g}s).")
    last_sig, last_run, pending, loops = None, 0.0, False, 0
    while max_loops is None or loops < max_loops:
        loops += 1
        try:
            sig = em.source_signature(db)
        except OSError:
            sig = None
        now = time.monotonic()
        due = (sig != last_sig or now - last_run >= FULL_CHECK_SECS
               or (pending and now - last_run >= RETRY_SECS))
        if due:
            last_run = now
            try:
                pending = export(db) == 1
                last_sig = sig
            except SystemExit:
                # Database missing or unreadable; the reason is already logged.
                sleep(RETRY_SECS)
                continue
            except Exception as e:
                log(f"ERROR during export: {e!r}; retrying.")
                sleep(RETRY_SECS / 6)
                continue
        sleep(interval)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--probe", action="store_true",
                    help="show the database layout and samples; write nothing")
    ap.add_argument("--dry-run", action="store_true",
                    help="print new notifications instead of writing them")
    ap.add_argument("--watch", action="store_true",
                    help="keep running and export whenever the database changes")
    ap.add_argument("--interval", type=float, default=2.0,
                    help="seconds between checks in --watch mode (default 2)")
    ap.add_argument("--stats", action="store_true",
                    help="how long notifications last before removal, and any misses")
    ap.add_argument("--db", help="path to the Notification Center database")
    ap.add_argument("--print-db-path", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    db = find_db(args.db)
    if args.print_db_path:
        print(db)
        return
    if args.probe:
        probe(db)
        return
    if args.stats:
        stats()
        return
    if args.watch:
        watch(db, args.interval)
        return
    try:
        sys.exit(export(db, dry_run=args.dry_run))
    except sqlite3.Error as e:
        log(f"ERROR: couldn't read the database: {e}")
        sys.exit(2)


if __name__ == "__main__":
    main()
