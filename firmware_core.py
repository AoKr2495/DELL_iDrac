#!/usr/bin/env python3
# -*- coding: utf-8 -*-

"""
Dell iDRAC Firmware Update Tool

Current firmware logic:
    1. User loads servers by last IP octet(s), e.g. 8,9 or 8-12.
    2. Load uses configured credentials. Only the explicit row action may change them.
    3. Tool displays only IP and SN in the UI row.
    4. Tool uses cached Model/SN/login_status from Load Servers for firmware update.
    5. Tool matches the server model with paths.json.
    6. Non-iDRAC firmware is uploaded and scheduled with InstallUpon=NextReboot.
    7. iDRAC firmware is always uploaded last and scheduled with InstallUpon=NowAndReboot.
    8. No manual reboot is sent when iDRAC NowAndReboot job is created.
    9. If iDRAC firmware is missing/skipped/not applicable, the tool sends ForceRestart as fallback
       to trigger the previously-created NextReboot jobs.
    10. Firmware staging is globally serialized: one IP uploads all applicable firmware and
        creates all update jobs before the next IP may begin uploading.
    11. After staging is released, reboot waiting and task/version monitoring may continue
        concurrently for different servers.
    12. HTTP 503, Retry-After, SUP0108, HTTP 412/428, and transient network failures are
        retried while uploading firmware and creating update jobs.
    13. After reboot, task status is checked every 5 minutes. HTTP 500/503/404 and connection
        timeouts are treated as temporary iDRAC-unavailable states and retried until timeout.

TSR logic:
    - The Get TSR Report button starts DellLCService.SupportAssistCollection.
    - The request uses ShareType=Local, so no CIFS/NFS share is required.
    - The application polls the Dell job until iDRAC returns a ZIP download URI.
    - It downloads one ZIP over HTTPS, includes HWData and TTYLogs (storage logs),
      and moves the single archive to
      <TSR_LOCAL_ROOT>/<SN>/TSR_<SN>.zip.
"""

import json
import os
import re
import threading
import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from urllib.parse import unquote, urlparse

import requests
import urllib3

try:
    import fcntl
except ImportError:  # Windows fallback; Docker/Linux uses fcntl.
    fcntl = None

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)


# ============================================================
# Fixed settings
# ============================================================

FIRMWARE_CORE_BUILD = "2026-06-23-final-serial-v3"

IP_PREFIX = os.getenv("IP_PREFIX", "192.0.2.")

USERNAME = os.getenv("IDRAC_USERNAME", "")
OLD_PASSWORD = os.getenv("IDRAC_OLD_PASSWORD", "")
NEW_PASSWORD = os.getenv("IDRAC_NEW_PASSWORD", "")

VERIFY_SSL = False

INSTALL_OPTION_NEXT_REBOOT = "NextReboot"
INSTALL_OPTION_IDRAC_REBOOT = "NowAndReboot"

PATHS_JSON = Path(__file__).resolve().parent / "paths.json"

MAX_WORKERS = 10

# 5-minute polling after reboot / during iDRAC unavailable periods
POLL_INTERVAL = 300
MAX_WAIT_AFTER_REBOOT = 10800  # 3 hours
TASK_CHECK_MAX_ATTEMPTS = 24  # maximum polling cycles per component
TASK_CONNECTION_FAILURE_MAX = 6  # stop after 6 consecutive unreachable cycles

# Wait for iDRAC to disappear/reappear after reboot trigger
IDRAC_REBOOT_WAIT = 1800       # 30 minutes
IDRAC_REBOOT_POLL_INTERVAL = 60
IDRAC_REBOOT_GRACE_PERIOD = 500

# Retry settings while staging update jobs
UPLOAD_MAX_RETRY = 30
UPLOAD_RETRY_INTERVAL = 120
JOB_MAX_RETRY = 30
JOB_RETRY_INTERVAL = 60
WAIT_BETWEEN_FIRMWARE_SECONDS = 45

# Cross-thread and cross-process firmware staging lock. The lock covers all
# firmware uploads and all Install job creations for one server. It is released
# before the long reboot wait and task/version monitoring phase.
STAGING_LOCK_PATH = Path(
    os.environ.get("FIRMWARE_STAGING_LOCK_PATH", "/tmp/dell_firmware_staging.lock")
)

# Prevent the same IP from running two complete workflows at the same time.
SERVER_LOCK_DIR = Path(
    os.environ.get("FIRMWARE_SERVER_LOCK_DIR", "/tmp/dell_firmware_server_locks")
)

# Transient HTTP statuses that are safe to retry while staging.
TRANSIENT_HTTP_STATUSES = {429, 500, 502, 503, 504}
DEFAULT_TRANSIENT_RETRY_SECONDS = 30
MAX_RETRY_AFTER_SECONDS = 300

# Redfish URIs
SYSTEM_URI = "/redfish/v1/Systems/System.Embedded.1"
ACCOUNTS_URI = "/redfish/v1/Managers/iDRAC.Embedded.1/Accounts"
FIRMWARE_INVENTORY_URI = "/redfish/v1/UpdateService/FirmwareInventory"
INSTALL_ACTION_URI = "/redfish/v1/UpdateService/Actions/Oem/DellUpdateService.Install"
RESET_URI = "/redfish/v1/Systems/System.Embedded.1/Actions/ComputerSystem.Reset"

# SupportAssist Collection settings.
# Dell's current Redfish example uses ShareType=Local and downloads the
# generated sacollect.zip from the URI returned in the job response header.
TSR_SERVICE_URI = (
    "/redfish/v1/Managers/iDRAC.Embedded.1/Oem/Dell/DellLCService"
)
TSR_ACTION_URI = (
    TSR_SERVICE_URI
    + "/Actions/DellLCService.SupportAssistCollection"
)
TSR_JOB_POLL_INTERVAL = 5
TSR_JOB_TIMEOUT = 1800  # Dell reference script uses a 30-minute timeout.
TSR_DOWNLOAD_TIMEOUT = 900

# Supported by Dell's current SupportAssistCollection example.
TSR_SELECTOR_VALUES = (
    "DebugLogs",
    "HWData",
    "OSAppData",
    "TTYLogs",
    "TelemetryReports",
    "GPULogs",
)

# Collect hardware data and storage logs in one SupportAssist archive.
# Dell's official script identifies TTYLogs as storage logs.
TSR_LOCAL_SELECTORS = (
    "HWData",
    "TTYLogs",
)

# Final local TSR location. Each server gets its own folder named by SN:
# <TSR_LOCAL_ROOT>/<SN>/TSR_<SN>.zip
TSR_LOCAL_ROOT = Path(os.getenv("TSR_LOCAL_ROOT", "/app/data/tsr"))


# ============================================================
# Custom exceptions
# ============================================================

class FirmwareNotApplicableError(Exception):
    """Firmware image does not match this server's hardware inventory."""


class FirmwareUpdateError(Exception):
    """General firmware update error."""


class _CrossProcessLock:
    """A small context manager combining a process-local lock and flock."""

    def __init__(self, lock_path):
        self.lock_path = Path(lock_path)
        self._thread_lock = threading.Lock()

    @contextmanager
    def acquire(self):
        self.lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_handle = None

        with self._thread_lock:
            try:
                lock_handle = open(self.lock_path, "a+", encoding="utf-8")
                if fcntl is not None:
                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX)
                yield
            finally:
                if lock_handle is not None:
                    try:
                        if fcntl is not None:
                            fcntl.flock(lock_handle.fileno(), fcntl.LOCK_UN)
                    finally:
                        lock_handle.close()


class FirmwareStagingCoordinator:
    """Serialize firmware upload + job creation across all server IPs."""

    def __init__(self, lock_path):
        self._lock = _CrossProcessLock(lock_path)
        self._state_lock = threading.Lock()
        self.active_ip = None

    @contextmanager
    def slot(self, ip, log_func):
        with self._state_lock:
            active_ip = self.active_ip

        log_func(f"[{ip}] Waiting for exclusive firmware staging slot...")
        if active_ip and active_ip != ip:
            log_func(f"[{ip}] Firmware staging queued. Active IP={active_ip}")

        with self._lock.acquire():
            with self._state_lock:
                self.active_ip = ip

            log_func(f"[{ip}] Exclusive firmware staging slot acquired.")
            try:
                yield
            finally:
                with self._state_lock:
                    if self.active_ip == ip:
                        self.active_ip = None
                log_func(f"[{ip}] Exclusive firmware staging slot released.")


class ServerWorkflowCoordinator:
    """Prevent duplicate complete workflows for the same IP."""

    def __init__(self, lock_dir):
        self.lock_dir = Path(lock_dir)
        self._guard = threading.Lock()
        self._locks = {}

    def _thread_lock_for(self, ip):
        with self._guard:
            return self._locks.setdefault(ip, threading.Lock())

    @contextmanager
    def slot(self, ip, log_func):
        safe_ip = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(ip))
        file_lock = _CrossProcessLock(self.lock_dir / f"{safe_ip}.lock")
        thread_lock = self._thread_lock_for(ip)

        log_func(f"[{ip}] Waiting for exclusive server workflow slot...")
        with thread_lock:
            with file_lock.acquire():
                log_func(f"[{ip}] Exclusive server workflow slot acquired.")
                try:
                    yield
                finally:
                    log_func(f"[{ip}] Exclusive server workflow slot released.")


FIRMWARE_STAGING_COORDINATOR = FirmwareStagingCoordinator(STAGING_LOCK_PATH)
SERVER_WORKFLOW_COORDINATOR = ServerWorkflowCoordinator(SERVER_LOCK_DIR)


# ============================================================
# Redfish updater
# ============================================================

