#!/usr/bin/env python3
"""
notifications_export.py — Archive macOS notifications to Google Drive.

Reads the Notification Center database kept by usernoted and writes every new
notification to one JSON Lines file per day:

    My Drive/Private/Notifications/2026-11-29.jsonl

    {"time": "2026-11-29T08:14:02-08:00", "app": "Chase", "bundle_id": "com.chase...",
     "title": "Purchase alert", "subtitle": "", "body": "$42.10 at ...", "uuid": "..."}

Notification Center isn't an archive: a notification is deleted from the
database when it's cleared, and old ones are trimmed. So this needs to run
often. install_notifications_launchagent.sh sets up a LaunchAgent that runs it
whenever the database changes, plus every 5 minutes as a backstop.

Messages and WhatsApp are skipped (their exporters already have everything),
and one-time sign-in codes are replaced with "[code hidden]".

A local copy of every day file is kept in ~/.notifications_export/days/. That
copy is the source of truth: Drive files are rewritten whole from it, which
works even when Drive has made a file online-only.

Usage:
    python3 notifications_export.py              # export new notifications
    python3 notifications_export.py --probe      # show what's in the database (writes nothing)
    python3 notifications_export.py --dry-run    # print what would be written
    python3 notifications_export.py --db PATH    # read a different database file

Needs Full Disk Access, same as the Messages export.
"""

import argparse
import json
import os
import plistlib
import re
import sqlite3
import subprocess
import sys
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
        }
        thread = _text(_first(req, "thre", "threadIdentifier"))
        if thread:
            n["thread"] = thread
        out.append(n)
    return out


# ── App names ──────────────────────────────────────────────────────────────────
def lookup_app_name(bundle_id: str) -> str:
    """The app's display name from its Info.plist, else a guess from the ID."""
    if sys.platform == "darwin" and bundle_id:
        try:
            res = subprocess.run(
                ["mdfind", f"kMDItemCFBundleIdentifier == '{bundle_id}'"],
                capture_output=True, text=True, timeout=10)
            for line in res.stdout.splitlines():
                info = Path(line) / "Contents/Info.plist"
                if info.is_file():
                    with open(info, "rb") as f:
                        p = plistlib.load(f)
                    name = p.get("CFBundleDisplayName") or p.get("CFBundleName")
                    if name:
                        return str(name)
        except Exception:
            pass
    # Apps mirrored from an iPhone aren't installed here: use the ID's last part.
    if not bundle_id:
        return "Unknown app"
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
    s.setdefault("seen", [])
    s.setdefault("pending_days", [])
    s.setdefault("app_names", {})
    return s


def save_state(state: dict) -> None:
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, ensure_ascii=False))
    os.replace(tmp, STATE_FILE)


def load_skip_apps() -> set[str]:
    skip = set(SKIP_APPS)
    try:
        cfg = json.loads(CONFIG_FILE.read_text())
        skip |= set(cfg.get("skip_apps", []))
    except FileNotFoundError:
        pass
    except (OSError, ValueError) as e:
        log(f"Note: couldn't read {CONFIG_FILE} ({e}); using the default skip list.")
    return skip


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
        local = LOCAL_DAYS / f"{day}.jsonl"
        if not local.exists():
            continue
        try:
            drive_replace(out_dir / local.name, local.read_text(encoding="utf-8"))
        except OSError as e:
            log(f"  {local.name}: couldn't write to Drive ({e}); will retry next run.")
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
        print(f"  {c:5}  {b or '(unknown)'}{'   [skipped]' if b in skip else ''}")

    if "record" in tables and "data" in table_columns(conn, "record"):
        row = conn.execute("SELECT data FROM record ORDER BY rowid DESC LIMIT 1").fetchone()
        if row:
            d = decode_data(row["data"])
            print(f"\nPlist keys in the newest record: {sorted(d)}")
            if isinstance(d.get("req"), dict):
                print(f"  req keys: {sorted(d['req'])}")

    print("\nNewest 3 (as they'd be written, body cut to 60 chars):")
    for r in [r for r in records if r["bundle_id"] not in skip][-3:]:
        r = mask_notification(r)
        line = to_line(r, r["bundle_id"])
        line["body"] = line["body"][:60]
        print("  " + json.dumps(line, ensure_ascii=False))
    conn.close()
    TMP_DB.unlink(missing_ok=True)


def export(db: Path, dry_run: bool = False) -> int:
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

    new = [r for r in records if r["uuid"] not in seen and r["bundle_id"] not in skip]
    by_day: dict[str, list[dict]] = {}
    for r in new:
        b = r["bundle_id"]
        if b not in state["app_names"]:
            state["app_names"][b] = lookup_app_name(b)
        line = to_line(mask_notification(r), state["app_names"][b])
        by_day.setdefault(day_of(line), []).append(line)

    if dry_run:
        for day, lines in sorted(by_day.items()):
            for l in lines:
                print(f"{day}.jsonl  " + json.dumps(l, ensure_ascii=False))
        log(f"Dry run: {len(new)} new notification(s); nothing written.")
        return 0

    for day, lines in by_day.items():
        append_local(day, lines)

    # Everything in the database is now handled (written or skipped). Only what's
    # still there is remembered: once usernoted deletes a notification it never
    # comes back, so this list stays as small as the database.
    state["seen"] = sorted({r["uuid"] for r in records})
    pending = sorted(set(state["pending_days"]) | set(by_day))
    state["pending_days"] = pending
    save_state(state)

    failed = upload_days(pending)
    state["pending_days"] = failed
    save_state(state)

    if not new and not failed:
        return 0   # runs on every database change: keep the log quiet
    skipped = sum(1 for r in records if r["uuid"] not in seen and r["bundle_id"] in skip)
    log(f"{len(new)} new notification(s) across {len(by_day)} day file(s)"
        f"{f', {skipped} skipped (Messages/WhatsApp etc.)' if skipped else ''}"
        f"{f'; {len(failed)} day file(s) waiting to upload' if failed else ''}.")
    return 1 if failed else 0


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--probe", action="store_true",
                    help="show the database layout and samples; write nothing")
    ap.add_argument("--dry-run", action="store_true",
                    help="print new notifications instead of writing them")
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
    try:
        sys.exit(export(db, dry_run=args.dry_run))
    except sqlite3.Error as e:
        log(f"ERROR: couldn't read the database: {e}")
        sys.exit(2)


if __name__ == "__main__":
    main()
