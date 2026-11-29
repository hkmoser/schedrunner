"""Tests for notifications_export.py against a fake usernoted database.

    python3 -m unittest discover tests
"""
import json
import plistlib
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import notifications_export as ne  # noqa: E402


def make_db(path: Path, rows: list[tuple]) -> None:
    """rows: (rec_id, bundle_id, uuid_bytes, title, subtitle, body, delivered_apple_secs)"""
    conn = sqlite3.connect(path)
    conn.executescript("""
        CREATE TABLE app (app_id INTEGER PRIMARY KEY, identifier VARCHAR, badge INTEGER);
        CREATE TABLE record (rec_id INTEGER PRIMARY KEY, app_id INTEGER, uuid BLOB,
            data BLOB, request_date REAL, request_last_date REAL, delivered_date REAL,
            presented BOOL, style INTEGER, snooze_fire_date REAL);
    """)
    apps: dict[str, int] = {}
    for rec_id, bundle, uuid, title, sub, body, when in rows:
        if bundle not in apps:
            apps[bundle] = len(apps) + 1
            conn.execute("INSERT INTO app VALUES (?, ?, 0)", (apps[bundle], bundle))
        data = plistlib.dumps({
            "app": bundle, "date": when, "uuid": uuid,
            "req": {"titl": title, "subt": sub, "body": body, "iden": "x"},
        }, fmt=plistlib.FMT_BINARY)
        conn.execute("INSERT INTO record (rec_id, app_id, uuid, data, delivered_date) "
                     "VALUES (?, ?, ?, ?, ?)", (rec_id, apps[bundle], uuid, data, when))
    conn.commit()
    conn.close()


T0 = 816_000_000.0  # 2026-11-10 in Apple-epoch seconds


class MaskTest(unittest.TestCase):
    def m(self, body, title=""):
        return ne.mask_notification({"title": title, "subtitle": "", "body": body})

    def test_masks_codes(self):
        cases = {
            "Your verification code is 482913": "Your verification code is [code hidden]",
            "G-482913 is your Google verification code.": "[code hidden] is your Google verification code.",
            "Use 482 913 to sign in": "Use [code hidden] to sign in",
            "Your Apple Account code is: 4829. Don't share it.":
                "Your Apple Account code is: [code hidden]. Don't share it.",
        }
        for src, want in cases.items():
            out = self.m(src)
            self.assertEqual(out["body"], want, src)
            self.assertTrue(out["masked"])

    def test_leaves_non_codes(self):
        for src in [
            "Purchase of $1234.56 at Store",           # no sign-in context
            "Order 48291355 has shipped",              # no sign-in context
            "Sign-in from Chrome on Nov 29, 2026",     # year in a date
            "Security alert: call +1 940 302 7627",    # phone number
            "Security: you spent $1234 today",         # price
        ]:
            out = self.m(src)
            self.assertEqual(out["body"], src, src)
            self.assertNotIn("masked", out)

    def test_masks_title_too(self):
        out = self.m("Tap to copy", title="Login code 123456")
        self.assertEqual(out["title"], "Login code [code hidden]")


