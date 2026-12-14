"""Only synthetic data. Use unittest discovery with -s tests."""
import json
import threading
import time
import unittest
from unittest.mock import patch

from fake_devices import A, B, AUTH, ACTION, MARKER, OLD, NEW, core, web, device, work


class Actions(unittest.TestCase):
    def setUp(self):
        device.reset()
        web.servers.clear()
        self.client = web.app.test_client()
        self.load()

    def state(self):
        return self.client.get("/api/state", headers=AUTH).get_json()

    def load(self, octets="8,9"):
        r = self.client.post("/api/load", json={"octets": octets}, headers=AUTH)
        self.assertEqual(r.status_code, 200)
        for _ in range(200):
            rows = self.state()["servers"]
            if rows and all(not r["running"] for r in rows):
                self.data = {r["ip"]: {"sn": r["sn"], "ticket": r["password_ticket"]} for r in rows}
                return rows
            time.sleep(.01)
        self.fail("load timeout")

    def click(self, ip=A, body=None, headers=None):
        return self.client.post("/api/password/" + ip, json=self.data[ip] if body is None else body,
                                headers=ACTION if headers is None else headers)

    def tearDown(self):
        data = json.dumps(self.state()) + self.client.get("/api/history", headers=AUTH).get_data(as_text=True)
        data += (work / "test.log").read_text()
        if (work / "history.jsonl").exists():
            data += (work / "history.jsonl").read_text()
        for value in [OLD, NEW, MARKER]:
            self.assertNotIn(value, data)
        self.assertNotIn("login_status", json.dumps(self.state()))

    def test_output_sinks_hide_secrets(self):
        web.log("diagnostic " + NEW + " / " + OLD)
        web.log("Authorization: " + MARKER)
        web.record_task_event("tsr", A, "failed", "Password: " + MARKER)
        web.set_server(A, last_result={"nested": [{"Password": MARKER}], "message": OLD})
        r = core.RedfishFirmwareUpdater(A, web.log)
        fake = type("Response", (), {"status_code": 403, "text": MARKER})()
        self.assertNotIn(MARKER, r.response_error_text(fake))

    def test_stale_workbench_row_is_rejected(self):
        if "row_id" not in self.state()["servers"][0]:
            self.skipTest("additional UI contract")
        old = self.state()["servers"][0]["row_id"]
        self.load()
        for op in ("update", "tsr"):
            r = self.client.post("/api/" + op + "/" + A, headers={**AUTH, "X-Device-Row": old})
            self.assertEqual(r.status_code, 409)
        self.assertFalse(device.writes)

    def test_workbench_partial_and_false_positive_not_shown_as_success(self):
        if "firmware_state" not in self.state()["servers"][0]:
            self.skipTest("additional UI contract")
        for completed, outcome in [([], "failed"), (["component"], "partial")]:
            web.set_server(A, operation="update", status="success", running=False,
                           last_result={"failed": ["test"], "completed": completed, "jobs_created": []})
            self.assertEqual(self.state()["servers"][0]["firmware_state"], outcome)
    def test_load_refresh_and_cancel_are_read_only(self):
        for _ in range(2):
            self.assertEqual(self.client.get("/", headers=AUTH).status_code, 200)
            self.state()
            self.client.get("/api/history", headers=AUTH)
        self.assertEqual(self.client.get("/health").status_code, 200)
        self.assertTrue(all(method == "GET" for _, method, _ in device.calls))
        self.assertFalse(device.writes)

    def test_one_device_exact_account_no_replay_no_follow_on(self):
        self.assertEqual(self.click(B).get_json()["state"], "verified")
        self.assertEqual(device.writes, [B])
        self.assertEqual(self.click(B).status_code, 409)
        self.assertEqual(device.writes, [B])
        rows = self.load()
        self.assertEqual(rows[1]["password_state"], "verified")
        self.assertIsNone(rows[1]["password_ticket"])
        self.assertEqual(self.click(B).status_code, 409)
        self.assertEqual(web.servers[A]["password_state"], "required")
        self.assertEqual([c for c in device.calls if c[1] != "GET"],
                         [(B, "PATCH", core.ACCOUNTS_URI + "/2")])
        self.assertEqual(web.update_queue.qsize() + web.tsr_queue.qsize(), 0)

    def test_200_needs_fresh_verified_login(self):
        device.mode = "ok200"
        r = self.click()
        self.assertEqual(r.status_code, 200)
        self.assertNotIn(MARKER, r.get_data(as_text=True))
        self.assertEqual(device.calls[-1], (A, "GET", core.SYSTEM_URI))

    def test_invalid_identity_ticket_auth_and_cross_origin(self):
        self.assertEqual(self.click(headers={}).status_code, 401)
        self.assertEqual(self.click(headers=AUTH).status_code, 403)
        self.assertEqual(self.click(headers={**ACTION, "Sec-Fetch-Site": "cross-site"}).status_code, 403)
        with patch.object(web, "APP_AUTH_ENABLED", False):
            self.assertEqual(self.click().status_code, 403)
        self.assertEqual(self.click(body={**self.data[A], "sn": "OTHER"}).status_code, 409)
        self.assertEqual(self.click(body={**self.data[A], "password": "untrusted"}).status_code, 400)
        self.assertEqual(self.click(body=self.data[B]).status_code, 409)
        self.assertEqual(self.click(ip="192.0.2.99", body=self.data[A]).status_code, 404)
        stale = self.data[A]
        self.load()
        self.assertEqual(self.click(body=stale).status_code, 409)
        self.assertFalse(device.writes)

    def test_sn_mismatch_ambiguous_account_or_foreign_uri_stops(self):
        for mode in ["changed_sn", "foreign", "ambiguous"]:
            device.mode = "ok"
            self.load()
            device.mode = mode
            self.assertEqual(self.click().status_code, 409)
        self.assertFalse(device.writes)

    def test_unverified_never_success_and_not_replayed(self):
        for mode in ["decline", "accepted", "timeout", "verify_failed", "body_error"]:
            with self.subTest(mode=mode):
                device.reset()
                self.load()
                device.mode = mode
                r = self.click()
                self.assertEqual(r.status_code, 409)
                self.assertFalse(r.get_json()["ok"])
                self.assertNotIn(MARKER, r.get_data(as_text=True))
                self.assertIn(r.get_json()["state"], ["failed", "unverified"])
                self.assertEqual(self.click().status_code, 409)
                self.assertEqual(device.writes, [A])
                self.assertIsNone(web.servers[A]["login_status"])

    def test_busy_or_queued_actions_refuse_password(self):
        for key, value in [("queued", True), ("operation", "tsr"), ("running", True)]:
            with patch.dict(web.servers[A], {key: value}):
                self.assertEqual(self.click().status_code, 409)
        with web._server_task_lock(A):
            self.assertEqual(self.click().status_code, 409)
        self.assertFalse(device.writes)

    def test_mutual_exclusion_load_and_duplicate_other_ip_usable(self):
        device.mode = "wait"
        replies = []
        t = threading.Thread(target=lambda: replies.append(self.click()))
        t.start()
        try:
            self.assertTrue(device.blocked.wait(3))
            for endpoint in ("update", "tsr"):
                res = self.client.post("/api/" + endpoint + "/" + A, headers=AUTH)
                self.assertEqual(res.status_code, 409)
            self.assertEqual(self.click().status_code, 409)
            self.assertEqual(self.client.post("/api/load", headers=AUTH, json={"octets": "8"}).status_code, 409)
            self.assertEqual(self.client.post("/api/load", headers=AUTH, json={"octets": "9"}).status_code, 200)
            self.assertEqual(web.servers[A]["operation"], "password")
        finally:
            device.release.set()
            t.join(5)
        self.assertEqual(replies[0].status_code, 200)
        self.assertEqual(device.writes, [A])
        for _ in range(100):
            if not web.servers[B]["running"]:
                break
            time.sleep(.01)
        self.assertEqual(web.servers[B]["password_state"], "required")

    def test_firmware_and_tsr_queue_never_write_password(self):
        self.assertEqual(self.client.post("/api/update/" + A, headers=AUTH).status_code, 409)
        device.changed.add(A)
        self.load()
        self.assertEqual(self.client.post("/api/update/" + A, headers=AUTH).status_code, 202)
        web.update_queue.join()
        self.assertEqual(web.servers[A]["last_result"]["jobs_created"], [])
        with patch.object(core.RedfishFirmwareUpdater, "collect_support_assist_report",
                          return_value={"local_path": "synthetic.zip"}) as collector:
            self.assertEqual(self.client.post("/api/tsr/" + B, headers=AUTH).status_code, 202)
            web.tsr_queue.join()
            collector.assert_called_once()
        result = core.update_one_server_with_cached_info(B, {"R750": {}}, lambda msg: None,
                                                        web.servers[B]["server_info"], "old")
        self.assertTrue(result["failed"])
        self.assertFalse(device.writes)
        self.assertTrue(all(m == "GET" for _, m, _ in device.calls))


if __name__ == "__main__":
    unittest.main()
