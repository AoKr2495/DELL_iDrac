"""Run the frozen 1.0.0 password action against an ephemeral loopback TLS fixture."""
import argparse
import base64
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
import hashlib
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import sys
import tarfile
import tempfile
import threading
import unittest
from unittest.mock import patch

import requests
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

IP = "127.0.0.1"
SN = "TESTTAG"
USER = "fixture-account"
WEB_USER = "fixture-operator"
WEB, OLD, NEW = (secrets.token_hex(24) for _ in range(3))
HERE = Path(__file__).resolve().parent
IMAGE_SHA = "ec2e707997e7454548654de79c5a3681ebc0204d0e2b40503598e95db5c2580f"
PIN = {"firmware_core.py": "d7395f34a58e61711f0e618b6a22caaf8a784fecec41bf7c67c0ab16a14fea4f",
       "web_app.py": "9d6f07805fc008ce90208802485c286d4dc72e0fc41003de463a234057b2b69a"}


PUBLIC_PIN = {
    "firmware_core.py": "45f89ba36d6db4079ee7364d9ca2a2110d16beb47f9aad9f328d56e91fa0518d",
    "web_app.py": "e371947c5bc7ab67f10e1799022b33ef67f6d9d6ce945adf8f1b14cfe4129094"
}


def basic(user, value):
    return "Basic " + base64.b64encode(f"{user}:{value}".encode()).decode()


def load_sources(path, tmp):
    """Only two pinned Python files. Never extract a tar tree or read a site config."""
    if path.is_dir():
        files = {f: (path / f).read_bytes() for f in PIN}
    else:
        raw = path.read_bytes()
        if hashlib.sha256(raw).hexdigest() != IMAGE_SHA:
            raise RuntimeError("Expected the approved 1.0.0 image.tar")
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tf:
            layer = json.load(tf.extractfile("manifest.json"))[0]["Layers"][-1]
            with tarfile.open(fileobj=io.BytesIO(tf.extractfile(layer).read()), mode="r:") as app:
                files = {f: app.extractfile("app/" + f).read() for f in PIN}
    for name, data in files.items():
        if hashlib.sha256(data).hexdigest() != (PUBLIC_PIN if path.is_dir() else PIN)[name]:
            raise RuntimeError("Source differs from approved release: " + name)
        (tmp / name).write_bytes(data)
    sys.path.insert(0, str(tmp))


def certificate(name, issuer=None, address=None):
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.now(timezone.utc)
    builder = (x509.CertificateBuilder().subject_name(subject)
               .issuer_name(issuer[0].subject if issuer else subject)
               .serial_number(x509.random_serial_number()).public_key(key.public_key())
               .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(hours=1))
               .add_extension(x509.BasicConstraints(ca=not issuer, path_length=None), critical=True)
               .add_extension(x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False))
    if issuer:
        builder = (builder.add_extension(x509.SubjectAlternativeName(
                       [x509.IPAddress(ipaddress.ip_address(address))]), critical=False)
                   .add_extension(x509.AuthorityKeyIdentifier.from_issuer_public_key(
                       issuer[1].public_key()), critical=False))
    return builder.sign(issuer[1] if issuer else key, hashes.SHA256()), key


def contexts(tmp):
    trusted = certificate("synthetic-ca")
    rogue = certificate("other-synthetic-ca")
    pem = serialization.Encoding.PEM
    ca = tmp / "trusted.pem"
    ca.write_bytes(trusted[0].public_bytes(pem))
    options = {}
    for name, issuer, address in (("valid", trusted, IP), ("foreign", rogue, IP),
                                  ("wrong-ip", trusted, "127.0.0.2")):
        cert, key = certificate(name, issuer, address)
        pair = tmp / (name + ".pem")
        pair.write_bytes(key.private_bytes(pem, serialization.PrivateFormat.PKCS8,
                                           serialization.NoEncryption()) + cert.public_bytes(pem))
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(pair)
        options[name] = ctx
    return str(ca), options


class Loopback(HTTPServer):
    def get_request(self):
        conn, addr = super().get_request()
        conn.settimeout(3)
        self.handshakes += 1
        kind = self.switch.get(self.handshakes, "valid")
        try:
            return self.certificates[kind].wrap_socket(conn, server_side=True), addr
        except OSError:
            conn.close()
            raise