class AppNameTest(unittest.TestCase):
    def test_fallback_names(self):
        with mock.patch.object(ne.sys, "platform", "linux"):
            self.assertEqual(ne.lookup_app_name("_system_center_:com.apple.tmhelperagent"),
                             "Time Machine")
            self.assertEqual(ne.lookup_app_name("_system_center_:com.apple.other"), "macOS")
            self.assertEqual(ne.lookup_app_name("com.chase.app"), "Chase")


    def test_installed_app_ignores_case(self):
        tmp = Path(tempfile.mkdtemp())
        app = tmp / "Claude.app/Contents"
        app.mkdir(parents=True)
        (app / "Info.plist").write_bytes(plistlib.dumps(
            {"CFBundleIdentifier": "com.anthropic.claudefordesktop", "CFBundleName": "Claude"}))
        with mock.patch.object(ne.sys, "platform", "darwin"), \
             mock.patch.object(ne, "APP_FOLDERS", [tmp]), \
             mock.patch.object(ne, "_installed", None), \
             mock.patch.object(ne, "_spotlight_name", lambda b: None):
            self.assertEqual(ne.lookup_app_name("com.anthropic.ClaudeForDesktop"), "Claude")


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.db = self.tmp / "db"
        self.drive = self.tmp / "drive"
        self.drive.mkdir()
        patches = [
            mock.patch.object(ne, "WORK_DIR", self.tmp / "work"),
            mock.patch.object(ne, "STATE_FILE", self.tmp / "work/state.json"),
            mock.patch.object(ne, "LOCAL_DAYS", self.tmp / "work/days"),
            mock.patch.object(ne, "TMP_DB", self.tmp / "snap.sqlite"),
            mock.patch.object(ne, "CONFIG_FILE", self.tmp / "none.json"),
            mock.patch.object(ne.em, "find_drive_dir", lambda sub: self.drive),
            mock.patch.object(ne, "lookup_app_name", lambda b: b.rsplit(".", 1)[-1]),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)

    def events(self):
        f = ne.WORK_DIR / "events.jsonl"
        return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []

    def add_record(self, rec_id, uuid, when=T0 + 100):
        conn = sqlite3.connect(self.db)
        data = plistlib.dumps({"req": {"titl": "t", "body": "b"}}, fmt=plistlib.FMT_BINARY)
        conn.execute("INSERT INTO record (rec_id, app_id, uuid, data, delivered_date) "
                     "VALUES (?, 1, ?, ?, ?)", (rec_id, uuid, data, when))
        conn.commit()
        conn.close()

    def drop_record(self, rec_id):
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM record WHERE rec_id = ?", (rec_id,))
        conn.commit()
        conn.close()

    def test_missed_records_are_reported(self):
        make_db(self.db, [(1, "com.a.b", b"\x01" * 16, "t", "", "b", T0)])
        ne.export(self.db)
        # 2 and 3 arrive and are withdrawn before the next check; 4 stays.
        for i in (2, 3, 4):
            self.add_record(i, bytes([i]) * 16)
        self.drop_record(2)
        self.drop_record(3)
        ne.export(self.db)
        missed = [e for e in self.events() if e["event"] == "missed"]
        self.assertEqual(len(missed), 1)
        self.assertEqual(missed[0]["count"], 2)
        self.assertEqual(missed[0]["rec_ids"], [2, 3])

    def test_first_run_reports_no_misses(self):
        # Gaps from before the exporter ever ran aren't misses.
        make_db(self.db, [(5, "com.a.b", b"\x05" * 16, "t", "", "b", T0),
                          (9, "com.a.b", b"\x09" * 16, "t", "", "b", T0)])
        ne.export(self.db)
        self.assertEqual(self.events(), [])

    def test_reused_record_number_isnt_a_miss(self):
        make_db(self.db, [(1, "com.a.b", b"\x01" * 16, "t", "", "b", T0),
                          (2, "com.a.b", b"\x02" * 16, "t", "", "b", T0)])
        ne.export(self.db)
        self.drop_record(2)            # newest withdrawn...
        ne.export(self.db)
        self.add_record(2, b"\x22" * 16)  # ...and its number reused
        ne.export(self.db)
        self.assertEqual([e["event"] for e in self.events()], ["removed"])
        self.assertEqual(len(self.drive_lines()), 3)

    def test_old_state_format_is_upgraded(self):
        make_db(self.db, [(1, "com.a.b", b"\x01" * 16, "t", "", "b", T0)])
        ne.WORK_DIR.mkdir(parents=True)
        ne.STATE_FILE.write_text(json.dumps({"seen": ["01" * 16], "pending_days": [],
                                             "app_names": {}}))
        ne.export(self.db)
        self.assertEqual(self.drive_lines(), [])   # already exported before
        self.drop_record(1)
        ne.export(self.db)
        # Delivery time comes from the database, so the removal is still timed.
        self.assertEqual([e["event"] for e in self.events()], ["removed"])

    def test_watch_exports_on_change_only(self):
        make_db(self.db, [(1, "com.a.b", b"\x01" * 16, "t", "", "b", T0)])
        calls = []
        real = ne.export

        def counting_export(db, dry_run=False):
            calls.append(1)
            return real(db, dry_run)

        ticks = iter(range(0, 10_000, 2))
        with mock.patch.object(ne, "export", counting_export), \
             mock.patch.object(ne.time, "monotonic", lambda: next(ticks)):
            sleeps = []

            def fake_sleep(s):
                sleeps.append(s)
                if len(sleeps) == 3:      # a notification lands mid-watch
                    self.add_record(2, b"\x02" * 16)

            ne.watch(self.db, interval=2, max_loops=6, sleep=fake_sleep)
        self.assertEqual(len(calls), 2)            # start, then the change
        self.assertEqual(len(self.drive_lines()), 2)

    def test_stats(self):
        ne.WORK_DIR.mkdir(parents=True)
        (ne.WORK_DIR / "events.jsonl").write_text("".join(json.dumps(e) + "\n" for e in [
            {"event": "removed", "time": "2026-11-29T10:00:00-05:00", "app": "x", "lifetime_s": 5},
            {"event": "removed", "time": "2026-11-29T10:01:00-05:00", "app": "x", "lifetime_s": 4000},
            {"event": "missed", "time": "2026-11-29T10:02:00-05:00", "count": 3, "rec_ids": [1, 2, 3]},
        ]))
        import io
        from contextlib import redirect_stdout
        buf = io.StringIO()
        with redirect_stdout(buf):
            ne.stats()
        out = buf.getvalue()
        self.assertIn("Missed (came and went between checks): 3", out)
        self.assertIn("Removed from Notification Center: 2", out)
        self.assertIn("gone within 10 seconds:     1  (50%)", out)

    def drive_lines(self):
        """Notifications in the days that made it to Drive (fields from the local copy)."""
        out = []
        for f in sorted(self.drive.glob("*.md")):
            out += ne.read_local_day(f.stem)
        return out

    def test_markdown_on_drive(self):
        make_db(self.db, [
            (1, "com.chase.app", b"\x01" * 16, "Purchase", "", "$42.10 at Cafe", T0),
            (2, "com.apple.mobilephone", b"\x02" * 16, "", "", "Hi, it's me.\n\nCall back.", T0 + 1),
            (3, "com.a.b", b"\x03" * 16, "Title", "Sub", "", T0 + 2),
            (4, "com.okta.app", b"\x04" * 16, "Okta", "", "Your sign-in code is 123456", T0 + 3),
        ])
        ne.export(self.db)
        files = list(self.drive.glob("*"))
        self.assertEqual([f.suffix for f in files], [".md"])
        text = files[0].read_text()
        day = files[0].stem
        clock = lambda i: ne.read_local_day(day)[i]["time"][11:19]
        d = ne.datetime.strptime(day, "%Y-%m-%d")
        self.assertEqual(text, "\n".join([
            f"# Notifications — {d:%A, %B} {d.day}, {d.year}",
            "",
            f"**{clock(0)} · app** — Purchase",
            "$42.10 at Cafe",
            "",
            f"**{clock(1)} · mobilephone** — Voicemail",
            "Hi, it's me.\nCall back.",
            "",
            f"**{clock(2)} · b** — Title",
            "Sub",
            "",
            f"**{clock(3)} · app** — Okta",
            "Your sign-in code is [code hidden]",
            "",
        ]))

    def test_upgrade_rewrites_old_jsonl_days(self):
        # State and Drive as the JSON Lines version left them.
        make_db(self.db, [(1, "com.a.b", b"\x01" * 16, "t", "", "b", T0)])
        ne.export(self.db)
        state = json.loads(ne.STATE_FILE.read_text())
        del state["drive_format"]
        ne.STATE_FILE.write_text(json.dumps(state))
        md = next(self.drive.glob("*.md"))
        md.rename(md.with_suffix(".jsonl"))

        ne.export(self.db)   # nothing new, but the upgrade runs
        self.assertEqual([f.suffix for f in self.drive.glob("*")], [".md"])
        self.assertEqual(json.loads(ne.STATE_FILE.read_text())["drive_format"], ne.DRIVE_FORMAT)

    def test_export_skip_mask_dedupe(self):
        make_db(self.db, [
            (1, "com.chase.app", b"\x01" * 16, "Purchase", "", "$42.10 at Cafe", T0),
            (2, "com.apple.MobileSMS", b"\x02" * 16, "Jane", "", "hi", T0 + 5),
            (3, "net.whatsapp.WhatsApp", b"\x03" * 16, "Bob", "", "yo", T0 + 6),
            (4, "com.okta.app", b"\x04" * 16, "Okta", "", "Your sign-in code is 123456", T0 + 10),
        ])
        self.assertEqual(ne.export(self.db), 0)
        lines = self.drive_lines()
        self.assertEqual([l["bundle_id"] for l in lines], ["com.chase.app", "com.okta.app"])
        self.assertEqual(lines[1]["body"], "Your sign-in code is [code hidden]")
        self.assertTrue(lines[1]["masked"])
        self.assertEqual(lines[0]["app"], "app")
        self.assertEqual(lines[0]["uuid"], "01" * 16)

        # Second run with one new notification: nothing duplicated.
        conn = sqlite3.connect(self.db)
        data = plistlib.dumps({"req": {"titl": "New", "body": "later"}}, fmt=plistlib.FMT_BINARY)
        conn.execute("INSERT INTO record (rec_id, app_id, uuid, data, delivered_date) "
                     "VALUES (5, 1, ?, ?, ?)", (b"\x05" * 16, data, T0 + 20))
        conn.commit()
        conn.close()
        self.assertEqual(ne.export(self.db), 0)
        lines = self.drive_lines()
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[-1]["title"], "New")

    def test_tahoe_ids(self):
        # Tahoe lowercases bundle IDs and prefixes macOS agents (from a real probe).
        make_db(self.db, [
            (1, "net.whatsapp.whatsapp", b"\x01" * 16, "Bryan", "Group", "hi", T0),
            (2, "com.apple.mobilesms", b"\x02" * 16, "Jane", "", "hi", T0 + 1),
            (3, "_system_center_:com.apple.tmhelperagent", b"\x03" * 16,
             "Time Machine", "", "Backup done", T0 + 2),
            (4, "com.apple.mobilephone", b"\x04" * 16, "Missed call", "", "Mom", T0 + 3),
        ])
        ne.export(self.db)
        self.assertEqual([l["bundle_id"] for l in self.drive_lines()],
                         ["_system_center_:com.apple.tmhelperagent", "com.apple.mobilephone"])

    def test_cleared_notifications_drop_from_state(self):
        make_db(self.db, [(1, "com.a.b", b"\x01" * 16, "t", "", "b", T0)])
        ne.export(self.db)
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM record")
        conn.commit()
        conn.close()
        ne.export(self.db)
        self.assertEqual(json.loads(ne.STATE_FILE.read_text())["seen"], {})
        self.assertEqual(len(self.drive_lines()), 1)   # still archived
        events = self.events()
        self.assertEqual([e["event"] for e in events], ["removed"])
        self.assertEqual(events[0]["app"], "com.a.b")
        self.assertGreater(events[0]["lifetime_s"], 0)

    def test_drive_failure_retries_next_run(self):
        make_db(self.db, [(1, "com.a.b", b"\x01" * 16, "t", "", "b", T0)])
        with mock.patch.object(ne.em, "find_drive_dir", side_effect=RuntimeError("no Drive.")):
            self.assertEqual(ne.export(self.db), 1)
        self.assertEqual(self.drive_lines(), [])
        self.assertEqual(len(json.loads(ne.STATE_FILE.read_text())["pending_days"]), 1)
        self.assertEqual(ne.export(self.db), 0)   # nothing new, but uploads the pending day
        self.assertEqual(len(self.drive_lines()), 1)

    def test_keyed_archive_plist(self):
        archived = {
            "$archiver": "NSKeyedArchiver", "$version": 100000,
            "$top": {"root": plistlib.UID(1)},
            "$objects": ["$null",
                         {"NS.keys": [plistlib.UID(2)], "NS.objects": [plistlib.UID(3)]},
                         "req",
                         {"NS.keys": [plistlib.UID(4), plistlib.UID(5)],
                          "NS.objects": [plistlib.UID(6), plistlib.UID(7)]},
                         "titl", "body", "Hello", "World"],
        }
        d = ne.decode_data(plistlib.dumps(archived, fmt=plistlib.FMT_BINARY))
        self.assertEqual(d, {"req": {"titl": "Hello", "body": "World"}})


if __name__ == "__main__":
    unittest.main()