class RedfishFirmwareUpdater:
    def __init__(self, ip, log_func):
        self.ip = ip
        self.username = USERNAME
        self.password = OLD_PASSWORD
        self.base_url = f"https://{ip}"
        self.log = log_func
        self.session = requests.Session()

    @property
    def auth(self):
        return self.username, self.password

    def url(self, uri):
        if uri.startswith("http"):
            return uri
        return f"{self.base_url}{uri}"

    def request(self, method, uri, **kwargs):
        return self.session.request(
            method=method,
            url=self.url(uri),
            auth=self.auth,
            verify=kwargs.pop("verify", VERIFY_SSL),
            timeout=kwargs.pop("timeout", 60),
            **kwargs,
        )

    def response_error_text(self, response):
        return f"Redfish HTTP {response.status_code}. Response body omitted."

    def _extended_messages(self, response):
        try:
            data = response.json()
        except Exception:
            return []
        error = data.get("error", {})
        return error.get("@Message.ExtendedInfo", []) or []

    def is_firmware_not_applicable_error(self, response):
        for msg in self._extended_messages(response):
            message_id = str(msg.get("MessageId", ""))
            message = str(msg.get("Message", ""))
            if "RED097" in message_id:
                return True
            if "not in the target system inventory" in message:
                return True
            if "component is disabled" in message:
                return True
            if "specified firmware image is for a component" in message:
                return True
        return False

    def is_idrac_update_busy_error(self, response):
        for msg in self._extended_messages(response):
            message_id = str(msg.get("MessageId", ""))
            message = str(msg.get("Message", ""))
            if "SUP0108" in message_id:
                return True
            if "deployment or update operation is already in progress" in message:
                return True
            if "Wait for the operation to conclude" in message:
                return True
        return False

    def is_precondition_failed_error(self, response):
        """
        Detect HTTP 412 / SYS400 caused by If-Match / ETag precondition failure.
        iDRAC may change FirmwareInventory ETag while staging a previous update.
        """
        if response.status_code in (412, 428):
            return True

        for msg in self._extended_messages(response):
            message_id = str(msg.get("MessageId", ""))
            message = str(msg.get("Message", ""))
            if "SYS400" in message_id:
                return True
            if "precondition check" in message:
                return True
            if "If-Match" in message:
                return True
            if "If-Not-Modified" in message:
                return True
        return False

    def is_service_temporarily_unavailable(self, response):
        """Detect temporary service overload/unavailability during staging."""
        if response.status_code in TRANSIENT_HTTP_STATUSES:
            return True

        for msg in self._extended_messages(response):
            message_id = str(msg.get("MessageId", ""))
            message = str(msg.get("Message", ""))
            combined = f"{message_id} {message}".lower()
            if "servicetemporarilyunavailable" in combined:
                return True
            if "temporarily unavailable" in combined:
                return True
            if "retry" in combined and "second" in combined:
                return True
        return False

    def get_retry_after_seconds(self, response, default_seconds):
        """Read Retry-After header or Dell extended message, with safe bounds."""
        candidates = []

        retry_after = response.headers.get("Retry-After")
        if retry_after:
            try:
                candidates.append(int(float(str(retry_after).strip())))
            except (TypeError, ValueError):
                pass

        for msg in self._extended_messages(response):
            for value in msg.get("MessageArgs", []) or []:
                try:
                    candidates.append(int(float(str(value).strip())))
                except (TypeError, ValueError):
                    pass

            message = str(msg.get("Message", ""))
            match = re.search(r"retry\s+(?:the request\s+)?in\s+(\d+)\s*seconds?", message, re.I)
            if match:
                candidates.append(int(match.group(1)))

        seconds = candidates[0] if candidates else int(default_seconds)
        return max(1, min(seconds, MAX_RETRY_AFTER_SECONDS))

    def verify_current_password(self):
        """Validate credentials against a protected Redfish endpoint."""
        response = self.request("GET", SYSTEM_URI, timeout=60)
        return response.status_code == 200

    def auto_login(self):
        # Preserve the existing Load/TSR login order. No writes or credential labels.
        if not self.username or not OLD_PASSWORD or not NEW_PASSWORD:
            raise FirmwareUpdateError("Missing configured iDRAC credentials.")
        for attempt in range(3):
            for password, status in ((OLD_PASSWORD, "old"), (NEW_PASSWORD, "new")):
                self.password = password
                try:
                    response = self.request("GET", SYSTEM_URI, timeout=60)
                    if response.status_code == 200:
                        self.log(f"[{self.ip}] Protected login verified.")
                        return "new" if OLD_PASSWORD == NEW_PASSWORD else status
                except requests.RequestException:
                    self.log(f"[{self.ip}] Login request temporarily unavailable.")
            if attempt < 2:
                time.sleep(20)
        raise FirmwareUpdateError("Protected login failed. Check device and configuration.")

    def get_server_info(self):
        response = self.request("GET", SYSTEM_URI)
        if response.status_code != 200:
            raise FirmwareUpdateError(
                f"Failed to read server info. HTTP {response.status_code}"
            )

        data = response.json()
        model = data.get("Model", "Unknown")
        service_tag = data.get("SKU", "Unknown")
        serial_number = data.get("SerialNumber", service_tag)
        hostname = data.get("HostName", "")
        power_state = data.get("PowerState", "Unknown")

        # Keep detailed info in log, but UI row only displays IP + SN.
        self.log(f"[{self.ip}] Model        : {model}")
        self.log(f"[{self.ip}] Service Tag  : {service_tag}")
        self.log(f"[{self.ip}] SerialNumber : {serial_number}")
        self.log(f"[{self.ip}] HostName     : {hostname}")
        self.log(f"[{self.ip}] PowerState   : {power_state}")

        return {
            "model": model,
            "service_tag": service_tag,
            "serial_number": serial_number,
            "hostname": hostname,
            "power_state": power_state,
        }

    def _identity(self, expected_sn):
        # A fresh protected GET using only the credential selected by Load.
        response = self._account_request("GET", SYSTEM_URI)
        if response.status_code != 200:
            return False
        data = response.json()
        tag = data.get("SKU") or data.get("SerialNumber")
        return tag == expected_sn and not data.get("error")

    def _account_request(self, method, uri, **kwargs):
        # No automatic redirects, environment proxies, .netrc or retry adapter.
        # The password action requires a trusted TLS chain for the exact loaded IP.
        self.session.trust_env = False
        return self.request(method, uri, allow_redirects=False, timeout=(4, 10),
                            verify=os.environ.get("REQUESTS_CA_BUNDLE") or True, **kwargs)

    def _own_account(self):
        listing = self._account_request("GET", ACCOUNTS_URI)
        if listing.status_code != 200:
            return None
        data = listing.json()
        members = data.get("Members", [])
        if (not isinstance(members, list) or not 0 < len(members) <= 64
                or data.get("Members@odata.nextLink") or data.get("@odata.nextLink")
                or data.get("Members@odata.count", len(members)) != len(members)):
            return None
        matches = []
        for member in members:
            uri = member.get("@odata.id", "")
            if not re.fullmatch(re.escape(ACCOUNTS_URI) + r"/[0-9]+", uri):
                return None
            record = self._account_request("GET", uri)
            if record.status_code != 200:
                return None
            body = record.json()
            if body.get("error") or body.get("@odata.id", uri) != uri:
                return None
            if body.get("UserName") == self.username:
                matches.append((uri, record.headers.get("ETag")))
        return matches[0] if len(matches) == 1 else None

    def change_loaded_account_once(self, expected_sn, login_status):
        """Explicit single-device action. A network failure never triggers a replay."""
        if (login_status not in ("old", "new") or not OLD_PASSWORD or not NEW_PASSWORD
                or not self.username or not expected_sn):
            return "blocked"
        self.password = NEW_PASSWORD if login_status == "new" else OLD_PASSWORD
        try:
            if not self._identity(expected_sn):
                return "unverified"
            if login_status == "new" or OLD_PASSWORD == NEW_PASSWORD:
                return "verified"
            match = self._own_account()
            if not match:
                return "blocked"
            account, etag = match
            # Recheck immediately before the sole write after reading the account list.
            if not self._identity(expected_sn):
                return "unverified"
            headers = {"If-Match": etag} if etag else {}
            response = self._account_request(
                "PATCH", account, json={"Password": NEW_PASSWORD}, headers=headers)
            if response.status_code in (400, 401, 403, 404, 405, 412, 428):
                return "failed"
            if response.status_code not in (200, 204):
                return "unverified"
            if response.status_code == 200 and response.content:
                body = response.json()
                if not isinstance(body, dict) or body.get("error"):
                    return "unverified"
            # A new session is essential. A previous login cookie proves nothing.
            verifier = RedfishFirmwareUpdater(self.ip, lambda _line: None)
            try:
                verifier.password = NEW_PASSWORD
                return "verified" if verifier._identity(expected_sn) else "unverified"
            finally:
                verifier.session.close()
        except Exception:
            # Device responses and transport exception strings may contain secrets.
            return "unverified"
        finally:
            self.session.close()

    def get_firmware_inventory_etag(self):
        response = self.request("GET", FIRMWARE_INVENTORY_URI, timeout=60)
        if response.status_code != 200:
            raise FirmwareUpdateError(
                f"Failed to get FirmwareInventory. HTTP {response.status_code}\n"
                f"{self.response_error_text(response)}"
            )

        etag = response.headers.get("ETag")
        if not etag:
            raise FirmwareUpdateError("ETag not found in FirmwareInventory response.")
        return etag

    def upload_firmware(self, component_name, firmware_path):
        firmware_path = Path(firmware_path)
        if not firmware_path.exists():
            raise FileNotFoundError(firmware_path)

        last_error = None

        for attempt in range(1, UPLOAD_MAX_RETRY + 1):
            # Every attempt obtains a fresh ETag and always sends If-Match.
            try:
                etag = self.get_firmware_inventory_etag()
            except (requests.RequestException, FirmwareUpdateError) as exc:
                last_error = exc
                if attempt >= UPLOAD_MAX_RETRY:
                    break
                self.log(
                    f"[{self.ip}] Failed to get fresh ETag for {component_name}: {exc}. "
                    f"Wait {DEFAULT_TRANSIENT_RETRY_SECONDS}s and retry..."
                )
                time.sleep(DEFAULT_TRANSIENT_RETRY_SECONDS)
                continue

            headers = {"If-Match": etag}
            self.log(f"[{self.ip}] Using fresh If-Match ETag for {component_name}: {etag}")
            self.log(
                f"[{self.ip}] Uploading {component_name}: {firmware_path.name} "
                f"(attempt {attempt}/{UPLOAD_MAX_RETRY})"
            )

            try:
                with open(firmware_path, "rb") as firmware_file:
                    files = {
                        "file": (
                            firmware_path.name,
                            firmware_file,
                            "application/octet-stream",
                        )
                    }
                    response = self.request(
                        "POST",
                        FIRMWARE_INVENTORY_URI,
                        files=files,
                        headers=headers,
                        timeout=900,
                    )
            except requests.RequestException as exc:
                last_error = exc
                if attempt >= UPLOAD_MAX_RETRY:
                    break
                self.log(
                    f"[{self.ip}] Network error while uploading {component_name}: {exc}. "
                    f"Wait {DEFAULT_TRANSIENT_RETRY_SECONDS}s and retry with a fresh ETag..."
                )
                time.sleep(DEFAULT_TRANSIENT_RETRY_SECONDS)
                continue

            if response.status_code == 201:
                location = response.headers.get("Location")
                if not location:
                    raise FirmwareUpdateError(
                        f"{component_name} uploaded, but Location header was not returned."
                    )

                expected_info = self.parse_expected_firmware_info(location)
                self.log(f"[{self.ip}] {component_name} uploaded. Software URI: {location}")
                if expected_info["expected_version"]:
                    self.log(
                        f"[{self.ip}] {component_name} expected firmware version: "
                        f"{expected_info['expected_version']}"
                    )
                return expected_info

            if self.is_firmware_not_applicable_error(response):
                raise FirmwareNotApplicableError(
                    f"{component_name} is not applicable during upload."
                )

            if self.is_precondition_failed_error(response):
                wait_seconds = self.get_retry_after_seconds(
                    response, DEFAULT_TRANSIENT_RETRY_SECONDS
                )
                last_error = FirmwareUpdateError(
                    f"HTTP {response.status_code} precondition failure"
                )
                self.log(
                    f"[{self.ip}] Precondition failed for {component_name} "
                    f"(HTTP {response.status_code}). Wait {wait_seconds}s, "
                    f"refresh ETag, and retry..."
                )
                self.log(self.response_error_text(response))
                time.sleep(wait_seconds)
                continue

            if self.is_idrac_update_busy_error(response):
                wait_seconds = self.get_retry_after_seconds(
                    response, UPLOAD_RETRY_INTERVAL
                )
                last_error = FirmwareUpdateError("iDRAC update service is busy")
                self.log(
                    f"[{self.ip}] iDRAC is busy with another update operation. "
                    f"Wait {wait_seconds}s and retry {component_name} upload..."
                )
                time.sleep(wait_seconds)
                continue

            if self.is_service_temporarily_unavailable(response):
                wait_seconds = self.get_retry_after_seconds(
                    response, DEFAULT_TRANSIENT_RETRY_SECONDS
                )
                last_error = FirmwareUpdateError(
                    f"Temporary HTTP {response.status_code}"
                )
                self.log(
                    f"[{self.ip}] Temporary upload service error for {component_name}: "
                    f"HTTP {response.status_code}. Wait {wait_seconds}s and retry..."
                )
                self.log(self.response_error_text(response))
                time.sleep(wait_seconds)
                continue

            raise FirmwareUpdateError(
                f"Upload failed for {component_name}. HTTP {response.status_code}\n"
                f"{self.response_error_text(response)}"
            )

        raise FirmwareUpdateError(
            f"Upload failed for {component_name}: exceeded {UPLOAD_MAX_RETRY} attempts. "
            f"Last error: {last_error}"
        )

    def create_update_job(self, component_name, software_identity_uri, install_option):
        payload = {
            "SoftwareIdentityURIs": [software_identity_uri],
            "InstallUpon": install_option,
        }
        headers = {"Content-Type": "application/json"}
        last_error = None

        for attempt in range(1, JOB_MAX_RETRY + 1):
            self.log(
                f"[{self.ip}] Creating {install_option} job for {component_name} "
                f"(attempt {attempt}/{JOB_MAX_RETRY})..."
            )

            try:
                response = self.request(
                    "POST",
                    INSTALL_ACTION_URI,
                    json=payload,
                    headers=headers,
                    timeout=120,
                )
            except requests.RequestException as exc:
                last_error = exc
                if attempt >= JOB_MAX_RETRY:
                    break
                self.log(
                    f"[{self.ip}] Network error while creating job for {component_name}: {exc}. "
                    f"Wait {DEFAULT_TRANSIENT_RETRY_SECONDS}s and retry..."
                )
                time.sleep(DEFAULT_TRANSIENT_RETRY_SECONDS)
                continue

            if response.status_code in (200, 202):
                task_location = response.headers.get("Location")
                if not task_location:
                    raise FirmwareUpdateError(
                        f"{component_name} job created, but task Location was not returned."
                    )
                self.log(
                    f"[{self.ip}] {component_name} job created. "
                    f"InstallUpon={install_option}, Task={task_location}"
                )
                return task_location

            if self.is_firmware_not_applicable_error(response):
                raise FirmwareNotApplicableError(
                    f"{component_name} is not applicable to this server."
                )

            if self.is_idrac_update_busy_error(response):
                wait_seconds = self.get_retry_after_seconds(
                    response, JOB_RETRY_INTERVAL
                )
                last_error = FirmwareUpdateError("iDRAC is busy")
                self.log(
                    f"[{self.ip}] iDRAC is busy. Wait {wait_seconds}s and "
                    f"retry job creation for {component_name}..."
                )
                time.sleep(wait_seconds)
                continue

            if self.is_service_temporarily_unavailable(response):
                wait_seconds = self.get_retry_after_seconds(
                    response, DEFAULT_TRANSIENT_RETRY_SECONDS
                )
                last_error = FirmwareUpdateError(
                    f"Temporary HTTP {response.status_code}"
                )
                self.log(
                    f"[{self.ip}] Temporary service error while creating job for "
                    f"{component_name}: HTTP {response.status_code}. "
                    f"Wait {wait_seconds}s and retry..."
                )
                self.log(self.response_error_text(response))
                time.sleep(wait_seconds)
                continue

            raise FirmwareUpdateError(
                f"Failed to create update job for {component_name}. "
                f"HTTP {response.status_code}\n{self.response_error_text(response)}"
            )

        raise FirmwareUpdateError(
            f"Failed to create update job for {component_name}: exceeded "
            f"{JOB_MAX_RETRY} attempts. Last error: {last_error}"
        )

    def force_restart_server(self):
        payload = {"ResetType": "ForceRestart"}
        headers = {"Content-Type": "application/json"}

        self.log(f"[{self.ip}] Sending ForceRestart command to trigger NextReboot jobs...")

        response = self.request(
            "POST",
            RESET_URI,
            data=json.dumps(payload),
            headers=headers,
            timeout=60,
        )
        if response.status_code not in (200, 202, 204):
            raise FirmwareUpdateError(
                f"Failed to ForceRestart server. HTTP {response.status_code}\n"
                f"{self.response_error_text(response)}"
            )
        self.log(f"[{self.ip}] ForceRestart command sent.")

    def wait_for_idrac_after_reboot_trigger(self):
        """
        After iDRAC NowAndReboot or fallback ForceRestart, Redfish may still be available briefly.
        Sleep first, then poll every minute until /redfish/v1/ returns 200.
        """
        self.log(
            f"[{self.ip}] Reboot/update trigger submitted. Wait {IDRAC_REBOOT_GRACE_PERIOD}s "
            f"before polling iDRAC availability..."
        )
        time.sleep(IDRAC_REBOOT_GRACE_PERIOD)

        self.log(f"[{self.ip}] Waiting for iDRAC to become reachable again...")
        start_time = time.time()
        while True:
            try:
                response = self.request("GET", "/redfish/v1/", timeout=30)
                if response.status_code == 200:
                    self.log(f"[{self.ip}] iDRAC is reachable again.")
                    return
                self.log(f"[{self.ip}] iDRAC returned HTTP {response.status_code}; keep waiting...")
            except requests.RequestException as e:
                self.log(f"[{self.ip}] iDRAC not reachable yet: {e}")

            if time.time() - start_time > IDRAC_REBOOT_WAIT:
                raise TimeoutError("iDRAC did not become reachable after reboot/update trigger.")
            time.sleep(IDRAC_REBOOT_POLL_INTERVAL)

    def monitor_task_after_reboot(self, component_name, task_location):
        """
        Query firmware update progress after reboot.
        iDRAC may be temporarily unavailable, especially during iDRAC firmware update.
        HTTP 500 / 503 / 404 and connection errors are treated as temporary states.
        """
        self.log(f"[{self.ip}] Checking update progress: {component_name}")
        self.log(f"[{self.ip}] Task URI: {task_location}")
        self.log(f"[{self.ip}] Query interval: {POLL_INTERVAL} seconds")

        start_time = time.time()
        last_state = None
        last_status = None
        last_percent = None

        while True:
            elapsed = int(time.time() - start_time)
            if elapsed > MAX_WAIT_AFTER_REBOOT:
                raise TimeoutError(
                    f"{component_name} task check timeout after {MAX_WAIT_AFTER_REBOOT} seconds. "
                    f"Last known state={last_state}, status={last_status}, percent={last_percent}"
                )

            try:
                response = self.request("GET", task_location, timeout=60)
            except requests.RequestException as e:
                self.log(
                    f"[{self.ip}] {component_name}: iDRAC not ready or connection failed. "
                    f"Elapsed={elapsed}s. Wait {POLL_INTERVAL}s and retry. Detail: {e}"
                )
                time.sleep(POLL_INTERVAL)
                continue

            if response.status_code in (500, 503, 404):
                self.log(
                    f"[{self.ip}] {component_name}: Task query returned HTTP {response.status_code}. "
                    f"iDRAC may still be updating/rebooting. Elapsed={elapsed}s. "
                    f"Wait {POLL_INTERVAL}s and retry."
                )
                time.sleep(POLL_INTERVAL)
                continue

            if response.status_code not in (200, 202):
                self.log(
                    f"[{self.ip}] {component_name}: unexpected HTTP {response.status_code}. "
                    f"Wait {POLL_INTERVAL}s and retry."
                )
                self.log(self.response_error_text(response))
                time.sleep(POLL_INTERVAL)
                continue

            try:
                data = response.json()
            except Exception:
                self.log(
                    f"[{self.ip}] {component_name}: response is not valid JSON. "
                    f"Wait {POLL_INTERVAL}s and retry."
                )
                time.sleep(POLL_INTERVAL)
                continue

            task_state = data.get("TaskState")
            task_status = data.get("TaskStatus")
            percent = data.get("PercentComplete")
            last_state = task_state
            last_status = task_status
            last_percent = percent

            self.log(
                f"[{self.ip}] {component_name}: TaskState={task_state}, "
                f"TaskStatus={task_status}, Percent={percent}, Elapsed={elapsed}s"
            )

            for msg in data.get("Messages", []):
                message = msg.get("Message")
                if message:
                    self.log(f"[{self.ip}] {component_name}: {message}")

            if task_state == "Completed":
                if task_status in ("OK", "Warning", None):
                    self.log(f"[{self.ip}] {component_name} update completed.")
                    return True
                raise FirmwareUpdateError(
                    f"{component_name} completed but status is abnormal: TaskStatus={task_status}"
                )

            if task_state in ("Killed", "Exception", "Cancelled"):
                raise FirmwareUpdateError(
                    f"{component_name} failed after reboot: TaskState={task_state}, TaskStatus={task_status}"
                )

            time.sleep(POLL_INTERVAL)
    def query_task_once(self, component_name, task_location):
        """
        Query one task once.
        Return task JSON if query succeeds.
        Return None if iDRAC is temporarily unavailable.
        """

        try:
            response = self.request("GET", task_location, timeout=60)

        except requests.RequestException as e:
            self.log(
                f"[{self.ip}] {component_name}: task query failed temporarily: {e}"
            )
            return None

        if response.status_code in (500, 503, 404):
            self.log(
                f"[{self.ip}] {component_name}: task query returned HTTP "
                f"{response.status_code}. iDRAC may still be busy."
            )
            return None

        if response.status_code not in (200, 202):
            self.log(
                f"[{self.ip}] {component_name}: unexpected task query HTTP "
                f"{response.status_code}."
            )
            self.log(self.response_error_text(response))
            return None

        try:
            data = response.json()
        except Exception:
            self.log(f"[{self.ip}] {component_name}: task response is not valid JSON.")
            return None

        task_state = data.get("TaskState")
        task_status = data.get("TaskStatus")
        percent = data.get("PercentComplete")

        self.log(
            f"[{self.ip}] {component_name}: "
            f"TaskState={task_state}, "
            f"TaskStatus={task_status}, "
            f"Percent={percent}"
        )

        for msg in data.get("Messages", []):
            message = msg.get("Message")
            if message:
                self.log(f"[{self.ip}] {component_name}: {message}")

        return data


    def is_task_waiting_for_host_reboot(self, task_data):
        """
        Detect status like:
            TaskState=Starting
            Percent=0
            Message='Task successfully scheduled.'

        This usually means the NextReboot job is waiting for host reboot.
        """

        if not task_data:
            return False

        task_state = task_data.get("TaskState")
        percent = task_data.get("PercentComplete")

        messages = []
        for msg in task_data.get("Messages", []):
            message = msg.get("Message")
            if message:
                messages.append(message.lower())

        message_text = " ".join(messages)

        percent_is_zero = percent in (0, "0", None)

        if task_state in ("Starting", "Pending", "New", "Scheduled") and percent_is_zero:
            if "scheduled" in message_text:
                return True

            if "successfully scheduled" in message_text:
                return True

            return True

        return False
    def force_restart_if_nextreboot_jobs_still_scheduled(self, task_map):
        """
        Inspect every non-iDRAC NextReboot task before deciding whether a host
        reboot is needed.

        Important: the first task (often BIOS) may already be Completed/Critical
        while later tasks are still only scheduled.  Therefore this method must
        not return after checking only the first task.

        Decision rules:
            1. If any NextReboot task is still scheduled (Starting/Pending/New/
               Scheduled with 0 percent), send one ForceRestart.
            2. If any task is actively progressing (>0 percent or Running), do
               not send another reboot.
            3. Completed/Critical tasks are recorded but do not prevent checking
               the remaining tasks.
            4. If all task states are unavailable, do not blindly reboot.
        """

        self.log(
            f"[{self.ip}] Checking all NextReboot jobs before ForceRestart decision..."
        )

        waiting_for_reboot = []
        active_tasks = []
        terminal_tasks = []
        unknown_tasks = []

        for component, task_location, install_option, installed_uri, expected_version in task_map:
            if install_option != INSTALL_OPTION_NEXT_REBOOT:
                continue

            self.log(f"[{self.ip}] Checking NextReboot task: {component}")
            task_data = self.query_task_once(component, task_location)

            if task_data is None:
                unknown_tasks.append(component)
                self.log(
                    f"[{self.ip}] {component}: state is currently unavailable; "
                    f"continue checking the remaining NextReboot tasks."
                )
                continue

            task_state = str(task_data.get("TaskState") or "")
            task_status = str(task_data.get("TaskStatus") or "")
            percent = task_data.get("PercentComplete")

            try:
                percent_value = int(percent) if percent is not None else 0
            except (TypeError, ValueError):
                percent_value = 0

            if self.is_task_waiting_for_host_reboot(task_data):
                waiting_for_reboot.append(component)
                continue

            if task_state in ("Running", "Stopping", "Suspended", "Service") or percent_value > 0:
                if task_state not in ("Completed", "Killed", "Exception", "Cancelled"):
                    active_tasks.append(component)
                    continue

            terminal_tasks.append(
                f"{component}(state={task_state or 'Unknown'}, "
                f"status={task_status or 'Unknown'}, percent={percent})"
            )

        if waiting_for_reboot:
            self.log(
                f"[{self.ip}] NextReboot tasks still waiting for host reboot: "
                f"{', '.join(waiting_for_reboot)}. Send ForceRestart now."
            )
            self.force_restart_server()
            self.log(
                f"[{self.ip}] ForceRestart submitted. "
                f"Wait 600s before checking iDRAC again..."
            )
            time.sleep(600)
            self.wait_until_idrac_back()
            return True

        if active_tasks:
            self.log(
                f"[{self.ip}] NextReboot tasks are already progressing: "
                f"{', '.join(active_tasks)}. No additional ForceRestart is needed."
            )
            return False

        if terminal_tasks:
            self.log(
                f"[{self.ip}] No NextReboot task is waiting for reboot. "
                f"Terminal task states: {'; '.join(terminal_tasks)}."
            )

        if unknown_tasks:
            self.log(
                f"[{self.ip}] Unable to determine task states for: "
                f"{', '.join(unknown_tasks)}. Do not send a blind ForceRestart."
            )

        self.log(f"[{self.ip}] No ForceRestart is required based on current task states.")
        return False

    def wait_until_idrac_back(self):
        """
        Wait until iDRAC Redfish service becomes reachable again.

        This is used after:
            - iDRAC NowAndReboot job
            - ForceRestart fallback
            - iDRAC firmware update / iDRAC reboot

        The check is tolerant because iDRAC may be unavailable for a long time
        during firmware update.
        """

        self.log(f"[{self.ip}] Waiting for iDRAC to become reachable again...")

        start_time = time.time()

        while True:
            elapsed = int(time.time() - start_time)

            try:
                response = self.request("GET", "/redfish/v1/", timeout=60)

                if response.status_code == 200:
                    self.log(f"[{self.ip}] iDRAC is reachable again.")
                    return True

                self.log(
                    f"[{self.ip}] iDRAC returned HTTP {response.status_code}. "
                    f"Elapsed={elapsed}s. Wait {IDRAC_REBOOT_POLL_INTERVAL}s and retry..."
                )

            except requests.RequestException as e:
                self.log(
                    f"[{self.ip}] iDRAC is not reachable yet. "
                    f"Elapsed={elapsed}s. Wait {IDRAC_REBOOT_POLL_INTERVAL}s and retry. "
                    f"Detail: {e}"
                )

            if elapsed > IDRAC_REBOOT_WAIT:
                raise TimeoutError(
                    f"iDRAC did not become reachable within {IDRAC_REBOOT_WAIT} seconds."
                )

            time.sleep(IDRAC_REBOOT_POLL_INTERVAL)
    def get_installed_firmware_version_by_uri(self, component_name, installed_uri):
        """Query the expected Installed firmware inventory URI directly."""
        if not installed_uri:
            return None

        try:
            response = self.request("GET", installed_uri, timeout=60)
        except requests.RequestException as e:
            self.log(
                f"[{self.ip}] {component_name}: failed to query installed firmware URI. "
                f"Detail: {e}"
            )
            return None

        if response.status_code != 200:
            self.log(
                f"[{self.ip}] {component_name}: installed firmware URI returned "
                f"HTTP {response.status_code}."
            )
            return None

        try:
            data = response.json()
        except Exception:
            self.log(f"[{self.ip}] {component_name}: installed firmware response is not JSON.")
            return None

        name = data.get("Name", "Unknown")
        version = data.get("Version")

        self.log(
            f"[{self.ip}] {component_name}: installed inventory found. "
            f"Name={name}, Version={version}"
        )

        return version

    def normalize_firmware_version(self, version):
        """
        Normalize version strings for comparison. Dell DUP names sometimes include
        package suffixes such as _A00_01, while FirmwareInventory may report only
        the actual component version such as 7.20.
        """
        if version is None:
            return None
        value = str(version).strip()
        # Drop common Dell package suffix after underscore, e.g. 7.20_A00_01 -> 7.20
        value = value.split("_")[0]
        return value.strip()

    def verify_firmware_version_installed(self, component_name, installed_uri, expected_version):
        """Return True if installed version equals expected DUP version."""
        if not expected_version:
            self.log(
                f"[{self.ip}] {component_name}: expected version is unknown. "
                f"Cannot verify by version."
            )
            return False

        installed_version = self.get_installed_firmware_version_by_uri(
            component_name,
            installed_uri,
        )

        if not installed_version:
            return False

        installed_raw = str(installed_version).strip()
        expected_raw = str(expected_version).strip()
        installed_norm = self.normalize_firmware_version(installed_raw)
        expected_norm = self.normalize_firmware_version(expected_raw)

        if installed_raw == expected_raw or installed_norm == expected_norm:
            self.log(
                f"[{self.ip}] {component_name}: firmware version verified. "
                f"Installed={installed_version}, Expected={expected_version}"
            )
            return True

        self.log(
            f"[{self.ip}] {component_name}: version not matched yet. "
            f"Installed={installed_version}, Expected={expected_version}, "
            f"InstalledNorm={installed_norm}, ExpectedNorm={expected_norm}"
        )
        return False

    def monitor_task_or_verify_version(
        self,
        component_name,
        task_location,
        installed_uri,
        expected_version,
    ):
        """
        Monitor a firmware task and fall back to FirmwareInventory verification.

        The loop stops when any limit is reached:
          - MAX_WAIT_AFTER_REBOOT total elapsed seconds;
          - TASK_CHECK_MAX_ATTEMPTS polling cycles;
          - TASK_CONNECTION_FAILURE_MAX consecutive cycles where both task and
            installed-inventory endpoints are unreachable.
        """
        self.log(f"[{self.ip}] Checking update progress: {component_name}")
        self.log(f"[{self.ip}] Task URI: {task_location}")
        self.log(f"[{self.ip}] Expected installed URI: {installed_uri}")
        self.log(f"[{self.ip}] Expected version: {expected_version}")
        self.log(
            f"[{self.ip}] Check limits: max_time={MAX_WAIT_AFTER_REBOOT}s, "
            f"max_attempts={TASK_CHECK_MAX_ATTEMPTS}, "
            f"max_consecutive_connection_failures={TASK_CONNECTION_FAILURE_MAX}"
        )

        start_time = time.time()
        attempts = 0
        consecutive_connection_failures = 0

        while True:
            elapsed = int(time.time() - start_time)

            if elapsed >= MAX_WAIT_AFTER_REBOOT:
                raise TimeoutError(
                    f"{component_name} task/version check stopped after reaching "
                    f"the maximum time of {MAX_WAIT_AFTER_REBOOT} seconds. "
                    f"Attempts={attempts}."
                )

            if attempts >= TASK_CHECK_MAX_ATTEMPTS:
                raise TimeoutError(
                    f"{component_name} task/version check stopped after "
                    f"{TASK_CHECK_MAX_ATTEMPTS} polling attempts. "
                    f"Elapsed={elapsed}s."
                )

            attempts += 1
            task_endpoint_unreachable = False

            try:
                response = self.request("GET", task_location, timeout=60)
            except requests.RequestException as e:
                task_endpoint_unreachable = True
                self.log(
                    f"[{self.ip}] {component_name}: task query connection failure "
                    f"(attempt {attempts}/{TASK_CHECK_MAX_ATTEMPTS}). Detail: {e}"
                )
                response = None

            if response is None:
                inventory_reachable = False
                try:
                    installed_version = self.get_installed_firmware_version_by_uri(
                        component_name, installed_uri
                    )
                    inventory_reachable = installed_version is not None
                    if installed_version is not None and expected_version:
                        installed_raw = str(installed_version).strip()
                        expected_raw = str(expected_version).strip()
                        if (
                            installed_raw == expected_raw
                            or self.normalize_firmware_version(installed_raw)
                            == self.normalize_firmware_version(expected_raw)
                        ):
                            self.log(
                                f"[{self.ip}] {component_name}: firmware version verified. "
                                f"Installed={installed_version}, Expected={expected_version}"
                            )
                            return True
                except requests.RequestException:
                    inventory_reachable = False

                if task_endpoint_unreachable and not inventory_reachable:
                    consecutive_connection_failures += 1
                else:
                    consecutive_connection_failures = 0

                if consecutive_connection_failures >= TASK_CONNECTION_FAILURE_MAX:
                    raise TimeoutError(
                        f"{component_name} task/version check stopped after "
                        f"{TASK_CONNECTION_FAILURE_MAX} consecutive connection-failure "
                        f"cycles. The iDRAC is unreachable. Attempts={attempts}, "
                        f"Elapsed={elapsed}s."
                    )

                self.log(
                    f"[{self.ip}] {component_name}: not confirmed. Consecutive "
                    f"connection failures={consecutive_connection_failures}/"
                    f"{TASK_CONNECTION_FAILURE_MAX}. Wait {POLL_INTERVAL}s and retry."
                )
                time.sleep(POLL_INTERVAL)
                continue

            consecutive_connection_failures = 0

            if response.status_code in (404, 500, 503):
                self.log(
                    f"[{self.ip}] {component_name}: task query returned HTTP "
                    f"{response.status_code} (attempt {attempts}/{TASK_CHECK_MAX_ATTEMPTS}). "
                    f"Try firmware inventory version check."
                )
                if self.verify_firmware_version_installed(
                    component_name, installed_uri, expected_version
                ):
                    return True
                time.sleep(POLL_INTERVAL)
                continue

            if response.status_code not in (200, 202):
                self.log(
                    f"[{self.ip}] {component_name}: unexpected task HTTP "
                    f"{response.status_code} (attempt {attempts}/{TASK_CHECK_MAX_ATTEMPTS})."
                )
                self.log(self.response_error_text(response))
                if self.verify_firmware_version_installed(
                    component_name, installed_uri, expected_version
                ):
                    return True
                time.sleep(POLL_INTERVAL)
                continue

            try:
                data = response.json()
            except Exception:
                self.log(
                    f"[{self.ip}] {component_name}: task response is not valid JSON "
                    f"(attempt {attempts}/{TASK_CHECK_MAX_ATTEMPTS})."
                )
                if self.verify_firmware_version_installed(
                    component_name, installed_uri, expected_version
                ):
                    return True
                time.sleep(POLL_INTERVAL)
                continue

            task_state = data.get("TaskState")
            task_status = data.get("TaskStatus")
            percent = data.get("PercentComplete")

            self.log(
                f"[{self.ip}] {component_name}: TaskState={task_state}, "
                f"TaskStatus={task_status}, Percent={percent}, "
                f"Attempt={attempts}/{TASK_CHECK_MAX_ATTEMPTS}, Elapsed={elapsed}s"
            )

            for msg in data.get("Messages", []):
                message = msg.get("Message")
                if message:
                    self.log(f"[{self.ip}] {component_name}: {message}")

            if task_state == "Completed":
                if task_status in ("OK", "Warning", None):
                    self.verify_firmware_version_installed(
                        component_name, installed_uri, expected_version
                    )
                    return True

                if self.verify_firmware_version_installed(
                    component_name, installed_uri, expected_version
                ):
                    return True

                raise FirmwareUpdateError(
                    f"{component_name} completed but status is abnormal: "
                    f"TaskStatus={task_status}"
                )

            if task_state in ("Killed", "Exception", "Cancelled"):
                if self.verify_firmware_version_installed(
                    component_name, installed_uri, expected_version
                ):
                    return True
                raise FirmwareUpdateError(
                    f"{component_name} failed after reboot: "
                    f"TaskState={task_state}, TaskStatus={task_status}"
                )

            time.sleep(POLL_INTERVAL)

    def parse_expected_firmware_info(self, available_uri):
        """
        Example:
            /redfish/v1/UpdateService/FirmwareInventory/Available-25227-6.10.80.00__iDRAC.Embedded.1-1

        Expected:
            installed_uri = /redfish/v1/UpdateService/FirmwareInventory/Installed-25227-6.10.80.00__iDRAC.Embedded.1-1
            expected_version = 6.10.80.00
        """

        installed_uri = available_uri.replace("/Available-", "/Installed-")
        installed_uri = installed_uri.replace("Available-", "Installed-")

        expected_version = None

        match = re.search(r"Available-\d+-(.+?)(?:__|$)", available_uri)
        if match:
            expected_version = match.group(1)

        return {
            "available_uri": available_uri,
            "installed_uri": installed_uri,
            "expected_version": expected_version,
        }


    def _extract_tsr_job_reference(self, response):
        """Extract an asynchronous job URI/ID from a Dell Redfish response."""
        location = response.headers.get("Location")
        if location:
            return location.strip()

        try:
            data = response.json()
        except Exception:
            return None

        for key in ("Job", "JobUri", "JobURI", "Task", "@odata.id"):
            value = data.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
            if isinstance(value, dict):
                nested = value.get("@odata.id") or value.get("Id")
                if nested:
                    return str(nested).strip()

        job_id = data.get("Id") or data.get("JobId") or data.get("JobID")
        if job_id:
            return str(job_id).strip()
        return None

    def _tsr_job_candidates(self, job_reference):
        """Build compatible Dell JobService / Redfish TaskService URIs."""
        if not job_reference:
            return []

        value = str(job_reference).strip()
        candidates = []
        if value.startswith(("http://", "https://", "/")):
            candidates.append(value)

        job_id = value.rstrip("/").split("/")[-1]
        if job_id:
            candidates.extend([
                f"/redfish/v1/Managers/iDRAC.Embedded.1/Oem/Dell/Jobs/{job_id}",
                f"/redfish/v1/TaskService/Tasks/{job_id}",
                f"/redfish/v1/Dell/Managers/iDRAC.Embedded.1/Jobs/{job_id}",
            ])

        unique = []
        for item in candidates:
            if item not in unique:
                unique.append(item)
        return unique

    def _get_support_assist_action_uri(self):
        """
        Discover the current SupportAssistCollection action from DellLCService.
        The discovered target is preferred over the documented fallback URI.
        """
        self.log(f"[{self.ip}] Checking SupportAssistCollection action support...")
        response = self.request("GET", TSR_SERVICE_URI, timeout=60)
        if response.status_code != 200:
            raise FirmwareUpdateError(
                f"Unable to read DellLCService. HTTP {response.status_code}\n"
                f"{self.response_error_text(response)}"
            )

        try:
            data = response.json()
        except Exception as exc:
            raise FirmwareUpdateError(
                "DellLCService response is not valid JSON."
            ) from exc

        actions = data.get("Actions") or {}
        for action_name, action_data in actions.items():
            if "SupportAssistCollection" not in str(action_name):
                continue
            if isinstance(action_data, dict):
                target = action_data.get("target") or action_data.get("Target")
                if target:
                    self.log(
                        f"[{self.ip}] SupportAssistCollection action discovered: {target}"
                    )
                    return target
            self.log(
                f"[{self.ip}] SupportAssistCollection is advertised; "
                f"using documented action URI."
            )
            return TSR_ACTION_URI

        raise FirmwareUpdateError(
            "This iDRAC does not advertise DellLCService.SupportAssistCollection. "
            "Update iDRAC firmware or verify that SupportAssist Collection is supported."
        )

    def start_support_assist_collection(self, selectors=None):
        """
        Start Dell SupportAssistCollection using ShareType=Local.

        如果 iDRAC 返回 SRV085，表示 SupportAssist EULA 尚未接受：
            1. 自动调用 SupportAssistAcceptEULA；
            2. 接受成功后重新提交一次 Collection 请求。

        With Local export, iDRAC creates the archive in its temporary local
        storage. The completed job returns a Location header for downloading it.
        """
        selected = list(selectors or TSR_LOCAL_SELECTORS)

        if not selected:
            raise FirmwareUpdateError(
                "Select at least one SupportAssist data component."
            )

        invalid = [
            item
            for item in selected
            if item not in TSR_SELECTOR_VALUES
        ]

        if invalid:
            raise FirmwareUpdateError(
                f"Unsupported SupportAssist selector(s): "
                f"{', '.join(invalid)}"
            )

        action_uri = self._get_support_assist_action_uri()

        payload = {
            "ShareType": "Local",
            "DataSelectorArrayIn": selected,
        }

        self.log(
            f"[{self.ip}] Starting local SupportAssist Collection: "
            f"{payload}"
        )

        response = self.request(
            "POST",
            action_uri,
            json=payload,
            headers={"Content-Type": "application/json"},
            timeout=120,
        )

        # 第一次请求因 EULA 未接受而失败
        if (
            response.status_code not in (200, 202)
            and self.is_support_assist_eula_error(response)
        ):
            self.log(
                f"[{self.ip}] SupportAssist EULA is not accepted."
            )
            self.log(
                f"[{self.ip}] Accepting SupportAssist EULA "
                f"through Redfish API..."
            )

            self.accept_support_assist_eula()

            # 给 iDRAC 少量时间保存状态
            self.log(
                f"[{self.ip}] EULA accepted. Wait 3 seconds "
                f"before retrying SupportAssist Collection..."
            )
            time.sleep(3)

            self.log(
                f"[{self.ip}] Retrying local SupportAssist Collection: "
                f"{payload}"
            )

            response = self.request(
                "POST",
                action_uri,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=120,
            )

        # 接受 EULA 后仍失败，或者是其他错误
        if response.status_code not in (200, 202):
            raise FirmwareUpdateError(
                f"Failed to start SupportAssist Collection. "
                f"HTTP {response.status_code}\n"
                f"{self.response_error_text(response)}"
            )

        job_reference = self._extract_tsr_job_reference(response)

        if not job_reference:
            raise FirmwareUpdateError(
                "SupportAssist Collection was accepted, but iDRAC "
                "returned no Location/Job reference."
            )

        self.log(
            f"[{self.ip}] SupportAssist Collection accepted. "
            f"HTTP {response.status_code}, Job={job_reference}"
        )

        return job_reference

    def _extract_support_assist_status(self, data):
        """Normalize iDRAC9 and iDRAC10 job status payloads."""
        if not isinstance(data, dict):
            return None, None, None, ""

        source = data
        oem = data.get("Oem")
        if isinstance(oem, dict):
            dell = oem.get("Dell")
            if isinstance(dell, dict):
                source = dell

        state = (
            source.get("JobState")
            or source.get("TaskState")
            or source.get("State")
            or data.get("JobState")
            or data.get("TaskState")
            or data.get("State")
        )
        status = (
            source.get("JobStatus")
            or source.get("TaskStatus")
            or data.get("JobStatus")
            or data.get("TaskStatus")
        )
        percent = source.get("PercentComplete", data.get("PercentComplete"))
        message = source.get("Message") or data.get("Message") or data.get("Name") or ""

        messages = []
        for item in data.get("Messages", []) or []:
            if isinstance(item, dict) and item.get("Message"):
                messages.append(str(item["Message"]))
        if messages:
            message = " | ".join(messages)

        return state, status, percent, str(message)
    def is_support_assist_eula_error(self, response):
        """检查 SupportAssist Collection 是否因为未接受 EULA 而失败。"""
        for message in self._extended_messages(response):
            message_id = str(message.get("MessageId", ""))
            message_text = str(message.get("Message", ""))

            if "SRV085" in message_id:
                return True

            if (
                "SupportAssist" in message_text
                and "EULA" in message_text
                and "not accepted" in message_text
            ):
                return True

        return False


    def get_support_assist_eula_action_uri(self):
        """
        优先从 DellLCService 动态发现 SupportAssistAcceptEULA Action。
        如果当前 iDRAC 未公布 target，则使用 Dell 官方固定 URI。
        """
        fallback_uri = (
            "/redfish/v1/Dell/Managers/iDRAC.Embedded.1/"
            "DellLCService/Actions/"
            "DellLCService.SupportAssistAcceptEULA"
        )

        try:
            response = self.request("GET", TSR_SERVICE_URI, timeout=60)

            if response.status_code == 200:
                data = response.json()
                actions = data.get("Actions") or {}

                for action_name, action_data in actions.items():
                    if "SupportAssistAcceptEULA" not in str(action_name):
                        continue

                    if isinstance(action_data, dict):
                        target = (
                            action_data.get("target")
                            or action_data.get("Target")
                        )

                        if target:
                            self.log(
                                f"[{self.ip}] SupportAssistAcceptEULA "
                                f"action discovered: {target}"
                            )
                            return target

        except Exception as exc:
            self.log(
                f"[{self.ip}] Unable to discover EULA action dynamically: {exc}"
            )

        self.log(
            f"[{self.ip}] Use fallback SupportAssistAcceptEULA URI: "
            f"{fallback_uri}"
        )
        return fallback_uri


    def accept_support_assist_eula(self):
        """通过 Redfish 接受 SupportAssist EULA。"""
        action_uri = self.get_support_assist_eula_action_uri()

        self.log(
            f"[{self.ip}] Accepting SupportAssist EULA through Redfish..."
        )

        response = self.request(
            "POST",
            action_uri,
            json={},
            headers={"Content-Type": "application/json"},
            timeout=120,
        )

        message_ids = []
        for message in self._extended_messages(response):
            message_id = str(message.get("MessageId", ""))
            if message_id:
                message_ids.append(message_id)

            message_text = message.get("Message")
            if message_text:
                self.log(
                    f"[{self.ip}] SupportAssist EULA: {message_text}"
                )

        # 部分 iDRAC 版本可能通过 ExtendedInfo 返回 SRV074/SRV095。
        accepted_message = any(
            "SRV074" in message_id or "SRV095" in message_id
            for message_id in message_ids
        )

        if response.status_code in (200, 201, 202, 204) or accepted_message:
            self.log(
                f"[{self.ip}] SupportAssist EULA is accepted."
            )
            return True

        raise FirmwareUpdateError(
            f"Failed to accept SupportAssist EULA. "
            f"HTTP {response.status_code}\n"
            f"{self.response_error_text(response)}"
        )

    def _extract_support_assist_download_uri(self, response, data=None):
        """Return a ZIP download URI from response headers or response JSON."""
        location = response.headers.get("Location")
        if location:
            location_text = str(location).strip()
            lower = location_text.lower()
            if ".zip" in lower or "sacollect" in lower:
                return location_text

        def find_zip_value(value):
            if isinstance(value, str):
                lower = value.lower()
                if ".zip" in lower or "sacollect" in lower:
                    return value.strip()
                return None
            if isinstance(value, dict):
                preferred_keys = (
                    "Location", "location", "Uri", "URI", "DownloadUri",
                    "DownloadURI", "FileUri", "FileURI", "@odata.id",
                )
                for key in preferred_keys:
                    if key in value:
                        found = find_zip_value(value[key])
                        if found:
                            return found
                for nested in value.values():
                    found = find_zip_value(nested)
                    if found:
                        return found
            if isinstance(value, list):
                for nested in value:
                    found = find_zip_value(nested)
                    if found:
                        return found
            return None

        return find_zip_value(data)

    def monitor_support_assist_collection(self, job_reference):
        """Poll the Dell job until a downloadable SupportAssist ZIP is available."""
        candidates = self._tsr_job_candidates(job_reference)
        if not candidates:
            raise FirmwareUpdateError(
                "Cannot build a SupportAssist job URI from the iDRAC response."
            )

        self.log(f"[{self.ip}] SupportAssist job candidates: {candidates}")
        start_time = time.time()
        active_uri = None
        completed_without_uri_at = None
        last_state = None
        last_message = None

        while True:
            elapsed = int(time.time() - start_time)
            if elapsed > TSR_JOB_TIMEOUT:
                raise TimeoutError(
                    f"SupportAssist Collection timed out after {TSR_JOB_TIMEOUT}s. "
                    f"LastState={last_state}, LastMessage={last_message}"
                )

            probe_uris = []
            if active_uri:
                probe_uris.append(active_uri)
            probe_uris.extend(uri for uri in candidates if uri != active_uri)

            response = None
            data = None
            selected_uri = None
            last_http = None

            for job_uri in probe_uris:
                try:
                    candidate_response = self.request("GET", job_uri, timeout=60)
                except requests.RequestException as exc:
                    self.log(
                        f"[{self.ip}] SupportAssist job query failed temporarily: {exc}"
                    )
                    continue

                last_http = candidate_response.status_code
                if candidate_response.status_code not in (200, 202, 204):
                    if candidate_response.status_code not in (404, 500, 503):
                        self.log(
                            f"[{self.ip}] SupportAssist job query returned HTTP "
                            f"{candidate_response.status_code}: "
                            f"{self.response_error_text(candidate_response)}"
                        )
                    continue

                response = candidate_response
                selected_uri = job_uri
                active_uri = job_uri
                if candidate_response.status_code != 204:
                    try:
                        data = candidate_response.json()
                    except Exception:
                        data = None
                break

            if response is None:
                self.log(
                    f"[{self.ip}] SupportAssist job is not readable yet "
                    f"(last HTTP={last_http}). Elapsed={elapsed}s; "
                    f"retry in {TSR_JOB_POLL_INTERVAL}s."
                )
                time.sleep(TSR_JOB_POLL_INTERVAL)
                continue

            download_uri = self._extract_support_assist_download_uri(response, data)
            if download_uri:
                self.log(
                    f"[{self.ip}] SupportAssist ZIP is ready for download: {download_uri}"
                )
                return download_uri

            state, status, percent, message = self._extract_support_assist_status(data)
            last_state = state
            last_message = message
            self.log(
                f"[{self.ip}] SupportAssist: State={state}, Status={status}, "
                f"Percent={percent}, Elapsed={elapsed}s, Message={message}"
            )

            normalized_state = str(state or "").lower()
            normalized_message = str(message or "").lower()

            if normalized_state == "completedwitherrors":
                raise FirmwareUpdateError(
                    "SupportAssist Collection completed with errors. "
                    f"Message={message}. Check the iDRAC Lifecycle Log for details."
                )

            if normalized_state in (
                "failed", "exception", "killed", "cancelled", "canceled", "interrupted"
            ) or any(word in normalized_message for word in ("failed", "unable", "error")):
                raise FirmwareUpdateError(
                    f"SupportAssist Collection failed: State={state}, "
                    f"Status={status}, Message={message}"
                )

            if normalized_state == "completed" or "local path" in normalized_message:
                if completed_without_uri_at is None:
                    completed_without_uri_at = time.time()
                    self.log(
                        f"[{self.ip}] Collection is completed; waiting for the "
                        f"download Location header. Job URI={selected_uri}"
                    )
                elif time.time() - completed_without_uri_at > 60:
                    raise FirmwareUpdateError(
                        "SupportAssist Collection completed, but iDRAC did not return "
                        "a ZIP download Location header within 60 seconds."
                    )

            time.sleep(TSR_JOB_POLL_INTERVAL)

    def download_support_assist_collection(self, download_uri, service_tag):
        """
        Download one SupportAssist ZIP into the server's SN folder.

        Final path:
            <TSR_LOCAL_ROOT>/<SN>/TSR_<SN>.zip

        Example:
            /app/data/tsr/7M4BK54/TSR_7M4BK54.zip
        """
        safe_sn = sanitize_tsr_filename_part(service_tag)
        sn_folder = build_tsr_sn_folder(service_tag)
        staging_file = build_tsr_sn_staging_path(service_tag)

        # 最终统一命名为 TSR_<SN>.zip
        destination = sn_folder / f"TSR_{safe_sn}.zip"

        self.log(
            f"[{self.ip}] Downloading SupportAssist ZIP into temporary file: "
            f"{staging_file}"
        )

        try:
            response = self.request(
                "GET",
                download_uri,
                stream=True,
                timeout=TSR_DOWNLOAD_TIMEOUT,
            )

            if response.status_code != 200:
                raise FirmwareUpdateError(
                    f"Failed to download SupportAssist ZIP. "
                    f"HTTP {response.status_code}\n"
                    f"{self.response_error_text(response)}"
                )

            total_bytes = 0

            with open(staging_file, "wb") as output:
                for chunk in response.iter_content(
                    chunk_size=1024 * 1024
                ):
                    if not chunk:
                        continue

                    output.write(chunk)
                    total_bytes += len(chunk)

            if total_bytes <= 0:
                raise FirmwareUpdateError(
                    "Downloaded SupportAssist ZIP is empty."
                )

            # 检查下载内容是否确实为 ZIP 文件
            with open(staging_file, "rb") as check_file:
                signature = check_file.read(4)

            valid_zip_signatures = (
                b"PK\x03\x04",
                b"PK\x05\x06",
                b"PK\x07\x08",
            )

            if signature not in valid_zip_signatures:
                raise FirmwareUpdateError(
                    "Downloaded SupportAssist response is not a valid ZIP "
                    f"archive (first bytes={signature!r})."
                )

            # Path.replace 会覆盖同名的旧报告。
            # 因此每台服务器始终保留最新的 TSR_<SN>.zip。
            staging_file.replace(destination)

            # 删除旧版本程序生成的文件：
            #   <TSR_LOCAL_ROOT>/<SN>.zip
            #   <TSR_LOCAL_ROOT>/<SN>/<SN>.zip
            legacy_files = (
                build_legacy_tsr_root_file(service_tag),
                build_legacy_tsr_sn_file(service_tag),
            )

            for legacy_file in legacy_files:
                try:
                    if (
                        legacy_file.exists()
                        and legacy_file.resolve()
                        != destination.resolve()
                    ):
                        legacy_file.unlink()

                        self.log(
                            f"[{self.ip}] Removed legacy TSR file: "
                            f"{legacy_file}"
                        )

                except OSError as exc:
                    self.log(
                        f"[{self.ip}] Warning: unable to remove legacy "
                        f"TSR file {legacy_file}: {exc}"
                    )

            self.log(
                f"[{self.ip}] SupportAssist report saved: "
                f"{destination} ({total_bytes} bytes)"
            )

            return destination

        finally:
            if staging_file.exists():
                try:
                    staging_file.unlink()
                except OSError:
                    pass

    def collect_support_assist_report(self, service_tag, selectors=None):
        """Start, monitor, download, and save one local SupportAssist Collection."""
        job_reference = self.start_support_assist_collection(selectors)
        download_uri = self.monitor_support_assist_collection(job_reference)
        local_path = self.download_support_assist_collection(
            download_uri=download_uri,
            service_tag=service_tag,
        )
        return {
            "job_reference": job_reference,
            "download_uri": download_uri,
            "local_path": local_path,
        }



