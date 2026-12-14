"""Offline synthetic fixture. Replaces every device request before the UI is used."""
import base64
import json
import os
from pathlib import Path
import sys
import secrets
import tempfile
import threading
from types import SimpleNamespace
from urllib.parse import urlsplit

import requests

ROOT = Path(__file__).resolve().parent
SITE = ROOT.parent
temp = tempfile.TemporaryDirectory(dir=ROOT)
work = Path(temp.name)
(work / "paths.json").write_text(json.dumps({"R750": {}}))
OLD, NEW = ("SYNTHETIC_VALUE_" + secrets.token_hex(16) for _ in range(2))
WEB = os.environ.pop("FIXTURE_LOGIN", None) or secrets.token_hex(24)
MARKER = "RESPONSE_SECRET_NOT_FOR_DISPLAY"
os.environ.update(CONFIG_PATH=str(work / "paths.json"), IP_PREFIX="192.0.2.",
                  FIRMWARE_ROOT=str(work), DATA_DIR=str(work), LOG_DIR=str(work),
                  LOG_FILE=str(work / "test.log"), TSR_LOCAL_ROOT=str(work / "test-tsr"),
                  TASK_HISTORY_FILE=str(work / "history.jsonl"), TASK_HISTORY_ENABLED="true",
                  FIRMWARE_STAGING_LOCK_PATH=str(work / "staging.lock"),
                  FIRMWARE_SERVER_LOCK_DIR=str(work / "locks"),
                  APP_AUTH_ENABLED="true", APP_USER="operator", APP_PASSWORD=WEB,
                  IDRAC_USERNAME="operator-test", IDRAC_OLD_PASSWORD=OLD, IDRAC_NEW_PASSWORD=NEW)
sys.path.insert(0, str(SITE))
A, B = "192.0.2.8", "192.0.2.9"
AUTH = {"Authorization": "Basic " + base64.b64encode(("operator:" + WEB).encode()).decode()}
ACTION = {**AUTH, "X-iDRAC-Action": "change-password"}


def response(status=200, **data):
    return SimpleNamespace(status_code=status, headers={"ETag": '"revision-A"'},
                           content=json.dumps(data).encode() if data else b"",
                           json=lambda: data)


class FakeDevices:
    def __init__(self):
        self.reset()

    def reset(self):
        self.mode = "ok"
        self.changed = set()
        self.calls = []
        self.writes = []
        self.blocked = threading.Event()
        self.release = threading.Event()
        self.account = None

    def request(self, session, method, url, auth, **opts):
        parts = urlsplit(url)
        ip = parts.hostname
        assert ip.startswith("192.0.2.") and parts.scheme == "https"
        self.calls.append((ip, method, parts.path))
        if auth != (core.USERNAME, NEW if ip in self.changed else OLD):
            return response(401, error=MARKER)
        if parts.path == core.SYSTEM_URI:
            assert method == "GET"
            if ip in self.changed and self.mode == "verify_failed":
                return response(401, error=MARKER)
            if ip in self.changed and self.account is session:
                raise AssertionError("verification must use a fresh login")
            tag = "OTHER" if self.mode == "changed_sn" else "LAB" + ip.split(".")[-1].zfill(4)
            return response(SKU=tag, SerialNumber=tag, Model="PowerEdge R750",
                            PowerState="On", Password=MARKER)
        assert opts["allow_redirects"] is False and opts["verify"] and not session.trust_env
        uri = core.ACCOUNTS_URI + "/2"
        if parts.path == core.ACCOUNTS_URI:
            assert method == "GET"
            member = {"@odata.id": "https://unexpected.invalid/" if self.mode == "foreign" else uri}
            return response(Members=[member, member] if self.mode == "ambiguous" else [member])
        assert parts.path == uri
        if method == "GET":
            return response(UserName=core.USERNAME, Password=MARKER)
        assert method == "PATCH" and opts["json"] == {"Password": NEW}
        assert opts["headers"] == {"If-Match": '"revision-A"'}
        self.account = session
        self.writes.append(ip)
        if self.mode == "wait":
            self.blocked.set()
            assert self.release.wait(5)
        if self.mode == "timeout":
            raise requests.Timeout(MARKER + NEW)
        if self.mode == "accepted":
            return response(202, description=MARKER)
        if self.mode == "decline":
            return response(403, error=MARKER)
        if self.mode == "body_error":
            return response(200, error=MARKER)
        self.changed.add(ip)
        return response(200, internal=MARKER) if self.mode == "ok200" else response(204)


device = FakeDevices()


def fake_request(session, *args, **kwargs):
    return device.request(session, *args, **kwargs)


requests.Session.request = fake_request
import web_app as web
import firmware_core as core


if __name__ == "__main__":
    import signal
    from werkzeug.serving import make_server
    def graceful_stop(*args):
        raise SystemExit(0)
    signal.signal(signal.SIGTERM, graceful_stop)
    # Emulate only the report operation for the browser. No device access.
    def demo_report(self, service_tag, selectors):
        return {"local_path": "synthetic/" + service_tag + "/TSR_" + service_tag + ".zip"}
    core.RedfishFirmwareUpdater.collect_support_assist_report = demo_report
    # This route is present only on the ephemeral loopback test server.
    @web.app.get("/__synthetic/counts")
    def counts():
        return {"writes": device.writes, "requests": len(device.calls)}

    server = make_server("127.0.0.1", 0, web.app, threaded=True)
    print(server.server_port, flush=True)
    server.serve_forever()
