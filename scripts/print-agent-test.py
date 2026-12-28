#!/usr/bin/env python3
"""roles/print_host/files/print-agent over HTTP: who may call it, which names, addresses and devices it takes, what it
asks of CUPS. CUPS (its socket, lpadmin) and the printer are stand-ins on this machine."""
import http.client
import http.server
import importlib.machinery
import importlib.util
import json
import os
import socketserver
import struct
import tempfile
import threading
import unittest
from pathlib import Path

AGENT = Path(__file__).resolve().parent.parent / "roles/print_host/files/print-agent"
TOKEN = "t" * 40
DRIVERLESS = {"ipp-features-supported": ["airprint-1.8"], "document-format-supported": ["application/pdf", "image/urf"]}


def load():
    loader = importlib.machinery.SourceFileLoader("print_agent", str(AGENT))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader("print_agent", loader))
    loader.exec_module(module)
    return module


def ipp(status, groups):
    out = struct.pack(">BBHI", 2, 0, status, 1)
    for tag, attrs in groups:
        out += bytes([tag])
        for name, values in attrs.items():
            for i, value in enumerate(values):
                kind, data = (0x21, struct.pack(">i", value)) if isinstance(value, int) else (0x44, value.encode())
                key = name.encode() if i == 0 else b""
                out += bytes([kind]) + struct.pack(">H", len(key)) + key + struct.pack(">H", len(data)) + data
    return out + b"\x03"


class Ipp(http.server.BaseHTTPRequestHandler):
    """Answers each POST with server.reply(operation, body); records the Authorization header."""
    def log_message(self, *args):
        pass

    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.seen.append((struct.unpack(">H", body[2:4])[0], self.headers.get("Authorization")))
        self.server.bodies.append(body)
        status, data = self.server.reply(struct.unpack(">H", body[2:4])[0], body)
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class UnixServer(socketserver.ThreadingUnixStreamServer):
    daemon_threads = True

    def get_request(self):
        return super().get_request()[0], ("local", 0)