# ============================================================
# Helper functions
# ============================================================


def sanitize_tsr_filename_part(value):
    """Return a filesystem-safe token for TSR folder and filename creation."""
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(value or "Unknown").strip())
    return cleaned.strip("._") or "Unknown"


def build_tsr_sn_folder(service_tag):
    """Create/reuse and return <TSR_LOCAL_ROOT>/<SN>."""
    safe_sn = sanitize_tsr_filename_part(service_tag)
    sn_folder = TSR_LOCAL_ROOT / safe_sn
    sn_folder.mkdir(parents=True, exist_ok=True)
    return sn_folder


def build_tsr_local_destination(service_tag, original_filename="sacollect.zip"):
    """Return the SN-folder destination while preserving the supplied filename."""
    sn_folder = build_tsr_sn_folder(service_tag)
    safe_filename = sanitize_support_assist_filename(original_filename)
    return sn_folder / safe_filename


def sanitize_support_assist_filename(filename):
    """Keep iDRAC's filename while removing path traversal and invalid characters."""
    value = unquote(str(filename or "").strip())
    value = value.replace("\\", "/").split("/")[-1]
    value = re.sub(r'[<>:"/\\|?*\x00-\x1F]+', "_", value).strip(" .")
    if not value:
        value = "sacollect.zip"
    if not value.lower().endswith(".zip"):
        value += ".zip"
    return value


