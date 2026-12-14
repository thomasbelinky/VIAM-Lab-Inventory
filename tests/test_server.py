"""Run from the repo root:   python3 -m unittest discover -s tests -v

Starts a fake Snipe-IT and the real server (both in-process, on free ports) and
exercises the HTTP API end to end. Standard library only, like the app."""
import base64
import csv
import http.client
import io
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
from contextlib import closing
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import fake_snipeit  # noqa: E402
import server  # noqa: E402


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        os.environ.pop("INVENTORY_PASSWORD", None)
        cls.state, cls.fake_httpd, cls.fake_url = fake_snipeit.start_fake()
        cls.tmp = tempfile.TemporaryDirectory()
        server.configure(
            {"snipeit_url": cls.fake_url, "snipeit_api_token": fake_snipeit.TOKEN, "backup_keep": 3},
            Path(cls.tmp.name) / "inventory.db",
        )
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
        cls.httpd.daemon_threads = True
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.fake_httpd.shutdown()
        cls.fake_httpd.server_close()
        cls.tmp.cleanup()

    def setUp(self):
        s = self.state
        s.calls.clear()
        s.items.clear()
        s.items.update({
            1: {"id": 1, "name": "Cat6 6ft", "qty": 10, "min_amt": 2, "model_number": "CAT6-6",
                "category_id": 1, "location_id": 1, "image": None},
            2: {"id": 2, "name": "Raspberry Pi 5 8GB", "qty": 5, "min_amt": 2,
                "category_id": 2, "location_id": 1, "image": None},
        })
        s.next_id = 3

    # -- helpers
    def req(self, method, path, body=None, raw=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        h = dict(headers or {})
        data = raw
        if body is not None:
            data = json.dumps(body).encode()
            h["Content-Type"] = "application/json"
        conn.request(method, path, body=data, headers=h)
        resp = conn.getresponse()
        payload = resp.read()
        conn.close()
        return resp.status, resp, payload

    def jreq(self, method, path, body=None, **kw):
        status, resp, payload = self.req(method, path, body, **kw)
        return status, json.loads(payload)

    def audit_rows(self):
        with closing(sqlite3.connect(server.DB_PATH)) as c:
            return c.execute("SELECT item_id, old_qty, new_qty, delta, note FROM adjustments ORDER BY id").fetchall()


class TestBasics(Base):
    def test_page_version_matches_server_version(self):
        text = (ROOT / "static" / "app.js").read_text()
        self.assertIn(f"PAGE_VERSION = '{server.VERSION}'", text)

    def test_version_endpoint(self):
        status, data = self.jreq("GET", "/api/version")
        self.assertEqual(status, 200)
        self.assertEqual(data["version"], server.VERSION)

    def test_static_files(self):
        for path, needle in (("/", b"<title>Lab Inventory</title>"), ("/app.js", b"PAGE_VERSION"), ("/style.css", b"--accent")):
            status, resp, body = self.req("GET", path)
            self.assertEqual(status, 200, path)
            self.assertIn(needle, body, path)

    def test_path_traversal_blocked(self):
        for path in ("/../server.py", "/%2e%2e/server.py", "/..%2fserver.py", "/static/../../server.py"):
            status, _, body = self.req("GET", path)
            self.assertEqual(status, 404, path)
            self.assertNotIn(b"ThreadingHTTPServer", body)

    def test_unknown_api_and_wrong_method(self):
        self.assertEqual(self.jreq("GET", "/api/nope")[0], 404)
        self.assertEqual(self.jreq("GET", "/api/consumables/1/adjust")[0], 405)

    def test_list_has_edit_fields(self):
        status, rows = self.jreq("GET", "/api/consumables")
        self.assertEqual(status, 200)
        self.assertEqual([r["name"] for r in rows], ["Cat6 6ft", "Raspberry Pi 5 8GB"])
        for key in ("supplier", "min_amt", "purchase_cost", "notes", "model_number", "image_url", "qty"):
            self.assertIn(key, rows[0])
        self.assertEqual(rows[0]["category"], "Cables")

    def test_lookups(self):
        status, data = self.jreq("GET", "/api/lookups")
        self.assertEqual(data["categories"], ["Cables", "Computers"])
        self.assertEqual(data["locations"], ["Lab Closet"])

    def test_snipeit_unreachable_is_a_clean_502(self):
        old = server.CONFIG["snipeit_url"]
        server.CONFIG["snipeit_url"] = "http://127.0.0.1:9"  # nothing listens here
        try:
            status, data = self.jreq("GET", "/api/consumables")
        finally:
            server.CONFIG["snipeit_url"] = old
        self.assertEqual(status, 502)
        self.assertIn("Could not reach Snipe-IT", data["error"])

    def test_bad_token_is_a_clean_502(self):
        old = server.CONFIG["snipeit_api_token"]
        server.CONFIG["snipeit_api_token"] = "wrong"
        try:
            status, data = self.jreq("GET", "/api/consumables")
        finally:
            server.CONFIG["snipeit_api_token"] = old
        self.assertEqual(status, 502)
        self.assertIn("401", data["error"])

    def test_invalid_json_body_is_400(self):
        status, _, body = self.req("POST", "/api/consumables/1/adjust", raw=b"{not json", headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)


class TestQuantity(Base):
    def test_adjust_up_down_and_floor(self):
        self.assertEqual(self.jreq("POST", "/api/consumables/1/adjust", {"delta": 3})[1]["new_qty"], 13)
        self.assertEqual(self.jreq("POST", "/api/consumables/1/adjust", {"delta": -100})[1]["new_qty"], 0)
        self.assertEqual(self.state.items[1]["qty"], 0)

    def test_set_exact(self):
        status, data = self.jreq("POST", "/api/consumables/2/set", {"qty": 42})
        self.assertEqual((data["old_qty"], data["new_qty"]), (5, 42))
        self.assertEqual(self.jreq("POST", "/api/consumables/2/set", {"qty": -5})[1]["new_qty"], 0)

    def test_non_integer_is_400(self):
        self.assertEqual(self.jreq("POST", "/api/consumables/1/adjust", {"delta": "abc"})[0], 400)

    def test_unknown_item_is_502_with_message(self):
        status, data = self.jreq("POST", "/api/consumables/999/adjust", {"delta": 1})
        self.assertEqual(status, 502)
        self.assertIn("404", data["error"])

    def test_adjust_writes_audit_log(self):
        self.jreq("POST", "/api/consumables/1/adjust", {"delta": 3, "note": "scan"})
        self.jreq("POST", "/api/consumables/2/set", {"qty": 9})
        rows = self.audit_rows()[-2:]
        self.assertEqual(rows[0], (1, 10, 13, 3, "scan"))
        self.assertEqual(rows[1], (2, 5, 9, 4, "manual set"))


class TestBulk(Base):
    def test_bulk_mixed_results(self):
        status, data = self.jreq("POST", "/api/consumables/bulk", {"changes": [
            {"id": 1, "delta": 3}, {"id": 2, "delta": -99}, {"id": "x"}, {"id": 1, "delta": 0}, {"id": 999, "delta": 1}, "junk",
        ]})
        self.assertEqual(status, 200)
        self.assertEqual({r["id"]: r["new_qty"] for r in data["results"]}, {1: 13, 2: 0})
        self.assertEqual(len(data["errors"]), 3)
        self.assertEqual((self.state.items[1]["qty"], self.state.items[2]["qty"]), (13, 0))
        self.assertTrue(all(r[4] == "bulk" for r in self.audit_rows()[-2:]))

    def test_bulk_empty_is_400(self):
        self.assertEqual(self.jreq("POST", "/api/consumables/bulk", {"changes": []})[0], 400)

    def test_bulk_makes_one_get_and_one_patch_per_item(self):
        self.jreq("POST", "/api/consumables/bulk", {"changes": [{"id": 1, "delta": 1}, {"id": 2, "delta": 1}]})
        self.assertEqual(self.state.calls.count(("PATCH", "/api/v1/consumables/1")), 1)
        self.assertEqual(self.state.calls.count(("GET", "/api/v1/consumables/2")), 1)


class TestCreateEditPhoto(Base):
    def test_create_auto_creates_lookups(self):
        status, row = self.jreq("POST", "/api/consumables", {
            "name": "USB-C 1m", "category": "Adapters", "manufacturer": "Anker", "location": "lab closet",
            "supplier": "Amazon", "qty": 7, "min_amt": 2, "purchase_cost": "4.50", "model_number": "A8",
        })
        self.assertEqual(status, 200)
        self.assertEqual((row["category"], row["manufacturer"], row["supplier"], row["qty"]), ("Adapters", "Anker", "Amazon", 7))
        self.assertEqual(row["location"], "Lab Closet")  # matched case-insensitively, not duplicated
        self.assertEqual(len(self.state.locations), 1)
        self.assertEqual(self.audit_rows()[-1][4], "created")

    def test_create_validation(self):
        self.assertEqual(self.jreq("POST", "/api/consumables", {"name": "", "category": "Cables"})[0], 400)
        self.assertEqual(self.jreq("POST", "/api/consumables", {"name": "X", "category": ""})[0], 400)
        self.assertEqual(self.jreq("POST", "/api/consumables", {"name": "X", "category": "Cables", "qty": "lots"})[0], 400)

    def test_create_with_photo(self):
        status, row = self.jreq("POST", "/api/consumables", {"name": "P", "category": "Cables", "image": "data:image/png;base64,AAAA"})
        self.assertTrue(row["image_url"].startswith("https://"))

    def test_edit_sets_and_clears_fields(self):
        status, row = self.jreq("PATCH", "/api/consumables/1", {
            "name": "Cat6 6ft v2", "category": "Cables", "manufacturer": "Monoprice", "location": "Lab Closet",
            "supplier": "Amazon", "model_number": "C6", "min_amt": 3, "purchase_cost": "1.25", "notes": "spool",
        })
        self.assertEqual(status, 200)
        self.assertEqual((row["name"], row["manufacturer"], row["supplier"], row["min_amt"], row["notes"]),
                         ("Cat6 6ft v2", "Monoprice", "Amazon", 3, "spool"))
        self.assertEqual(row["qty"], 10)  # editing details never touches quantity
        status, row = self.jreq("PATCH", "/api/consumables/1", {
            "name": "Cat6 6ft v2", "category": "Cables", "manufacturer": "", "location": "Lab Closet",
            "supplier": "", "model_number": "", "min_amt": "", "purchase_cost": "", "notes": "",
        })
        self.assertEqual((row["manufacturer"], row["supplier"], row["min_amt"], row["notes"]), (None, None, None, None))

    def test_edit_validation_and_snipeit_rejection(self):
        self.assertEqual(self.jreq("PATCH", "/api/consumables/1", {"name": " ", "category": "Cables"})[0], 400)
        self.assertEqual(self.jreq("PATCH", "/api/consumables/1", {"name": "X", "category": ""})[0], 400)
        status, data = self.jreq("PATCH", "/api/consumables/1", {"name": "REJECT ME", "category": "Cables"})
        self.assertEqual(status, 502)  # HTTP 200 + status:error from Snipe-IT is surfaced, not swallowed
        self.assertIn("not allowed", data["error"])

    def test_photo_returns_resolved_url_via_followup_get(self):
        self.state.calls.clear()
        status, row = self.jreq("POST", "/api/consumables/2/photo", {"image": "data:image/png;base64,AAAA"})
        self.assertEqual(status, 200)
        self.assertEqual(row["image_url"], "https://snipe.test/uploads/2-new.png")
        self.assertEqual([m for m, _ in self.state.calls][:2], ["PATCH", "GET"])
        self.assertEqual(self.jreq("POST", "/api/consumables/2/photo", {})[0], 400)


class TestCsv(Base):
    def post_csv(self, text):
        return self.jreq("POST", "/api/import", raw=text.encode(), headers={"Content-Type": "text/csv"})

    def test_export(self):
        status, resp, body = self.req("GET", "/api/export")
        self.assertEqual(status, 200)
        self.assertIn("attachment", resp.getheader("Content-Disposition"))
        rows = list(csv.reader(io.StringIO(body.decode())))
        self.assertEqual(rows[0][0], "Name")
        self.assertEqual(rows[1][0], "Cat6 6ft")
        self.assertEqual(rows[1][7], "10")

    def test_import_create_update_and_errors(self):
        text = (
            "Name,Category,Brand,Model No.,Location,Min. QTY,Total,Last Unit Cost,Supplier,Notes\n"
            "Cat6 6ft,,,,,5,25,,,restocked\n"              # update existing
            "HDMI 2m,Cables,Belkin,H2,Lab Closet,2,8,3.99,Amazon,\n"  # create
            "HDMI 2m,Cables,,,,,9,,,\n"                      # same name again: updates the one just created
            "Bad Qty,Cables,,,,,lots,,,\n"                   # row error, import continues
            ",,,,,,,,,\n"                                    # blank row: skipped
            "No Category,,,,,,3,,,\n"                        # row error
        )
        self.state.calls.clear()
        status, data = self.post_csv(text)
        self.assertEqual(status, 200)
        self.assertEqual(data["created"], ["HDMI 2m"])
        self.assertEqual(data["updated"], ["Cat6 6ft", "HDMI 2m"])
        self.assertEqual({e["name"] for e in data["errors"]}, {"Bad Qty", "No Category"})
        self.assertEqual(self.state.items[1]["qty"], 25)
        self.assertEqual(self.state.items[1]["notes"], "restocked")
        hdmi = next(i for i in self.state.items.values() if i["name"] == "HDMI 2m")
        self.assertEqual(hdmi["qty"], 9)
        # lookups are fetched once per kind for the whole file, not once per row
        self.assertLessEqual(self.state.calls.count(("GET", "/api/v1/categories")), 2)

    def test_import_logs_quantity_changes(self):
        self.post_csv("Name,Total\nCat6 6ft,12\n")
        self.assertEqual(self.audit_rows()[-1], (1, 10, 12, 2, "csv import"))

    def test_import_needs_a_name_column(self):
        status, data = self.post_csv("Foo,Bar\n1,2\n")
        self.assertEqual(status, 400)
        self.assertIn("Name", data["error"])

    def test_import_handles_utf8_bom(self):
        status, data = self.jreq("POST", "/api/import", raw=b"\xef\xbb\xbfName,Total\nCat6 6ft,11\n")
        self.assertEqual(data["updated"], ["Cat6 6ft"])


class TestPassword(Base):
    def setUp(self):
        super().setUp()
        os.environ["INVENTORY_PASSWORD"] = "s3cret"

    def tearDown(self):
        os.environ.pop("INVENTORY_PASSWORD", None)

    def test_requires_password(self):
        status, resp, _ = self.req("GET", "/api/consumables")
        self.assertEqual(status, 401)
        self.assertIn("Basic", resp.getheader("WWW-Authenticate"))
        self.assertEqual(self.req("GET", "/")[0], 401)

    def test_any_username_right_password(self):
        good = "Basic " + base64.b64encode(b"anyone:s3cret").decode()
        bad = "Basic " + base64.b64encode(b"anyone:wrong").decode()
        self.assertEqual(self.req("GET", "/api/consumables", headers={"Authorization": good})[0], 200)
        self.assertEqual(self.req("GET", "/api/consumables", headers={"Authorization": bad})[0], 401)
        self.assertEqual(self.req("GET", "/api/consumables", headers={"Authorization": "Basic !!!"})[0], 401)


class TestDataAndConfig(Base):
    def test_daily_backup_is_a_valid_db_and_prunes(self):
        self.jreq("POST", "/api/consumables/1/adjust", {"delta": 1})
        server.daily_backup()
        bdir = server.DATA_DIR / "backups"
        todays = list(bdir.glob("inventory-*.db"))
        self.assertEqual(len(todays), 1)
        with closing(sqlite3.connect(todays[0])) as c:
            self.assertGreaterEqual(c.execute("SELECT COUNT(*) FROM adjustments").fetchone()[0], 1)
        for d in ("2026-01-01", "2026-01-02", "2026-01-03", "2026-01-04"):
            (bdir / f"inventory-{d}.db").write_bytes(b"x")
        (bdir / "inventory-before-fix.db").write_bytes(b"x")  # hand-made backups are never pruned
        server.daily_backup()
        names = sorted(p.name for p in bdir.glob("inventory-2*.db"))
        self.assertEqual(len(names), 3)                      # backup_keep = 3 in these tests
        self.assertIn(todays[0].name, names)
        self.assertTrue((bdir / "inventory-before-fix.db").exists())

    def test_history_csv_export(self):
        self.jreq("POST", "/api/consumables/1/adjust", {"delta": 2, "note": "x"})
        server._last_export = None
        server.export_history_csv()
        out = server.DATA_DIR / "history" / "adjustments-log.csv"
        with out.open() as f:
            rows = list(csv.reader(f))
        self.assertEqual(rows[0], ["timestamp", "name", "old_qty", "new_qty", "delta", "note"])
        self.assertEqual(rows[-1][1:], ["Cat6 6ft", rows[-1][2], rows[-1][3], "2", "x"])

    def test_env_refs_and_env_file(self):
        os.environ["LI_TEST_TOKEN"] = "abc"
        self.assertEqual(server.resolve_env_refs({"a": "env:LI_TEST_TOKEN", "b": ["env:LI_TEST_TOKEN", 1]}),
                         {"a": "abc", "b": ["abc", 1]})
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / ".env"
            p.write_text("# c\nLI_TEST_A=1\nLI_TEST_TOKEN=ignored\nLI_TEST_Q=\"quoted\"\n")
            server.load_env_file(p)
        self.assertEqual(os.environ["LI_TEST_A"], "1")
        self.assertEqual(os.environ["LI_TEST_TOKEN"], "abc")  # an existing variable wins over .env
        self.assertEqual(os.environ["LI_TEST_Q"], "quoted")

    def test_load_config_rejects_placeholders(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "config.json"
            p.write_text(json.dumps({"snipeit_url": "https://your-snipeit-instance.example.com", "snipeit_api_token": "x"}))
            with self.assertRaises(SystemExit):
                server.load_config(p)
            p.write_text(json.dumps({"snipeit_url": "https://snipe.viam.localnet/", "snipeit_api_token": ""}))
            with self.assertRaises(SystemExit):
                server.load_config(p)
            p.write_text(json.dumps({"snipeit_url": "https://snipe.viam.localnet/", "snipeit_api_token": "t"}))
            self.assertEqual(server.load_config(p)["snipeit_url"], "https://snipe.viam.localnet")


if __name__ == "__main__":
    unittest.main()