def serve(server, reply=None):
    server.seen, server.bodies, server.reply = [], [], reply
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class PrintAgent(unittest.TestCase):
    def setUp(self):
        self.m = load()
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory(prefix="print-agent-")))
        self.queues = {"office": {"printer-name": ["office"], "printer-state": [3], "printer-state-reasons": ["none"],
                                  "device-uri": ["ipp://127.0.0.9/ipp/print"], "marker-names": ["Black"], "marker-levels": [40]}}
        self.jobs = [{"job-id": [7], "job-name": ["Report"], "job-originating-user-name": ["alice"], "job-state": [3]}]
        self.cups = serve(UnixServer(str(self.tmp / "cups.sock"), Ipp), self.cups_reply)
        self.device_attrs, self.device_status = DRIVERLESS, 200
        self.device = serve(http.server.ThreadingHTTPServer(("127.0.0.1", 0), Ipp), lambda op, body: (
            self.device_status, ipp(0, [(4, self.device_attrs)])))
        self.calls = self.tmp / "calls"
        self.lpadmin(0)
        (self.tmp / "testprint").write_bytes(b"#PDF-BANNER\n")
        cups = self.m.Cups(str(self.tmp / "cups.sock"), str(self.tmp / "lpadmin"), str(self.tmp / "testprint"))
        self.agent = self.m.Agent(cups, "127.0.0.0/24", port=self.device.server_port, tries=2, timeout=2)
        self.http = serve(http.server.ThreadingHTTPServer(("127.0.0.1", 0), self.m.Handler))
        self.http.agent, self.http.token = self.agent, TOKEN.encode()
        for server in (self.cups, self.device, self.http):
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)

    def lpadmin(self, code):
        path = self.tmp / "lpadmin"
        path.write_text(f'#!/bin/sh\necho "$*" >> {self.calls}\necho "it failed" >&2\nexit {code}\n')
        path.chmod(0o755)

    def cups_reply(self, op, body):
        if op == 0x4002:
            return 200, ipp(0, [(4, q) for q in self.queues.values()]) if self.queues else ipp(0x0406, [])
        return 200, ipp(0, [(2, j) for j in self.jobs])

    def call(self, method, path, body=None, token=TOKEN, raw=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.http.server_port, timeout=10)
        conn.request(method, path, raw if raw is not None else json.dumps(body) if body is not None else None,
                     {"Authorization": f"Bearer {token}"} if token else {})
        answer = conn.getresponse()
        out = json.loads(answer.read())
        conn.close()
        return answer.status, out

    def add(self, name="new", address="127.0.0.1"):
        status, out = self.call("POST", "/v1/printers", {"name": name, "address": address})
        return status, out.get("error")

    def ran(self):
        return self.calls.read_text().splitlines() if self.calls.exists() else []

    def test_every_call_needs_the_token(self):
        for token in (None, "", "wrong", TOKEN[:-1], TOKEN + "t", "\xe9" * 40):
            for method, path in (("GET", "/v1/printers"), ("POST", "/v1/printers"), ("DELETE", "/v1/printers/office"),
                                 ("POST", "/v1/printers/office/test-page"), ("GET", "/")):
                with self.subTest(token=token, method=method, path=path):
                    self.assertEqual(self.call(method, path, token=token), (401, {"error": "unauthorized"}))
        self.assertEqual((self.cups.seen, self.ran()), ([], []))

    def test_the_list_names_every_printer_and_job_as_an_administrator_sees_them(self):
        status, out = self.call("GET", "/v1/printers")
        self.assertEqual(status, 200)
        (printer,) = out["printers"]
        self.assertEqual((printer["name"], printer["state"], printer["address"], printer["warnings"]), ("office", "idle", "127.0.0.9", []))
        self.assertEqual(printer["supplies"], [{"name": "Black", "percent": 40}])
        self.assertEqual((printer["jobs"][0]["title"], printer["jobs"][0]["user"], printer["jobs"][0]["state"]), ("Report", "alice", "waiting"))
        self.assertTrue(all((auth or "").startswith("PeerCred ") for _, auth in self.cups.seen), self.cups.seen)

    def test_no_printers_is_an_empty_list(self):
        self.queues = {}
        self.assertEqual(self.call("GET", "/v1/printers")[1]["printers"], [])

    def test_a_driverless_printer_is_added_at_high_quality(self):
        self.assertEqual(self.add(), (201, None))
        self.assertEqual(self.ran(), ["-p new -E -v ipp://127.0.0.1/ipp/print -m everywhere -o print-quality-default=5"])

    def test_names_and_addresses_it_refuses(self):
        for name in ("", "-x", "x-", "Office", "a b", "a/b", "../x", "x" * 33, "a\n", 5, None):
            with self.subTest(name=name):
                self.assertEqual(self.add(name=name), (422, "bad_name"))
        for address in ("192.0.2.1", "127.0.0.0", "127.0.0.255", "127.0.1.1", "localhost", "127.0.0.1:80", "127.0.0.1/x", "::1", "", 2130706433, None):
            with self.subTest(address=address):
                self.assertEqual(self.add(address=address), (422, "bad_address"))
        self.assertEqual(self.add(name="office"), (409, "name_in_use"))
        self.assertEqual((self.device.seen, self.ran()), ([], []))

    def test_every_other_device_gets_one_answer(self):
        refused = (422, "not_a_driverless_printer")
        for attrs in ({}, {**DRIVERLESS, "ipp-features-supported": ["page-overrides"]}, {**DRIVERLESS, "document-format-supported": ["application/pdf"]}):
            with self.subTest(attrs=attrs):
                self.device_attrs = attrs
                self.assertEqual(self.add(), refused)
        self.device_attrs, self.device_status = DRIVERLESS, 404
        self.assertEqual(self.add(), refused)
        self.agent.port = 1
        self.assertEqual(self.add(), refused)
        self.assertEqual(self.ran(), [])

    def test_a_printer_that_misses_the_first_request_is_asked_again(self):
        answers = [(500, b""), (200, ipp(0, [(4, DRIVERLESS)]))]
        self.device.reply = lambda op, body: answers.pop(0)
        self.assertEqual(self.add(), (201, None))

    def test_a_failed_add_leaves_no_half_made_printer(self):
        self.lpadmin(1)
        names = iter([set(), {"new"}])
        self.agent.cups.names = lambda: next(names)
        self.assertEqual(self.add(), (502, "cups_failed"))
        self.assertEqual(self.ran()[-1], "-x new")

    def test_remove_takes_only_a_printer_that_exists(self):
        for name in ("nope", "", "-x", "a/b", "%6fffice"):
            with self.subTest(name=name):
                self.assertEqual(self.call("DELETE", f"/v1/printers/{name}"), (404, {"error": "no_such_printer"}))
        self.assertEqual(self.ran(), [])
        self.assertEqual(self.call("DELETE", "/v1/printers/office")[0], 200)
        self.assertEqual(self.ran(), ["-x office"])

    def printed(self):
        """The queues a Print-Job went to, by the address in it."""
        jobs = [body for (op, _), body in zip(self.cups.seen, self.cups.bodies) if op == 0x0002]
        self.assertTrue(all(b"Test page" in body and body.endswith(b"\x03#PDF-BANNER\n") for body in jobs), jobs)
        return [self.m.ipp_response(body)[1][0][1]["printer-uri"][0].rpartition("/")[2] for body in jobs]

    def test_a_test_page_goes_to_that_queue_only(self):
        self.queues["den"] = {"printer-name": ["den"], "printer-state": [5]}
        self.assertEqual(self.call("POST", "/v1/printers/den/test-page"), (200, {}))
        self.assertEqual(self.printed(), ["den"])
        self.assertEqual(self.ran(), [])

    def test_no_test_page_without_a_queue_of_that_name(self):
        self.queues["test-page"] = {"printer-name": ["test-page"]}
        for path, code in (("/v1/printers/nope/test-page", "no_such_printer"), ("/v1/printers/Office/test-page", "no_such_printer"),
                           ("/v1/printers//test-page", "no_such_printer"), ("/v1/printers/a/office/test-page", "not_found"),
                           ("/v1/printers/test-page", "not_found"), ("/v1/test-pages", "not_found")):
            with self.subTest(path=path):
                self.assertEqual(self.call("POST", path), (404, {"error": code}))
        self.assertEqual(self.printed(), [])

    def test_a_queue_whose_test_page_still_waits_gets_no_second_one(self):
        own = {"job-id": [8], "job-name": ["Test page"], "job-originating-user-name": [self.agent.cups.user], "job-state": [3]}
        self.jobs.append(own)
        self.assertEqual(self.call("POST", "/v1/printers/office/test-page"), (200, {}))
        self.assertEqual(self.printed(), [])
        self.jobs[-1] = {**own, "job-originating-user-name": ["alice"]}
        self.assertEqual(self.call("POST", "/v1/printers/office/test-page"), (200, {}))
        self.assertEqual(self.printed(), ["office"])

    def test_a_queue_that_takes_no_test_page_is_said(self):
        # Accepts no jobs; removed meanwhile; an answer that names no job.
        for status, groups in ((0x0506, []), (0x0406, []), (0, [])):
            with self.subTest(status=status):
                self.cups.reply = lambda op, body: (200, ipp(status, groups)) if op == 0x0002 else self.cups_reply(op, body)
                self.assertEqual(self.call("POST", "/v1/printers/office/test-page"), (502, {"error": "cups_failed"}))

    def test_malformed_bodies(self):
        for raw in ("", "{", "[]", '{"name": "a"}', '{"name": "a", "address": "127.0.0.1", "uri": "x"}', "x" * 2000):
            with self.subTest(raw=raw[:20]):
                self.assertEqual(self.call("POST", "/v1/printers", raw=raw), (400, {"error": "bad_request"}))

    def test_one_change_at_a_time(self):
        with self.agent.changing:
            self.assertEqual(self.add(), (409, "busy"))
            self.assertEqual(self.call("POST", "/v1/printers/office/test-page"), (409, {"error": "busy"}))
            self.assertEqual(self.call("GET", "/v1/printers")[0], 200)

    def test_an_unreachable_or_broken_cups_is_said_plainly(self):
        self.cups.reply = lambda op, body: (200, b"\x02\x00\x00\x00\x00\x00\x00\x01\x04\x44\xff\xff")
        self.assertEqual(self.call("GET", "/v1/printers"), (502, {"error": "cups_unreachable"}))
        os.unlink(self.tmp / "cups.sock")
        for method, path in (("GET", "/v1/printers"), ("POST", "/v1/printers/office/test-page")):
            self.assertEqual(self.call(method, path), (502, {"error": "cups_unreachable"}))


if __name__ == "__main__":
    unittest.main()
