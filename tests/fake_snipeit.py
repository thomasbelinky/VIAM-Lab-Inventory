"""A small fake Snipe-IT API (stdlib only) for the tests. Mimics the behaviours the
real one has that matter here: Bearer auth, wrapped create/update replies, relations
hydrated from *_id fields, HTTP 200 + {"status": "error"} validation failures, and
errors for unknown ids."""
import json
import re
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

TOKEN = "test-token"


class FakeSnipe:
    def __init__(self):
        self.lock = threading.Lock()
        self.categories = [{"id": 1, "name": "Cables"}, {"id": 2, "name": "Computers"}]
        self.locations = [{"id": 1, "name": "Lab Closet"}]
        self.manufacturers = []
        self.suppliers = []
        self.next_lookup_id = 100
        self.next_id = 3
        self.calls = []  # (method, path)
        self.items = {
            1: {"id": 1, "name": "Cat6 6ft", "qty": 10, "min_amt": 2, "model_number": "CAT6-6",
                "category_id": 1, "location_id": 1, "image": None},
            2: {"id": 2, "name": "Raspberry Pi 5 8GB", "qty": 5, "min_amt": 2,
                "category_id": 2, "location_id": 1, "image": None},
        }

    def _find(self, rows, rid):
        return next(({"id": r["id"], "name": r["name"]} for r in rows if r["id"] == rid), None)

    def hydrate(self, it):
        out = dict(it)
        out["category"] = self._find(self.categories, it.get("category_id"))
        out["location"] = self._find(self.locations, it.get("location_id"))
        out["manufacturer"] = self._find(self.manufacturers, it.get("manufacturer_id"))
        out["supplier"] = self._find(self.suppliers, it.get("supplier_id"))
        return out

    def lookup(self, kind):
        return {"categories": self.categories, "locations": self.locations,
                "manufacturers": self.manufacturers, "suppliers": self.suppliers}[kind]


def make_handler(state):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _reply(self, status, obj):
            body = json.dumps(obj).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _body(self):
            n = int(self.headers.get("Content-Length") or 0)
            return json.loads(self.rfile.read(n) or b"{}")

        def _handle(self, method):
            path = self.path.split("?")[0]
            with state.lock:
                state.calls.append((method, path))
                if self.headers.get("Authorization") != f"Bearer {TOKEN}":
                    return self._reply(401, {"message": "Unauthenticated."})

                m = re.match(r"^/api/v1/(categories|locations|manufacturers|suppliers)$", path)
                if m:
                    rows = state.lookup(m.group(1))
                    if method == "GET":
                        return self._reply(200, {"total": len(rows), "rows": rows})
                    body = self._body()
                    row = {"id": state.next_lookup_id, "name": body["name"]}
                    state.next_lookup_id += 1
                    rows.append(row)
                    return self._reply(200, {"status": "success", "payload": row})

                if path == "/api/v1/consumables":
                    if method == "GET":
                        rows = [state.hydrate(i) for i in state.items.values()]
                        return self._reply(200, {"total": len(rows), "rows": rows})
                    body = self._body()
                    if not body.get("name"):
                        return self._reply(200, {"status": "error", "messages": {"name": ["The name field is required."]}})
                    item = dict(body)
                    item["id"] = state.next_id
                    state.next_id += 1
                    if item.get("image"):
                        item["image"] = f"https://snipe.test/uploads/{item['id']}.png"
                    state.items[item["id"]] = item
                    return self._reply(200, {"status": "success", "payload": state.hydrate(item)})

                m = re.match(r"^/api/v1/consumables/(\d+)$", path)
                if m:
                    item_id = int(m.group(1))
                    if item_id not in state.items:
                        return self._reply(404, {"message": "Consumable not found"})
                    if method == "GET":
                        return self._reply(200, state.hydrate(state.items[item_id]))
                    body = self._body()
                    if body.get("name") == "REJECT ME":
                        return self._reply(200, {"status": "error", "messages": {"name": ["That name is not allowed."]}})
                    if body.get("image"):
                        body["image"] = f"https://snipe.test/uploads/{item_id}-new.png"
                    state.items[item_id].update(body)
                    return self._reply(200, {"status": "success", "payload": state.hydrate(state.items[item_id])})

                self._reply(404, {"message": "no such route"})

        def do_GET(self):
            self._handle("GET")

        def do_POST(self):
            self._handle("POST")

        def do_PATCH(self):
            self._handle("PATCH")

    return H


def start_fake():
    state = FakeSnipe()
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(state))
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    return state, httpd, f"http://127.0.0.1:{httpd.server_address[1]}"
