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

    def drive_lines(self):
        out = []
        for f in sorted(self.drive.glob("*.jsonl")):
            out += [json.loads(l) for l in f.read_text().splitlines()]
        return out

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

    def test_cleared_notifications_drop_from_state(self):
        make_db(self.db, [(1, "com.a.b", b"\x01" * 16, "t", "", "b", T0)])
        ne.export(self.db)
        conn = sqlite3.connect(self.db)
        conn.execute("DELETE FROM record")
        conn.commit()
        conn.close()
        ne.export(self.db)
        self.assertEqual(json.loads(ne.STATE_FILE.read_text())["seen"], [])
        self.assertEqual(len(self.drive_lines()), 1)   # still archived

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