def extract_support_assist_filename(response, download_uri):
    """Extract the original ZIP filename from headers, then from the download URI."""
    content_disposition = str(response.headers.get("Content-Disposition", ""))

    # RFC 5987 form: filename*=UTF-8''encoded-name.zip
    match = re.search(
        r"filename\*\s*=\s*(?:UTF-8''|utf-8'')?([^;]+)",
        content_disposition,
        flags=re.IGNORECASE,
    )
    if match:
        return sanitize_support_assist_filename(match.group(1).strip().strip('"'))

    # Traditional form: filename="name.zip" or filename=name.zip
    match = re.search(
        r'filename\s*=\s*(?:"([^"]+)"|([^;]+))',
        content_disposition,
        flags=re.IGNORECASE,
    )
    if match:
        return sanitize_support_assist_filename((match.group(1) or match.group(2)).strip())

    uri_path = urlparse(str(download_uri)).path
    uri_filename = Path(unquote(uri_path)).name
    return sanitize_support_assist_filename(uri_filename or "sacollect.zip")


def build_tsr_sn_staging_path(service_tag):
    """Return a hidden temporary download path inside the server's SN folder."""
    safe_sn = sanitize_tsr_filename_part(service_tag)
    sn_folder = build_tsr_sn_folder(service_tag)
    return sn_folder / f".{safe_sn}_{int(time.time() * 1000)}.download"


