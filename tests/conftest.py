"""A small stateful fake of DreamHost's /v1 DNS API on a local port (never leaves the machine).

Modelled on the fake used by certbot-dns-dreamhost-api: Bearer auth, filtered
``GET /v1/dns/{zone}`` (404 for an unknown zone), ``POST``/``DELETE`` -> 202 + task,
``GET /v1/tasks/{taskId}``, and the JSON error body. A records use ``fields.ip``.
"""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

import pytest

API_KEY = "fake-test-key"


class FakeDreamHost:
    def __init__(self):
        self.zones = {"example.com": []}
        self.tasks = {}
        self.requests = []  # (method, path)
        self.bodies = []  # (method, json_body)
        self.task_polls_needed = 0
        self.final_task_status = "success"
        self.next_id = 100

    def add(self, zone, name, rtype, value, protected=False):
        self.zones.setdefault(zone, []).append({
            "name": name, "domain": zone if name == "@" else f"{name}.{zone}",
            "type": rtype, "value": value, "fields": {"ip": value},
            "isProtected": protected, "managedBy": None})

    def values(self, zone, name, rtype):
        return sorted(r["value"] for r in self.zones.get(zone, [])
                      if r["name"] == name and r["type"] == rtype)

    def writes(self):
        return [m for m, p in self.requests if m in ("POST", "PUT", "DELETE")]

    def handle(self, method, path, headers, body):
        self.requests.append((method, path))
        self.bodies.append((method, body))
        if headers.get("Authorization") != f"Bearer {API_KEY}":
            return 401, {"code": "unauthorized", "message": "bad key"}
        url = urlparse(path)
        parts = [unquote(p) for p in url.path.split("/") if p]
        if parts[:2] == ["v1", "tasks"] and len(parts) == 3:
            task = self.tasks.get(parts[2])
            if task is None:
                return 404, {"code": "task_not_found", "message": "no task"}
            task["polls"] += 1
            status = "scheduled" if task["polls"] <= self.task_polls_needed else self.final_task_status
            return 200, {"status": status, "taskId": parts[2]}
        if parts[:2] != ["v1", "dns"] or len(parts) != 3:
            return 404, {"code": "not_found", "message": "no route"}
        zone = parts[2].lower()
        if zone not in self.zones:
            return 404, {"code": "domain_not_found", "message": "The domain was not found."}
        records = self.zones[zone]
        query = parse_qs(url.query)
        if method == "GET":
            names = query["name"][0].split(",") if "name" in query else None
            types = query["type"][0].split(",") if "type" in query else None
            data = [r for r in records if (names is None or r["name"] in names)
                    and (types is None or r["type"] in types)]
            return 200, {"data": data}
        if method == "POST":
            for rec in body["records"]:
                ip = rec["fields"]["ip"]
                if any(r["name"] == rec["name"] and r["type"] == rec["type"] and r["value"] == ip
                       for r in records):
                    return 409, {"code": "dns_record_already_exists", "message": "exists"}
                self.add(zone, rec["name"], rec["type"], ip)
            return 202, self._task()
        if method == "PUT" and getattr(self, "put_fails", False):
            return 400, {"code": "invalid_parameter", "message": "Invalid request parameters."}
        if method == "PUT":
            cur = (body or {}).get("currentRecord") or {}
            new = (body or {}).get("newRecord") or {}
            for r in records:
                if (r["name"], r["type"], r["value"]) == (cur.get("name"), cur.get("type"),
                                                         cur.get("value")):
                    if r["isProtected"]:
                        return 403, {"code": "dns_record_protected", "message": "protected"}
                    ip = (new.get("fields") or {}).get("ip")
                    r["value"] = ip
                    r["fields"] = {"ip": ip}
                    return 202, self._task()
            return 404, {"code": "dns_record_not_found", "message": "not found"}
        if method == "DELETE":
            crit = body["record"]
            for r in records:
                if (r["name"], r["type"], r["value"]) == (crit["name"], crit["type"], crit["value"]):
                    if r["isProtected"]:
                        return 403, {"code": "dns_record_protected", "message": "protected"}
                    records.remove(r)
                    return 202, self._task()
            return 404, {"code": "dns_record_not_found", "message": "not found"}
        return 405, {}

    def _task(self):
        self.next_id += 1
        tid = str(self.next_id)
        self.tasks[tid] = {"polls": 0}
        return {"status": "scheduled", "taskId": tid}


@pytest.fixture
def fake():
    state = FakeDreamHost()

    class Handler(BaseHTTPRequestHandler):
        def _serve(self):
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw) if raw else None
            status, payload = state.handle(self.command, self.path, dict(self.headers), body)
            data = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PUT = do_DELETE = _serve

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01},
                              daemon=True)
    thread.start()
    state.url = f"http://127.0.0.1:{server.server_address[1]}/v1"
    yield state
    server.shutdown()
    server.server_close()
