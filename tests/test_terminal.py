"""经由回环接口和终端本地文件验证重试及身份隔离。"""

import http.client
import json
import os
from threading import Thread

from transferdesk.client import Client
from transferdesk.contract import Fault
from transferdesk.credentials import files
from transferdesk.http_gateway import MAX_BODY, Server
from transferdesk.terminal_queue import Queue
from support import TRIP, Scenario


class Terminal(Scenario):
    def setUp(self):
        super().setUp()
        self.server = Server(0, self.gateway)
        self.thread = Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.02})
        self.thread.start()
        self.addCleanup(self.close)
        self.client = Client(self.server.server_port, self.badges["ward-planner"])

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)

    def wire(self, path, body=None, headers=None, method="POST"):
        headers = {"Content-Type": "application/json"} if headers is None else headers
        conn = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=3)
        try:
            conn.request(method, path, body=body, headers=headers)
            reply = conn.getresponse()
            return reply.status, reply.headers, json.loads(reply.read())
        finally:
            conn.close()

    def test_local_http_runs_real_credentialed_requests_and_disallows_foreign_hostname(self):
        cert = self.client.execute("request-trip", "wire-create", self.trip_document())
        self.assertEqual(cert["stage"], "requested")
        repeated = self.client.execute("request-trip", "wire-create", self.trip_document())
        self.assertEqual(repeated, cert)
        stranger = Client(self.server.server_port, self.badges["other-auditor"])
        self.fault("not_found", stranger.execute, "view-trip", "cross-query", {"trip": TRIP})
        body = b"{}"
        code, _, data = self.wire("/v1/challenges", body,
                                  {"Host": "synthetic.invalid", "Content-Type": "application/json"})
        self.assertEqual((code, data["error"]["code"]), (400, "invalid_host"))

    def test_http_reports_protocol_rejections_in_json(self):
        scenarios = [
            (self.wire("/v1/challenges", b'{"k":1,"k":2}'), 400, "invalid_json"),
            (self.wire("/v1/challenges", b'{"k":Infinity}'), 400, "invalid_json"),
            (self.wire("/v1/challenges", b'{"k":"\\ud800"}'), 400, "invalid_json"),
            (self.wire("/v1/challenges", b"{}",
                       {"Content-Type": "text/plain"}), 415, "invalid_media"),
            (self.wire("/v1/challenges", b"x" * (MAX_BODY + 1)), 413, "body_limit"),
            (self.wire("/v1/challenges", method="GET"), 405, "invalid_method"),
        ]
        for (code, headers, response), expected_status, message in scenarios:
            self.assertEqual(code, expected_status)
            self.assertEqual(response["error"]["code"], message)
            self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(scenarios[-1][0][1]["Allow"], "POST")
        self.assertEqual(self.gateway.inspect()["counts"]["trips"], 0)

    def test_queued_command_retries_after_lost_response_and_different_person_cannot_read(self):
        client = self.client
        path = self.root / "outbox.sqlite3"
        queue = Queue(path, self.clock)
        doc = self.trip_document()
        prepared = queue.prepare(client.badge, "request-trip", "queued-booking", doc)
        self.assertEqual(prepared["state"], "pending")
        self.assertEqual(queue.prepare(client.badge, "request-trip", "queued-booking", doc), prepared)
        self.fault("queue_duplicate", queue.prepare, client.badge, "request-trip",
                   "queued-booking", doc | {"equipment": ["lift"]})
        self.assertEqual(queue.waiting(self.badges["backup-ward"], 10), [])
        self.fault("not_found", queue.status, self.badges["backup-ward"], "queued-booking")

        class LostReply:
            badge = client.badge

            def execute(self, *args):
                client.execute(*args)
                raise Fault("unreachable", "合成连接中断", 503)

        pending = queue.send(LostReply(), 10)["items"][0]
        self.assertEqual(pending["state"], "pending")
        self.assertEqual(pending["attempts"], 1)
        self.assertEqual(self.gateway.inspect()["counts"]["trips"], 1)
        resumed = Queue(path, self.clock).send(client, 10)["items"][0]
        self.assertEqual(resumed["state"], "applied")
        self.assertEqual(resumed["result"]["trip"], TRIP)
        self.assertEqual(resumed["attempts"], 2)
        self.assertEqual(queue.send(client, 10)["items"], [])

    def test_exclusive_badge_file_never_overwrites_existing_device_or_symlink(self):
        badge = self.badges["ward-planner"]
        doc = {"badge": badge.code, "worker": badge.worker, "key": badge.key.hex(), "valid_until": badge.valid_until}
        path = self.root / "sample.badge"
        files.save_badge(path, doc)
        self.assertEqual(files.read_badge(path), badge)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        self.fault("file_exists", files.save_badge, path, doc)
        symlink = self.root / "proxy.badge"
        symlink.symlink_to(path)
        with self.assertRaises(OSError):
            files.read_badge(symlink)
        os.chmod(path, 0o644)
        self.fault("unsafe_file", files.read_badge, path)