def build_legacy_tsr_root_file(service_tag):
    """Return the old root-level <SN>.zip path used by earlier versions."""
    safe_sn = sanitize_tsr_filename_part(service_tag)
    return TSR_LOCAL_ROOT / f"{safe_sn}.zip"


def build_legacy_tsr_sn_file(service_tag):
    """Return the old <SN>/<SN>.zip path used by earlier versions."""
    safe_sn = sanitize_tsr_filename_part(service_tag)
    return build_tsr_sn_folder(service_tag) / f"{safe_sn}.zip"


def parse_last_octets(value):
    """
    Supported input:
        120
        120,121,122
        120-125
        120,122-125,130
    """
    result = []
    clean_value = value.replace(" ", "")

    for part in clean_value.split(","):
        if not part:
            continue
        if "-" in part:
            start, end = part.split("-", 1)
            start = int(start)
            end = int(end)
            if start > end:
                raise ValueError(f"Invalid range: {part}")
            result.extend(range(start, end + 1))
        else:
            result.append(int(part))

    result = sorted(set(result))
    if not result:
        raise ValueError("No valid IP last octet was provided.")

    for i in result:
        if i < 1 or i > 254:
            raise ValueError(f"Invalid IP last octet: {i}. Must be 1-254.")
    return result


def build_ips(last_octets):
    return [f"{IP_PREFIX}{i}" for i in last_octets]