class Handler(BaseHTTPRequestHandler):
    # Each request gets a fresh handshake so a trust failure can target PATCH or re-login.
    protocol_version = "HTTP/1.0"

    def log_message(self, *_):
        pass

    def handle_device(self):
        s = self.server
        s.received.append((self.command, self.path))
        auth_ok = self.headers.get("Authorization") == basic(USER, NEW if s.writes else OLD)
        payload = self.rfile.read(int(self.headers.get("Content-Length", 0)))
        ok = auth_ok and self.headers.get("Host") == IP
        code, data = 200, {}
        if not ok:
            code = 401
        elif self.path == core.SYSTEM_URI and self.command == "GET":
            s.identities += 1
            data = {"SKU": "OTHER" if s.identities == s.wrong_sn else SN}
            if s.writes and self.headers.get("Cookie"):
                code = 401
        elif self.path == core.ACCOUNTS_URI and self.command == "GET":
            data = {"Members": [{"@odata.id": account}]}
        elif self.path == account and self.command == "GET":
            data = {"UserName": USER, "@odata.id": account}
        elif self.path == account and self.command == "PATCH":
            if self.headers.get("If-Match") != '"fixture"' or json.loads(payload) != {"Password": NEW}:
                code = 412
            elif s.redirect:
                code = 307
            else:
                code = 204
                s.writes += 1
        else:
            code = 404
        self.send_response(code)
        self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json")
        self.send_header("ETag", '"fixture"')
        self.send_header("Set-Cookie", "fixture=present; Path=/; Secure")
        if code == 307:
            self.send_header("Location", "https://127.0.0.1/forbidden")
        self.end_headers()
        if code != 204:
            self.wfile.write(json.dumps(data).encode())

    do_GET = do_PATCH = handle_device


