"""Offline acceptance of QNAP 8086 site selection; generated fixtures only.

Run python3 -B test_site.py /absolute/or/relative/path/to/verified/docker-compose
No Docker daemon, real application settings or application data are used.
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import render_compose as gen

COMPOSE = None  # Standalone entry point requires an explicitly selected binary.
ROOT = Path(__file__).resolve().parent
FILES = ROOT / "profiles" if (ROOT / "profiles").is_dir() else ROOT
CHECK = ROOT / "check-site.sh"
if not CHECK.is_file():
    CHECK = FILES / "check-site.sh"

EXPECTED = {
    "compose.yaml": (),
    "compose.tsr.yaml": ("TSR",),
    "compose.state.yaml": ("STATE",),
    "compose.split.yaml": ("TSR", "STATE"),
}


class SiteTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=ROOT, prefix="fixture-site-")
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.conf = self.base / "dummy.conf"
        self.env = {
            "HOME": str(self.base), "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
            "LC_ALL": "C", "TMPDIR": str(self.base),
            "DOCKER_CONFIG": str(self.base / "empty-cli"),
            "DOCKER_HOST": "unix://" + str(self.base / "no-daemon.sock"),
        }
        self.dirs = {k: self.base / k.lower() for k in
                     ("CONFIG", "FIRMWARE", "LOGS", "DATA", "TSR", "STATE")}
        for path in self.dirs.values():
            path.mkdir(mode=0o700)
        for child in ("tsr", "state"):
            (self.dirs["DATA"] / child).mkdir(mode=0o700)
        self.ca = self.base / "dummy-ca.pem"
        self.ca.write_text("-----BEGIN CERTIFICATE-----\nRklYVFVSRQ==\n-----END CERTIFICATE-----\n")
        (self.dirs["CONFIG"] / "paths.json").write_text('{"fixture":true}\n')
        (self.dirs["LOGS"] / "app.log").touch()
        for path in (self.dirs["STATE"], self.dirs["DATA"] / "state"):
            (path / "history.jsonl").write_text('{"fixture":true}\n')

    def values(self, split=()):
        fields = {key: str(val) for key, val in self.dirs.items()}
        for key in ("TSR", "STATE"):
            if key not in split:
                fields[key] = str(self.dirs["DATA"] / key.lower())
        fields.update(
            CA_FILE=str(self.ca), MAP_NAME="paths.json", LOG_NAME="app.log",
            HISTORY_NAME="history.jsonl", HISTORY_ENABLED="true",
            MANAGEMENT_NETWORK="isolated-fixture-net", BIND_IP="192.0.2.11",
            IP_PREFIX="192.0.2.", TSR_TARGET="/app/data/tsr", STATE_TARGET="/app/data/state",
        )
        fields.update({key: str(value) for key, value in gen.TUNING.items()})
        fields.update({key: "'SYNTHETIC-" + key + "-92!'" for key in gen.AUTH})
        fields["APP_PASSWORD"] = "'SYNTHETIC-x7$TEST # mixed!'"
        return fields

    def write(self, fields, extra="", mode=0o600):
        self.conf.write_text("".join(f"Q_{k}={v}\n" for k, v in fields.items()) + extra)
        self.conf.chmod(mode)

    def call(self, args):
        return subprocess.run([str(value) for value in args], cwd=self.base, env=self.env,
                              capture_output=True, text=True, timeout=20, check=False)

    def gate(self, path=None, expect=None, env=None):
        params = ["/bin/sh", CHECK, self.conf if path is None else path]
        old = self.env
        try:
            self.env = dict(old, **(env or {}))
            result = self.call(params)
        finally:
            self.env = old
        self.assertNotIn("SYNTHETIC-", result.stdout + result.stderr)
        if expect is None:
            self.assertNotEqual(result.returncode, 0, "unsafe site was accepted")
            self.assertEqual(result.stdout, "")
        else:
            self.assertEqual(result.returncode, 0, "valid synthetic site rejected")
            self.assertEqual(result.stdout, expect + "\n")

    def config(self, name):
        if COMPOSE is None:
            self.skipTest('Pass a verified Compose CLI to test_site.py')
        # Parse only the tested file. Never rely on project or .env discovery.
        return self.call([COMPOSE, "--project-directory", self.base, "--env-file", self.conf,
                          "-f", FILES / name, "config", "--format", "json"])

    def test_generated_files(self):
        self.assertEqual(gen.PROFILES, EXPECTED)
        self.assertEqual((FILES / "site.env.example").read_text(), gen.template())
        template_keys = {line.split("=", 1)[0] for line in gen.template().splitlines()
                         if line.startswith("Q_")}
        self.assertEqual(template_keys, {"Q_" + key for key in self.values()})
        for name, split in EXPECTED.items():
            content = (FILES / name).read_text()
            self.assertEqual(content, gen.render(split))
            self.assertEqual(content.count("create_host_path: false"), 5 + len(split))

    def test_all_site_profiles(self):
        for name, split in EXPECTED.items():
            with self.subTest(profile=name):
                self.write(self.values(split))
                self.gate(expect=name)

    def test_compose_json_all_profiles(self):
        for name, split in EXPECTED.items():
            with self.subTest(profile=name):
                values = self.values(split)
                self.write(values)
                result = self.config(name)
                self.assertEqual(result.returncode, 0, "compose config rejected synthetic site")
                config = json.loads(result.stdout)
                self.assertEqual(config["name"], gen.PROJECT)
                self.assertEqual(set(config["services"]), {gen.SERVICE})
                svc = config["services"][gen.SERVICE]
                for key, expected in dict(image=gen.IMAGE, container_name=gen.CONTAINER,
                                          platform="linux/amd64", restart="no",
                                          pull_policy="never").items():
                    self.assertEqual(svc[key], expected)
                # This CLI emits null when it keeps the image's launch contract.
                self.assertIsNone(svc.get("command"))
                self.assertIsNone(svc.get("entrypoint"))
                self.assertFalse({"build", "privileged",
                                  "network_mode", "env_file", "devices"}.intersection(svc))
                self.assertIn("no-new-privileges:true", svc["security_opt"])
                self.assertEqual(set(svc["networks"]), {"management"})
                self.assertEqual(set(config["networks"]), {"management"})
                net = config["networks"]["management"]
                self.assertTrue(net["external"])
                self.assertEqual(net["name"], values["MANAGEMENT_NETWORK"])
                port, = svc["ports"]
                self.assertEqual((port["host_ip"], str(port["published"]), port["target"],
                                  port["protocol"]), (values["BIND_IP"], "8086", 8086, "tcp"))
                expected_env = {
                    "APP_HOST": "0.0.0.0", "APP_PORT": "8086", "APP_AUTH_ENABLED": "true",
                    "IP_PREFIX": values["IP_PREFIX"], "REQUESTS_CA_BUNDLE": "/run/idrac-ca.pem",
                    "CONFIG_PATH": "/app/config/paths.json", "PATHS_JSON": "/app/config/paths.json",
                    "FIRMWARE_ROOT": "/app/firmware", "LOG_DIR": "/app/logs",
                    "DATA_DIR": "/app/data", "LOG_FILE": "/app/logs/app.log",
                    "TSR_LOCAL_ROOT": values["TSR_TARGET"],
                    "TASK_HISTORY_ENABLED": values["HISTORY_ENABLED"],
                    "TASK_HISTORY_FILE": values["STATE_TARGET"] + "/history.jsonl",
                }
                expected_env.update({key: values[key] for key in gen.TUNING})
                # Compose's rendered document escapes literal $ for reuse as a
                # Compose file. Assert the full value, including the variable-like
                # text, hash and spaces. No application process is started here.
                expected_env.update({key: values[key][1:-1].replace("$", "$$")
                                     for key in gen.AUTH})
                self.assertTrue(svc["environment"] == expected_env, "environment mismatch")
                expected_mounts = {
                    "/app/config": ("CONFIG", True), "/app/firmware": ("FIRMWARE", True),
                    "/run/idrac-ca.pem": ("CA_FILE", True), "/app/logs": ("LOGS", False),
                    "/app/data": ("DATA", False),
                }
                for key in split:
                    expected_mounts[values[key + "_TARGET"]] = (key, False)
                mounts = {m["target"]: m for m in svc["volumes"]}
                self.assertEqual(len(mounts), len(svc["volumes"]))
                self.assertEqual(set(mounts), set(expected_mounts))
                for dest, (key, ro) in expected_mounts.items():
                    mount = mounts[dest]
                    self.assertEqual(mount["type"], "bind")
                    self.assertEqual(mount["source"], values[key])
                    self.assertEqual(mount.get("read_only", False), ro)
                    self.assertFalse(mount.get("bind", {}).get("create_host_path", False))

    def test_required_variables_fail_closed_in_compose(self):
        for name, split in EXPECTED.items():
            with self.subTest(profile=name):
                values = self.values(split)
                del values[split[-1] if split else "APP_PASSWORD"]
                self.write(values)
                self.assertNotEqual(self.config(name).returncode, 0)

    def test_incomplete_invalid_or_unsafe_settings(self):
        invalid = {
            "CONFIG": ["relative/config", str(self.base / "missing"), str(self.dirs["DATA"])],
            "FIRMWARE": [str(self.dirs["CONFIG"])],
            "LOGS": [str(self.dirs["DATA"])],
            "TSR": [str(self.dirs["DATA"] / "state"), str(self.dirs["FIRMWARE"])],
            "STATE": [str(self.dirs["DATA"])],
            "TSR_TARGET": ["/app/config", "/app/data/state", "/outside"],
            "STATE_TARGET": ["/app/data/../state", "/app/data"],
            "CA_FILE": [str(self.base / "absent.pem"), str(self.conf)],
            "MAP_NAME": ["missing.json", "../paths.json"],
            "LOG_NAME": ["../app.log", ".write-test"],
            "HISTORY_NAME": ["/app/history.jsonl"],
            "HISTORY_ENABLED": ["0", "YES"],
            "MANAGEMENT_NETWORK": ["host", "bridge", "none", "idrac-list", "archive-worker"],
            "BIND_IP": ["0.0.0.0", "192.0.2.256", "192.0.02.7", "192.0.2."],
            "IP_PREFIX": ["192.0.2", "999.0.2.", ""],
            "APP_PASSWORD": ["''", "' '", "unquoted", "'bad'quote'", "'bad\\slash'"],
            "MAX_WORKERS": ["0", "-1", "1.5"],
            "MAX_FIRMWARE_STAGING": ["2"],
            "MAX_PER_SERVER_TASK": ["2"],
        }
        for key, options in invalid.items():
            for i, val in enumerate(options):
                with self.subTest(setting=key, case=i):
                    self.write(dict(self.values(), **{key: val}))
                    self.gate()
        values = self.values()
        del values["APP_USER"]
        self.write(values)
        self.gate()
        for extra in ("Q_TSR=/bogus\n", "Q_UNKNOWN=1\n", "COMPOSE_FILE=other.yaml\n"):
            self.write(self.values(), extra=extra)
            self.gate()

    def test_no_ambient_overrides_or_commands(self):
        self.write(self.values())
        self.gate(env={"Q_BIND_IP": "0.0.0.0"})
        self.gate(env={"COMPOSE_PROJECT_NAME": "other-project"})
        self.write(dict(self.values(), APP_PASSWORD="'SYNTHETIC-$(touch not-allowed)'"))
        self.gate(expect="compose.yaml")
        self.assertFalse((self.base / "not-allowed").exists())

    def test_private_site_outside_mounts(self):
        self.write(self.values(), mode=0o644)
        self.gate()
        self.write(self.values())
        self.gate(path=self.conf.name)
        link = self.base / "site-link"
        link.symlink_to(self.conf)
        self.gate(path=link)
        nested = self.dirs["CONFIG"] / "inside.conf"
        nested.write_bytes(self.conf.read_bytes())
        nested.chmod(0o600)
        self.gate(path=nested)

    def test_missing_and_symlinked_nested_mount_points(self):
        self.write(self.values(("TSR", "STATE")))
        mount = self.dirs["DATA"] / "tsr"
        mount.rename(mount.with_name("other"))
        self.gate()
        self.assertFalse(mount.exists())
        mount.symlink_to(self.dirs["TSR"], target_is_directory=True)
        self.gate()

    def test_reject_symlinks_and_existing_probes(self):
        self.write(self.values())
        for path in (self.ca, self.dirs["CONFIG"] / "paths.json",
                     self.dirs["LOGS"] / "app.log", self.dirs["DATA"] / "state/history.jsonl"):
            with self.subTest(file=path.name):
                target = path.with_suffix(".fixture")
                path.rename(target)
                path.symlink_to(target)
                self.gate()
                path.unlink()
                target.rename(path)
        for directory in (self.dirs["LOGS"], self.dirs["DATA"] / "tsr"):
            probe = directory / ".write-test"
            probe.write_text("preserve")
            self.gate()
            self.assertEqual(probe.read_text(), "preserve")
            probe.unlink()


if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: python3 -B test_site.py path/to/verified/docker-compose")
    COMPOSE = Path(sys.argv.pop()).resolve(strict=True)
    if not COMPOSE.is_file() or not os.access(COMPOSE, os.X_OK):
        raise SystemExit("An executable Docker Compose CLI is required")
    unittest.main(verbosity=2)