def load_paths_json():
    if not PATHS_JSON.exists():
        raise FileNotFoundError(f"paths.json not found: {PATHS_JSON}")
    with open(PATHS_JSON, "r", encoding="utf-8") as f:
        return json.load(f)


def detect_model_key(redfish_model, paths_data):
    model_text = redfish_model.upper()
    for key in paths_data.keys():
        if key.upper() in model_text:
            return key

    match = re.search(r"R\d{3,4}[A-Z]*", model_text)
    if match:
        possible_key = match.group(0)
        if possible_key in paths_data:
            return possible_key
        # Some Redfish models include suffixes, e.g. R660XS, while paths.json may contain R660.
        base_match = re.search(r"R\d{3,4}", possible_key)
        if base_match and base_match.group(0) in paths_data:
            return base_match.group(0)

    raise RuntimeError(
        f"Cannot match model '{redfish_model}' with paths.json keys: {list(paths_data.keys())}"
    )


def order_firmware_items(firmware_map):
    """
    iDRAC is always last. Missing keys are skipped. Extra keys are included before iDRAC.
    """
    preferred_order = [
        "BIOS",
        "NIC",
        "Firmware",
        "RAID",
        "SAS",
        "HBA",
        "BOSS",
        "Diagnostics",
        "SSD",
        "CPLD",
        "PowerSupply",
    ]

    ordered = []
    used = set()

    for key in preferred_order:
        for actual_key, value in firmware_map.items():
            if actual_key.lower() == key.lower() and actual_key.lower() != "idrac":
                ordered.append((actual_key, value))
                used.add(actual_key)

    for key, value in firmware_map.items():
        if key not in used and key.lower() != "idrac":
            ordered.append((key, value))
            used.add(key)

    for key, value in firmware_map.items():
        if key.lower() == "idrac":
            ordered.append((key, value))

    return ordered