class PasswordTLS(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        web.servers.clear()
        self.client = web.app.test_client()
        self.ticket = secrets.token_hex(12)
        web.set_server(IP, sn=SN, server_info={"service_tag": SN}, login_status="old",
                       password_ticket=self.ticket, password_state="required")
        self.sent = []
        self.failures = []
        self.expected_verify = ca
        self.stack.enter_context(patch.dict(os.environ, {"REQUESTS_CA_BUNDLE": ca}))
        self.srv = server = Loopback((IP, 0), Handler)
        server.certificates = tls_contexts
        server.redirect = False
        server.handshakes = server.identities = server.writes = server.wrong_sn = 0
        server.switch, server.received = {}, []
        runner = threading.Thread(target=server.serve_forever, args=(0.01,), daemon=True)
        runner.start()
        self.stack.callback(server.server_close)
        self.stack.callback(runner.join, 2)
        self.stack.callback(server.shutdown)

        # Only reroute the local TCP port. The prepared request, URL, TLS, verification,
        # authentication and HTTP transport remain those of the shipped implementation.
        connect = socket.socket.connect
        lookup = socket.getaddrinfo
        send = requests.Session.send

        def connect_local(sock, destination):
            if destination != (IP, 443):
                raise RuntimeError("Blocked non-fixture connection")
            return connect(sock, server.server_address)

        def lookup_local(host, port, *args, **kwargs):
            if host != IP or int(port) != 443:
                raise RuntimeError("Blocked non-fixture lookup")
            return lookup(host, port, *args, **kwargs)

        def observe(session, req, **kw):
            self.sent.append((session, kw.get("verify"), kw.get("allow_redirects"),
                              session.trust_env, bool(kw.get("proxies"))))
            try:
                return send(session, req, **kw)
            except requests.exceptions.SSLError as exc:
                self.failures.append("mismatch" if "mismatch" in str(exc).lower() else "trust")
                raise

        self.stack.enter_context(patch.object(socket.socket, "connect", connect_local))
        self.stack.enter_context(patch.object(socket, "getaddrinfo", lookup_local))
        self.stack.enter_context(patch.object(requests.Session, "send", observe))

    def post(self, ip=IP, sn=SN, auth=True, ticket=None, site="same-origin"):
        headers = {"X-iDRAC-Action": "change-password", "Sec-Fetch-Site": site}
        if auth:
            headers["Authorization"] = basic(WEB_USER, WEB)
        result = self.client.post("/api/password/" + ip, headers=headers,
                                  json={"sn": sn, "ticket": ticket or self.ticket})
        self.assert_safe(result.get_data(as_text=True))
        return result

    def assert_safe(self, text):
        exposed = any(x in text for x in (WEB, OLD, NEW, basic(USER, OLD), basic(USER, NEW),
                                          basic(WEB_USER, WEB)))
        self.assertFalse(exposed, "Secret in a public output")

    def tearDown(self):
        for _, verify, follow, env, proxy in self.sent:
            self.assertEqual(verify, self.expected_verify)
            self.assertIs(follow, False)
            self.assertFalse(env or proxy)
        self.assertEqual(self.srv.handshakes, len(self.sent))
        self.assertLessEqual(sum(m == "PATCH" for m, _ in self.srv.received), 1)
        self.assert_safe(self.client.get("/api/state", headers={
            "Authorization": basic(WEB_USER, WEB)}).get_data(as_text=True))
        for path in (web.LOG_FILE, web.TASK_HISTORY_FILE):
            if path.exists():
                self.assert_safe(path.read_text())

    def test_auth_origin_ip_sn_ticket_before_network(self):
        self.assertEqual(self.post(auth=False).status_code, 401)
        self.assertEqual(self.post(site="cross-site").status_code, 403)
        self.assertEqual(self.post(ip="127.0.0.2").status_code, 404)
        self.assertEqual(self.post(sn="OTHER").status_code, 409)
        self.assertEqual(self.post(ticket="stale").status_code, 409)
        self.assertFalse(self.sent)

    def test_trusted_exact_ip_single_patch_fresh_login(self):
        result = self.post()
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.get_json()["state"], "verified")
        self.assertEqual(self.srv.received, expected)
        self.assertEqual(self.srv.writes, 1)
        self.assertIsNot(self.sent[0][0], self.sent[-1][0])
        self.assertFalse(self.failures)
        self.assertEqual(self.post().status_code, 409)
        self.assertEqual(len(self.sent), 6)

    def rejected(self, step, kind, failure):
        self.srv.switch[step] = kind
        response = self.post()
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.get_json()["state"], "unverified")
        self.assertEqual(self.srv.received, expected[:step - 1])
        self.assertEqual(self.srv.writes, int(step == 6))
        self.assertEqual(self.failures, [failure])
        self.assertEqual(self.post().status_code, 409)
        self.assertEqual(len(self.sent), step)

    def test_untrusted_initial(self):
        self.rejected(1, "foreign", "trust")

    def test_no_custom_ca_defaults_to_verification(self):
        os.environ.pop("REQUESTS_CA_BUNDLE")
        self.expected_verify = True
        self.rejected(1, "valid", "trust")

    def test_wrong_ip_initial(self):
        self.rejected(1, "wrong-ip", "mismatch")

    def test_untrusted_account_listing(self):
        self.rejected(2, "foreign", "trust")

    def test_untrusted_account_detail(self):
        self.rejected(3, "foreign", "trust")

    def test_untrusted_identity_recheck(self):
        self.rejected(4, "foreign", "trust")

    def test_untrusted_only_on_patch_no_http_body(self):
        self.rejected(5, "foreign", "trust")

    def test_wrong_ip_only_on_patch_no_http_body(self):
        self.rejected(5, "wrong-ip", "mismatch")

    def test_untrusted_fresh_login_no_replay(self):
        self.rejected(6, "foreign", "trust")

    def test_wrong_ip_fresh_login_no_replay(self):
        self.rejected(6, "wrong-ip", "mismatch")

    def test_redirect_does_not_forward_patch(self):
        self.srv.redirect = True
        self.assertEqual(self.post().get_json()["state"], "unverified")
        self.assertEqual(self.srv.received, expected[:5])
        self.assertEqual(self.srv.writes, 0)

    def test_sn_changed_before_write(self):
        self.srv.wrong_sn = 2
        self.assertEqual(self.post().get_json()["state"], "unverified")
        self.assertEqual(self.srv.received, expected[:4])

    def test_sn_changed_after_write(self):
        self.srv.wrong_sn = 3
        self.assertEqual(self.post().get_json()["state"], "unverified")
        self.assertEqual(self.srv.received, expected)
        self.assertEqual(self.srv.writes, 1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path, help="Public checkout root or original 1.0.0 image.tar")
    args = parser.parse_args()
    os.umask(0o077)
    with tempfile.TemporaryDirectory(dir=HERE) as workspace:
        root = Path(workspace)
        load_sources(args.source, root)
        ca, tls_contexts = contexts(root)
        config = root / "synthetic.json"
        config.write_text("{}")
        env = dict(HOME=workspace, IP_PREFIX="127.0.0.", IDRAC_USERNAME=USER,
                   IDRAC_OLD_PASSWORD=OLD, IDRAC_NEW_PASSWORD=NEW,
                   APP_AUTH_ENABLED="true", APP_USER=WEB_USER, APP_PASSWORD=WEB,
                   LOG_DIR=workspace, DATA_DIR=workspace, CONFIG_PATH=str(config),
                   FIRMWARE_ROOT=workspace, FIRMWARE_SERVER_LOCK_DIR=str(root / "locks"),
                   FIRMWARE_STAGING_LOCK_PATH=str(root / "stage.lock"),
                   MAX_UPDATE_WORKERS="1", MAX_TSR_WORKERS="1")
        with patch.dict(os.environ, env, clear=True):
            import firmware_core as core
            import web_app as web
            account = core.ACCOUNTS_URI + "/5"
            expected = [("GET", core.SYSTEM_URI), ("GET", core.ACCOUNTS_URI),
                        ("GET", account), ("GET", core.SYSTEM_URI), ("PATCH", account),
                        ("GET", core.SYSTEM_URI)]
            print("Pinned 1.0.0 | Requests", requests.__version__, "|", ssl.OPENSSL_VERSION)
            suite = unittest.defaultTestLoader.loadTestsFromTestCase(PasswordTLS)
            result = unittest.TextTestRunner(verbosity=2).run(suite)
            web.file_handler.close()
            sys.exit(0 if result.wasSuccessful() else 1)