def make_result(ip):
    return {
        "ip": ip,
        "model": None,
        "service_tag": None,
        "serial_number": None,
        "model_key": None,
        "jobs_created": [],
        "completed": [],
        "skipped": [],
        "failed": [],
    }


# ============================================================
# Per-server workflow
# ============================================================

def _stage_firmware_for_one_server(
    ip,
    updater,
    paths_data,
    log_func,
    cached_info,
    login_status,
    result,
):
    """Upload every applicable image and create every job while holding the global slot."""
    server_info = cached_info
    result["model"] = server_info.get("model")
    result["service_tag"] = server_info.get("service_tag")
    result["serial_number"] = server_info.get("serial_number")

    if login_status != "new" or not NEW_PASSWORD:
        raise FirmwareUpdateError("请先完成并验证独立的 iDRAC 改密步骤。")
    updater.password = NEW_PASSWORD

    model_key = detect_model_key(server_info["model"], paths_data)
    result["model_key"] = model_key
    log_func(f"[{ip}] Matched model key in paths.json: {model_key}")

    # Read-only revalidation. Firmware never changes an account.
    if not updater.verify_current_password():
        raise FirmwareUpdateError("登录状态已变化，请重新 Load 并核对 iDRAC 密码状态。")

    firmware_items = order_firmware_items(paths_data[model_key])
    task_map = []

    log_func(f"[{ip}] Firmware list:")
    for component, path in firmware_items:
        log_func(f"[{ip}]   {component}: {path}")

    for component, firmware_path in firmware_items:
        try:
            firmware_info = updater.upload_firmware(component, firmware_path)
            is_idrac = component.lower() == "idrac"
            install_option = (
                INSTALL_OPTION_IDRAC_REBOOT
                if is_idrac
                else INSTALL_OPTION_NEXT_REBOOT
            )

            task_location = updater.create_update_job(
                component_name=component,
                software_identity_uri=firmware_info["available_uri"],
                install_option=install_option,
            )

            task_map.append((
                component,
                task_location,
                install_option,
                firmware_info.get("installed_uri"),
                firmware_info.get("expected_version"),
            ))
            result["jobs_created"].append(f"{component} ({install_option})")

            if is_idrac:
                log_func(
                    f"[{ip}] iDRAC job was created with NowAndReboot. "
                    f"Reboot should be triggered by iDRAC job."
                )
            else:
                log_func(f"[{ip}] {component} job created with NextReboot.")
                log_func(
                    f"[{ip}] Wait {WAIT_BETWEEN_FIRMWARE_SECONDS}s "
                    f"before next firmware..."
                )
                time.sleep(WAIT_BETWEEN_FIRMWARE_SECONDS)

        except FirmwareNotApplicableError:
            log_func(f"[{ip}] [SKIP] {component}: not applicable to this server.")
            result["skipped"].append(f"{component}: not applicable")
        except FileNotFoundError as exc:
            log_func(f"[{ip}] [SKIP] {component}: firmware file not found.")
            log_func(f"[{ip}]        {exc}")
            result["skipped"].append(f"{component}: file not found")
        except Exception as exc:
            log_func(f"[{ip}] [FAIL] {component}: {exc}")
            result["failed"].append(f"{component}: {exc}")
            raise

    log_func(
        f"[{ip}] All applicable firmware uploads and job creations are finished."
    )
    return task_map


def _finish_one_server_after_staging(ip, updater, task_map, log_func, result):
    """Wait for reboot, trigger host reboot if needed, and verify all jobs."""
    if not task_map:
        log_func(f"[{ip}] No firmware update jobs were created. Skip reboot.")
        return result

    idrac_reboot_job_created = any(
        component.lower() == "idrac"
        and install_option == INSTALL_OPTION_IDRAC_REBOOT
        for component, _, install_option, _, _ in task_map
    )

    if idrac_reboot_job_created:
        log_func(
            f"[{ip}] All applicable jobs created. "
            f"iDRAC NowAndReboot job should trigger iDRAC reboot/update."
        )
        log_func(f"[{ip}] Wait 600s before polling iDRAC availability...")
        time.sleep(600)
        updater.wait_until_idrac_back()
        updater.force_restart_if_nextreboot_jobs_still_scheduled(task_map)
    else:
        log_func(
            f"[{ip}] No iDRAC NowAndReboot job was created. "
            f"Send ForceRestart to trigger NextReboot jobs."
        )
        updater.force_restart_server()
        log_func(f"[{ip}] Wait 600s before polling iDRAC availability...")
        time.sleep(600)
        updater.wait_until_idrac_back()

    for component, task_location, install_option, installed_uri, expected_version in task_map:
        try:
            updater.monitor_task_or_verify_version(
                component_name=component,
                task_location=task_location,
                installed_uri=installed_uri,
                expected_version=expected_version,
            )
            if expected_version:
                result["completed"].append(
                    f"{component} ({install_option}) version={expected_version}"
                )
            else:
                result["completed"].append(f"{component} ({install_option})")
        except Exception as exc:
            log_func(
                f"[{ip}] [FAIL] Task/version check failed for {component}: {exc}"
            )
            result["failed"].append(
                f"{component} task/version check: {exc}"
            )

    return result


def update_one_server_with_cached_info(
    ip,
    paths_data,
    log_func,
    cached_info,
    login_status,
):
    """
    Run one server workflow.

    Multiple callers may invoke this function concurrently. The global staging
    coordinator guarantees that only one IP at a time can upload firmware and
    create update jobs. After staging is released, different servers may wait
    for reboot and monitor tasks concurrently.
    """
    updater = RedfishFirmwareUpdater(ip, log_func)
    result = make_result(ip)

    log_func("")
    log_func("=" * 100)
    log_func(f"START SERVER {ip}")
    log_func("=" * 100)

    try:
        with SERVER_WORKFLOW_COORDINATOR.slot(ip, log_func):
            with FIRMWARE_STAGING_COORDINATOR.slot(ip, log_func):
                task_map = _stage_firmware_for_one_server(
                    ip=ip,
                    updater=updater,
                    paths_data=paths_data,
                    log_func=log_func,
                    cached_info=cached_info,
                    login_status=login_status,
                    result=result,
                )

            # The staging slot is released here. The next IP may now upload while
            # this IP performs long reboot waiting and task/version monitoring.
            _finish_one_server_after_staging(
                ip=ip,
                updater=updater,
                task_map=task_map,
                log_func=log_func,
                result=result,
            )

            if result["failed"]:
                log_func(f"FINISH SERVER {ip}: COMPLETED WITH FAILURES")
            else:
                log_func(f"FINISH SERVER {ip}: SUCCESS")
            return result

    except Exception as exc:
        message = str(exc)
        if message and message not in result["failed"]:
            result["failed"].append(message)
        log_func(f"FAILED SERVER {ip}: {exc}")
        return result


def update_servers_by_ip(
    servers,
    paths_data,
    log_func,
    max_workers=MAX_WORKERS,
):
    """
    Convenience batch runner.

    Each item in ``servers`` must contain: ip, cached_info, and login_status.
    Worker threads may run concurrently, but staging remains globally serialized.
    """
    results = []
    worker_count = max(1, int(max_workers))

    with ThreadPoolExecutor(max_workers=worker_count) as executor:
        futures = {
            executor.submit(
                update_one_server_with_cached_info,
                item["ip"],
                paths_data,
                log_func,
                item["cached_info"],
                item["login_status"],
            ): item["ip"]
            for item in servers
        }

        for future in as_completed(futures):
            ip = futures[future]
            try:
                results.append(future.result())
            except Exception as exc:
                log_func(f"[{ip}] Unhandled batch worker error: {exc}")
                failed_result = make_result(ip)
                failed_result["failed"].append(str(exc))
                results.append(failed_result)

    return results
