#!/usr/bin/env python3
"""Browser-based UI for iDrac-Tools on QNAP."""

from __future__ import annotations

import os
import hmac
import ipaddress
import re
import json
import logging
import queue
import threading
import uuid
from collections import deque
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from flask import Flask, Response, jsonify, render_template, request

import firmware_core as core


# -----------------------------------------------------------------------------
# Container configuration
# -----------------------------------------------------------------------------
def env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return max(1, value)


def env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


core.IP_PREFIX = os.getenv("IP_PREFIX", "192.0.2.")
# iDRAC credentials are loaded by firmware_core from the existing environment.
APP_HOST = os.getenv("APP_HOST", "0.0.0.0")
APP_PORT = env_int("APP_PORT", 8086)
CONFIG_PATH = os.getenv("CONFIG_PATH", os.getenv("PATHS_JSON", "/app/config/paths.json"))
FIRMWARE_ROOT = Path(os.getenv("FIRMWARE_ROOT", "/app/firmware"))
LOG_DIR = Path(os.getenv("LOG_DIR", "/app/logs"))
DATA_DIR = Path(os.getenv("DATA_DIR", "/app/data"))
core.PATHS_JSON = Path(CONFIG_PATH)
core.TSR_LOCAL_ROOT = Path(os.getenv("TSR_LOCAL_ROOT", str(DATA_DIR / "tsr")))

legacy_max_workers = os.getenv("MAX_WORKERS")
MAX_WORKERS = env_int("MAX_WORKERS", int(legacy_max_workers or "5"))
MAX_LOAD_WORKERS = env_int("MAX_LOAD_WORKERS", 10)
MAX_UPDATE_WORKERS = env_int("MAX_UPDATE_WORKERS", MAX_WORKERS)
MAX_ACTIVE_OPERATIONS = env_int("MAX_ACTIVE_OPERATIONS", MAX_WORKERS)
MAX_FIRMWARE_STAGING = env_int("MAX_FIRMWARE_STAGING", 1)
MAX_REBOOT_MONITORING = env_int("MAX_REBOOT_MONITORING", 20)
MAX_TSR_WORKERS = env_int("MAX_TSR_WORKERS", 3)
MAX_UPDATE_QUEUE_SIZE = env_int("MAX_UPDATE_QUEUE_SIZE", 100)
MAX_TSR_QUEUE_SIZE = env_int("MAX_TSR_QUEUE_SIZE", 50)
MAX_PER_SERVER_TASK = env_int("MAX_PER_SERVER_TASK", 1)
APP_AUTH_ENABLED = env_bool("APP_AUTH_ENABLED", True)
APP_USER = os.getenv("APP_USER", "")
APP_PASSWORD = os.getenv("APP_PASSWORD", "")
if APP_AUTH_ENABLED and not (APP_USER and APP_PASSWORD):
    raise RuntimeError("Missing web authentication configuration.")

core.MAX_WORKERS = MAX_WORKERS

LOG_FILE = Path(os.getenv("LOG_FILE", str(LOG_DIR / "app.log")))
LOG_MAX_BYTES = env_int("APP_LOG_MAX_BYTES", 10 * 1024 * 1024)
LOG_BACKUP_COUNT = env_int("APP_LOG_BACKUP_COUNT", 5)
TASK_HISTORY_ENABLED = env_bool("TASK_HISTORY_ENABLED", True)
TASK_HISTORY_FILE = Path(
    os.getenv("TASK_HISTORY_FILE", str(DATA_DIR / "state" / "history.jsonl"))
)
TASK_HISTORY_MAX_RECORDS = env_int("TASK_HISTORY_MAX_RECORDS", 1000)

core.TSR_LOCAL_ROOT.mkdir(parents=True, exist_ok=True)
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)

file_logger = logging.getLogger("idrac-tools")
file_logger.setLevel(logging.INFO)
file_logger.propagate = False
file_handler = RotatingFileHandler(
    LOG_FILE,
    maxBytes=LOG_MAX_BYTES,
    backupCount=LOG_BACKUP_COUNT,
    encoding="utf-8",
)
file_handler.setFormatter(
    logging.Formatter("%(asctime)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
)
file_logger.handlers.clear()
file_logger.addHandler(file_handler)

state_lock = threading.RLock()
log_lock = threading.Lock()
history_lock = threading.Lock()
active_operation_slots = threading.BoundedSemaphore(MAX_ACTIVE_OPERATIONS)
server_task_guard = threading.Lock()
server_task_locks: dict[str, threading.Lock] = {}
load_executor = ThreadPoolExecutor(
    max_workers=MAX_LOAD_WORKERS,
    thread_name_prefix="load",
)
update_queue: queue.Queue[str] = queue.Queue(maxsize=MAX_UPDATE_QUEUE_SIZE)
tsr_queue: queue.Queue[str] = queue.Queue(maxsize=MAX_TSR_QUEUE_SIZE)
servers: dict[str, dict[str, Any]] = {}
logs: deque[str] = deque(maxlen=3000)
paths_data: dict[str, Any] | None = None


def safe_output(value):
    """Mask configured secrets and discard sensitive response fields at output sinks."""
    if isinstance(value, str):
        if re.search(r'(?i)(?:password|authorization|token|cookie|secret)[\s"\x27]*[:=]', value):
            return "[sensitive response omitted]"
        for secret in sorted((core.OLD_PASSWORD, core.NEW_PASSWORD, APP_PASSWORD), key=len, reverse=True):
            if secret:
                value = value.replace(secret, "[redacted]")
        return value
    if isinstance(value, list):
        return [safe_output(v) for v in value]
    if isinstance(value, dict):
        return {k: safe_output(v) for k, v in value.items()
                if not re.search(r"password|authorization|token|cookie|secret", str(k), re.I)}
    return value


def log(message: str) -> None:
    message = safe_output(str(message))
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {message}"
    with log_lock:
        logs.append(line)
        file_logger.info(message)


def utc_now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def safe_token(value: str) -> str:
    return "".join(ch if ch.isalnum() or ch in "._-" else "_" for ch in str(value))


def make_task_id(task_type: str, ip: str) -> str:
    timestamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")
    return f"{timestamp}_{safe_token(ip)}_{safe_token(task_type)}"


def server_snapshot_for_history(ip: str) -> dict[str, Any]:
    with state_lock:
        item = servers.get(ip) or {}
        server_info = item.get("server_info") or {}
        return {
            "task_id": item.get("task_id"),
            "sn": item.get("sn") or server_info.get("service_tag") or "",
            "model": server_info.get("model") or "",
        }


def short_message(value: Any) -> str:
    text = str(value or "")
    text = text.replace("\r", " ").replace("\n", " ")
    return text[:500]


def record_task_event(
    task_type: str,
    ip: str,
    event: str,
    message: str = "",
    task_id: str | None = None,
    tsr_path: str | None = None,
) -> None:
    if not TASK_HISTORY_ENABLED:
        return

    snapshot = server_snapshot_for_history(ip)
    event_record = {
        "event_id": str(uuid.uuid4()),
        "task_id": task_id or snapshot.get("task_id") or make_task_id(task_type, ip),
        "task_type": task_type,
        "ip": ip,
        "sn": snapshot.get("sn", ""),
        "model": snapshot.get("model", ""),
        "event": event,
        "time": utc_now_iso(),
        "message": short_message(message),
        "tsr_path": tsr_path,
    }

    try:
        with history_lock:
            TASK_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
            with TASK_HISTORY_FILE.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(safe_output(event_record), ensure_ascii=False) + "\n")
    except OSError as exc:
        log(f"[HISTORY] Warning: failed to write task history: {exc}")


def read_history_events(limit: int) -> list[dict[str, Any]]:
    if not TASK_HISTORY_FILE.exists():
        return []

    events = []
    try:
        with TASK_HISTORY_FILE.open("r", encoding="utf-8") as handle:
            lines = handle.readlines()
    except OSError as exc:
        log(f"[HISTORY] Warning: failed to read task history: {exc}")
        return []

    for line_number, line in enumerate(lines[-limit:], start=max(1, len(lines) - limit + 1)):
        line = line.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            log(f"[HISTORY] Warning: skipped invalid JSON line {line_number}.")
            continue
        if isinstance(item, dict):
            events.append(safe_output(item))
    return events


def aggregate_history_tasks(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tasks = {}
    for event in events:
        task_id = event.get("task_id")
        if not task_id:
            continue
        tasks[task_id] = {
            "task_id": task_id,
            "task_type": event.get("task_type"),
            "ip": event.get("ip"),
            "sn": event.get("sn"),
            "model": event.get("model"),
            "latest_status": event.get("event"),
            "time": event.get("time"),
            "message": event.get("message"),
            "tsr_path": event.get("tsr_path"),
        }
    return sorted(tasks.values(), key=lambda item: item.get("time") or "", reverse=True)


def check_auth() -> bool:
    if not APP_AUTH_ENABLED:
        return True
    auth = request.authorization
    if not auth:
        return False
    return hmac.compare_digest(auth.username or "", APP_USER) and hmac.compare_digest(
        auth.password or "",
        APP_PASSWORD,
    )


def auth_required_response() -> Response:
    return Response(
        "Authentication required\n",
        401,
        {"WWW-Authenticate": 'Basic realm="iDrac-Tools"'},
    )


@app.before_request
def require_auth():
    if request.path == "/health":
        return None
    if check_auth():
        return None
    return auth_required_response()


def validate_startup_config() -> None:
    if not core.PATHS_JSON.exists():
        raise RuntimeError(f"paths.json not found: {core.PATHS_JSON}")

    try:
        with core.PATHS_JSON.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"paths.json is not valid JSON: {core.PATHS_JSON}") from exc

    for directory in (core.TSR_LOCAL_ROOT, LOG_FILE.parent):
        test_file = directory / ".write-test"
        try:
            test_file.write_text("ok", encoding="utf-8")
            test_file.unlink()
        except OSError as exc:
            raise RuntimeError(f"Directory is not writable: {directory}") from exc

    if TASK_HISTORY_ENABLED:
        try:
            TASK_HISTORY_FILE.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            log(f"[HISTORY] Warning: failed to create history directory: {exc}")

    weak_passwords = {
        "",
        "admin",
        "change-me",
        "changeme",
        "replace-with-a-long-random-password",
    }
    if APP_AUTH_ENABLED and APP_PASSWORD.strip().lower() in weak_passwords:
        log(
            "[CONFIG] Warning: APP_AUTH_ENABLED=true but APP_PASSWORD is empty "
            "or uses a default placeholder. Set a strong password before production use."
        )

    missing_files = []
    for model, firmware_map in data.items():
        if not isinstance(firmware_map, dict):
            log(f"[CONFIG] Warning: model {model} is not a firmware map.")
            continue
        for component, firmware_path in firmware_map.items():
            path = Path(str(firmware_path))
            if not path.exists():
                missing_files.append(f"{model}.{component}: {firmware_path}")

    if missing_files:
        log("[CONFIG] Warning: some firmware files from paths.json were not found.")
        for item in missing_files:
            log(f"[CONFIG] Missing firmware file: {item}")

    if MAX_PER_SERVER_TASK != 1:
        log(
            "[CONFIG] Warning: MAX_PER_SERVER_TASK is currently enforced as 1 "
            "to prevent concurrent update/TSR on the same server."
        )
    if MAX_FIRMWARE_STAGING != 1:
        log(
            "[CONFIG] Warning: MAX_FIRMWARE_STAGING is documented for deployment "
            "planning, but firmware staging is still serialized by the core "
            "global lock in this version."
        )

    log(
        "[CONFIG] Concurrency: "
        f"APP_HOST={APP_HOST}, "
        f"APP_PORT={APP_PORT}, "
        f"MAX_WORKERS={MAX_WORKERS}, "
        f"MAX_LOAD_WORKERS={MAX_LOAD_WORKERS}, "
        f"MAX_UPDATE_WORKERS={MAX_UPDATE_WORKERS}, "
        f"MAX_ACTIVE_OPERATIONS={MAX_ACTIVE_OPERATIONS}, "
        f"MAX_FIRMWARE_STAGING={MAX_FIRMWARE_STAGING}, "
        f"MAX_REBOOT_MONITORING={MAX_REBOOT_MONITORING}, "
        f"MAX_TSR_WORKERS={MAX_TSR_WORKERS}, "
        f"MAX_UPDATE_QUEUE_SIZE={MAX_UPDATE_QUEUE_SIZE}, "
        f"MAX_TSR_QUEUE_SIZE={MAX_TSR_QUEUE_SIZE}, "
        f"MAX_PER_SERVER_TASK=1"
    )
    log(
        "[CONFIG] Task history: "
        f"TASK_HISTORY_ENABLED={TASK_HISTORY_ENABLED}, "
        f"TASK_HISTORY_FILE={TASK_HISTORY_FILE}, "
        f"TASK_HISTORY_MAX_RECORDS={TASK_HISTORY_MAX_RECORDS}"
    )
    log(
        "[CONFIG] Paths: "
        f"CONFIG_PATH={core.PATHS_JSON}, "
        f"FIRMWARE_ROOT={FIRMWARE_ROOT}, "
        f"LOG_DIR={LOG_DIR}, "
        f"DATA_DIR={DATA_DIR}, "
        f"TSR_LOCAL_ROOT={core.TSR_LOCAL_ROOT}"
    )


validate_startup_config()


def public_server(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "ip": item["ip"],
        "sn": safe_output(item.get("sn", "")),
        "model": safe_output((item.get("server_info") or {}).get("model", "")),
        "power_state": safe_output((item.get("server_info") or {}).get("power_state", "")),
        "status": safe_output(item.get("status", "")),
        "running": bool(item.get("running")),
        "operation": item.get("operation"),
        "queued": bool(item.get("queued")),
        "last_result": safe_output(item.get("last_result")),
        "loaded": bool(item.get("server_info")),
        "firmware_state": item.get("firmware_state", "idle"),
        "tsr_state": item.get("tsr_state", "idle"),
        "row_id": item.get("row_id"),
        "password_state": item.get("password_state", "unknown"),
        "password_ticket": item.get("password_ticket") if APP_AUTH_ENABLED and not _busy(item) else None,
    }


def set_server(ip: str, **updates: Any) -> None:
    with state_lock:
        current = servers.setdefault(
            ip,
            {
                "ip": ip,
                "sn": "",
                "status": "New",
                "running": False,
                "operation": None,
                "queued": False,
                "server_info": None,
                "login_status": None,
                "row_id": uuid.uuid4().hex,
                "last_result": None,
            },
        )
        current.update(updates)
        operation = current.get("operation")
        if operation in ("update", "tsr") and updates.get("running") is False:
            result = updates.get("last_result") or {}
            if operation == "update":
                if result.get("failed") or updates.get("status") != "success":
                    state = "partial" if result.get("completed") else "failed"
                elif not result.get("jobs_created"):
                    state = "no_jobs"
                elif result.get("skipped"):
                    state = "partial"
                elif not result.get("completed"):
                    state = "review"
                else:
                    state = "done"
                current["firmware_state"] = state
            else:
                current["tsr_state"] = "done" if result.get("tsr") else "failed"


def load_one_server(ip: str) -> None:
    set_server(ip, status="Reading server info...", running=True)
    try:
        updater = core.RedfishFirmwareUpdater(ip, log)
        login_status = updater.auto_login()
        server_info = updater.get_server_info()
        sn = server_info.get("service_tag") or server_info.get("serial_number") or "Unknown"
        set_server(
            ip,
            sn=sn,
            status="Ready",
            running=False,
            server_info=server_info,
            login_status=login_status,
            operation=None,
            password_ticket=uuid.uuid4().hex if login_status == "old" else None,
            password_state="verified" if login_status == "new" else "required",
        )
        with state_lock:
            if not _loaded_identity(ip, sn, servers[ip]):
                servers[ip].update(password_state="unverified", password_ticket=None, login_status=None)
        log(f"[{ip}] Ready. SN={sn}")
    except Exception:
        set_server(ip, sn="N/A", status="Load failed", running=False, operation=None,
                   server_info=None, login_status=None, password_state="unverified", password_ticket=None)
        log(f"[{ip}] Failed to read server info.")


def load_servers_background(ips: list[str]) -> None:
    futures = {load_executor.submit(load_one_server, ip): ip for ip in ips}
    for future in as_completed(futures):
        try:
            future.result()
        except Exception as exc:
            ip = futures[future]
            set_server(ip, status=f"Load failed: {exc}", running=False)


def queue_full_response(kind: str):
    label = "Update" if kind == "update" else "TSR"
    return (
        jsonify(
            {
                "ok": False,
                "error": f"{label} queue is full, please wait and retry.",
            }
        ),
        429,
    )


def run_update(ip: str) -> None:
    try:
        with server_task_slot(ip):
            set_server(ip, status="waiting_for_active_slot", queued=False)
            log(f"[{ip}] update task waiting for active operation slot")
            record_task_event(
                "update",
                ip,
                "waiting_for_active_slot",
                "Update task waiting for active operation slot.",
            )
            active_operation_slots.acquire()
            try:
                set_server(ip, status="running", running=True, queued=False)
                log(f"[{ip}] update task started")
                record_task_event("update", ip, "running", "Update task started.")
                _run_update_with_slots(ip)
            finally:
                active_operation_slots.release()
                log(f"[{ip}] update active operation slot released")
    finally:
        with state_lock:
            item = servers.get(ip)
            if item:
                item["operation"] = None
                item["queued"] = False
                item["running"] = False


def update_worker(worker_id: int) -> None:
    while True:
        ip = update_queue.get()
        try:
            run_update(ip)
        except Exception as exc:
            log(f"[{ip}] update worker {worker_id} failed unexpectedly: {exc}")
            set_server(ip, status=f"failed: {exc}", running=False, queued=False)
        finally:
            log(f"[{ip}] update task finished")
            update_queue.task_done()


def run_tsr(ip: str) -> None:
    try:
        with server_task_slot(ip):
            set_server(ip, status="waiting_for_active_slot", queued=False)
            log(f"[{ip}] TSR task waiting for active operation slot")
            record_task_event(
                "tsr",
                ip,
                "waiting_for_active_slot",
                "TSR task waiting for active operation slot.",
            )
            active_operation_slots.acquire()
            try:
                set_server(ip, status="running", running=True, queued=False)
                log(f"[{ip}] TSR task started")
                record_task_event("tsr", ip, "running", "TSR task started.")
                _run_tsr_with_slots(ip)
            finally:
                active_operation_slots.release()
                log(f"[{ip}] TSR active operation slot released")
    finally:
        with state_lock:
            item = servers.get(ip)
            if item:
                item["operation"] = None
                item["queued"] = False
                item["running"] = False


def tsr_worker(worker_id: int) -> None:
    while True:
        ip = tsr_queue.get()
        try:
            run_tsr(ip)
        except Exception as exc:
            log(f"[{ip}] TSR worker {worker_id} failed unexpectedly: {exc}")
            set_server(ip, status=f"failed: {exc}", running=False, queued=False)
        finally:
            log(f"[{ip}] TSR task finished")
            tsr_queue.task_done()


def start_operation_workers() -> None:
    for index in range(MAX_UPDATE_WORKERS):
        threading.Thread(
            target=update_worker,
            args=(index + 1,),
            name=f"update-worker-{index + 1}",
            daemon=True,
        ).start()
    for index in range(MAX_TSR_WORKERS):
        threading.Thread(
            target=tsr_worker,
            args=(index + 1,),
            name=f"tsr-worker-{index + 1}",
            daemon=True,
        ).start()


start_operation_workers()


def _server_task_lock(ip: str) -> threading.Lock:
    with server_task_guard:
        return server_task_locks.setdefault(ip, threading.Lock())


@contextmanager
def server_task_slot(ip: str):
    lock = _server_task_lock(ip)
    log(f"[{ip}] Waiting for per-server task slot...")
    with lock:
        log(f"[{ip}] Per-server task slot acquired.")
        try:
            yield
        finally:
            log(f"[{ip}] Per-server task slot released.")


def _run_update_with_slots(ip: str) -> None:
    global paths_data
    try:
        with state_lock:
            item = servers[ip]
            cached_info = item.get("server_info")
            login_status = item.get("login_status")
        if not cached_info:
            raise RuntimeError("Server information is not loaded.")
        if paths_data is None:
            paths_data = core.load_paths_json()

        result = core.update_one_server_with_cached_info(
            ip=ip,
            paths_data=paths_data,
            log_func=log,
            cached_info=cached_info,
            login_status=login_status,
        )
        status = "success" if not result["failed"] else "failed"
        if not result["jobs_created"]:
            status = "success"
        set_server(ip, status=status, running=False, last_result=result)
        if status == "success":
            record_task_event("update", ip, "success", "Update task completed.")
        else:
            record_task_event(
                "update",
                ip,
                "failed",
                "; ".join(str(item) for item in result.get("failed", [])),
            )
    except Exception as exc:
        log(f"[{ip}] Firmware update error: {exc}")
        set_server(ip, status=f"failed: {exc}", running=False)
        record_task_event("update", ip, "failed", exc)


def _run_tsr_with_slots(ip: str) -> None:
    try:
        with state_lock:
            item = servers[ip]
            service_tag = item.get("sn") or "Unknown"
        set_server(ip, status="running", running=True)
        updater = core.RedfishFirmwareUpdater(ip, log)
        updater.auto_login()
        result = updater.collect_support_assist_report(
            service_tag=service_tag,
            selectors=core.TSR_LOCAL_SELECTORS,
        )
        set_server(
            ip,
            status="success",
            running=False,
            last_result={"tsr": str(result["local_path"])},
        )
        record_task_event(
            "tsr",
            ip,
            "success",
            "TSR task completed.",
            tsr_path=str(result["local_path"]),
        )
    except Exception as exc:
        log(f"[{ip}] TSR collection failed: {exc}")
        set_server(ip, status=f"failed: {exc}", running=False)
        record_task_event("tsr", ip, "failed", exc)


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


@app.get("/")
def index():
    return render_template("index.html", ip_prefix=core.IP_PREFIX)


@app.get("/api/state")
def get_state():
    with state_lock:
        items = [public_server(servers[ip]) for ip in sorted(servers)]
    with log_lock:
        log_items = list(logs)
    queue_summary = {
        "update": update_queue.qsize(),
        "tsr": tsr_queue.qsize(),
    }
    return jsonify(
        {
            "servers": items,
            "logs": log_items,
            "queue": queue_summary,
            "queues": queue_summary,
            "active_operations": {
                "max": MAX_ACTIVE_OPERATIONS,
            },
            "workers": {
                "load": MAX_LOAD_WORKERS,
                "update": MAX_UPDATE_WORKERS,
                "tsr": MAX_TSR_WORKERS,
            },
            "firmware_staging": {
                "configured": MAX_FIRMWARE_STAGING,
                "effective": 1,
                "note": "serialized by core staging lock",
            },
        }
    )


@app.get("/api/history")
def get_history():
    events = read_history_events(TASK_HISTORY_MAX_RECORDS)
    tasks = aggregate_history_tasks(events)
    return jsonify({"ok": True, "events": events, "tasks": tasks})


def _busy(item):
    return bool(item.get("running") or item.get("queued") or item.get("operation"))


def _loaded_identity(ip, sn, item):
    try:
        valid_ip = str(ipaddress.IPv4Address(ip)) == ip and ip == core.IP_PREFIX + ip.split(".")[-1]
    except ValueError:
        return False
    info = item.get("server_info") or {}
    return bool(valid_ip and 1 <= int(ip.split(".")[-1]) <= 254
                and item.get("ip") == ip and item.get("login_status") in ("old", "new")
                and isinstance(sn, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", sn)
                and sn.lower() not in ("unknown", "none", "null", "na")
                and sn == item.get("sn") == (info.get("service_tag") or info.get("serial_number")))


@app.post("/api/password/<ip>")
def api_password(ip: str):
    if (not APP_AUTH_ENABLED or not check_auth()
            or request.headers.get("X-iDRAC-Action") != "change-password"
            or request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin"
            or request.mimetype != "application/json"):
        return jsonify(ok=False, error="需要已认证的同源操作。"), 403
    if not request.content_length or request.content_length > 1024:
        return jsonify(ok=False, error="请求无效。"), 400
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {"sn", "ticket"}:
        return jsonify(ok=False, error="仅允许单台设备确认。"), 400
    sn = data["sn"]
    with state_lock:
        item = servers.get(ip)
        if not item:
            return jsonify(ok=False, error="请先加载该设备。"), 404
        if _busy(item):
            return jsonify(ok=False, error="该设备有进行中或已排队的操作。"), 409
        if not _loaded_identity(ip, sn, item):
            return jsonify(ok=False, error="IP 或 SN 未核实，请重新 Load。"), 409
        if (not item.get("password_ticket") or item.get("password_state") != "required"
                or data["ticket"] != item["password_ticket"]):
            return jsonify(ok=False, error="确认已失效或已处理，请核对当前状态。"), 409
        lock = _server_task_lock(ip)
        if not lock.acquire(blocking=False):
            return jsonify(ok=False, error="该设备正在执行其他操作。"), 409
        item.update(password_ticket=None, password_state="changing", operation="password",
                    running=True, queued=False, status="正在修改并核验 iDRAC 密码", last_result=None)
        login_status = item["login_status"]

    result = "unverified"
    messages = {
        "verified": "目标凭据登录及 SN 已验证，请按现场 SOP 手动修改 BIOS。",
        "failed": "设备拒绝改密，请核对配置及设备状态后重新 Load。",
        "blocked": "未确认唯一的已授权账号，未改密。请现场核对。",
        "unverified": "改密状态待核对。请检查设备后重新 Load，不要直接重试。",
    }
    try:
        # Same workflow lock as firmware, in addition to the web Update/TSR lock.
        with core.SERVER_WORKFLOW_COORDINATOR.slot(ip, lambda _line: None):
            updater = core.RedfishFirmwareUpdater(ip, lambda _line: None)
            result = updater.change_loaded_account_once(sn, login_status)
            if result not in messages:
                result = "unverified"
    except Exception:
        result = "unverified"
    finally:
        with state_lock:
            item.update(password_state=result, login_status="new" if result == "verified" else None,
                        operation=None, running=False, queued=False, status=messages[result])
            lock.release()
    log(f"[{ip}] Explicit iDRAC password action: {result}.")
    if result == "verified":
        return jsonify(ok=True, state=result, message=messages[result])
    return jsonify(ok=False, state=result, error=messages[result]), 409


@app.post("/api/load")
def api_load():
    global paths_data
    payload = request.get_json(silent=True) or {}
    raw = str(payload.get("octets", "")).strip()
    try:
        last_octets = core.parse_last_octets(raw)
        ips = core.build_ips(last_octets)
        paths_data = core.load_paths_json()
    except Exception as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400

    with state_lock:
        if any(_busy(servers.get(ip, {})) for ip in ips):
            return jsonify(ok=False, error="选中设备有操作进行中，暂不能重新 Load。"), 409
        # Loading another row must never clear the busy marker of an active device.
        for previous in list(servers):
            if not _busy(servers[previous]):
                del servers[previous]
        for ip in ips:
            set_server(ip, status="Queued for loading", operation="load", running=True)
    threading.Thread(target=load_servers_background, args=(ips,), daemon=True).start()
    return jsonify({"ok": True, "ips": ips})


@app.post("/api/update/<path:ip>")
def api_update(ip: str):
    with state_lock:
        item = servers.get(ip)
        if not item:
            return jsonify({"ok": False, "error": "Unknown server"}), 404
        expected = request.headers.get("X-Device-Row")
        if expected is not None and expected != item.get("row_id"):
            return jsonify(ok=False, error="设备已重新加载，请重新核对 IP 和 SN。"), 409
        if item.get("running") or item.get("queued") or item.get("operation"):
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "An operation is already running or queued for this server.",
                    }
                ),
                409,
            )
        if not item.get("server_info"):
            return jsonify({"ok": False, "error": "Load server information first"}), 400
        if item.get("login_status") != "new" or item.get("password_state") != "verified":
            return jsonify(ok=False, error="请先单独修改并验证 iDRAC 密码，再按现场 SOP 手动修改 BIOS。"), 409
        task_id = make_task_id("update", ip)
        try:
            update_queue.put_nowait(ip)
        except queue.Full:
            return queue_full_response("update")
        item["running"] = True
        item["queued"] = True
        item["operation"] = "update"
        item["task_id"] = task_id
        item["status"] = "queued"
    log(f"[{ip}] update task queued")
    record_task_event("update", ip, "queued", "Update task queued.", task_id=task_id)
    return (
        jsonify({"ok": True, "status": "queued", "message": "Update task queued."}),
        202,
    )


@app.post("/api/tsr/<path:ip>")
def api_tsr(ip: str):
    with state_lock:
        item = servers.get(ip)
        if not item:
            return jsonify({"ok": False, "error": "Unknown server"}), 404
        expected = request.headers.get("X-Device-Row")
        if expected is not None and expected != item.get("row_id"):
            return jsonify(ok=False, error="设备已重新加载，请重新核对 IP 和 SN。"), 409
        if item.get("running") or item.get("queued") or item.get("operation"):
            return (
                jsonify(
                    {
                        "ok": False,
                        "error": "An operation is already running or queued for this server.",
                    }
                ),
                409,
            )
        if not item.get("server_info"):
            return jsonify({"ok": False, "error": "Load server information first"}), 400
        task_id = make_task_id("tsr", ip)
        try:
            tsr_queue.put_nowait(ip)
        except queue.Full:
            return queue_full_response("tsr")
        item["running"] = True
        item["queued"] = True
        item["operation"] = "tsr"
        item["task_id"] = task_id
        item["status"] = "queued"
    log(f"[{ip}] TSR task queued")
    record_task_event("tsr", ip, "queued", "TSR task queued.", task_id=task_id)
    return (
        jsonify({"ok": True, "status": "queued", "message": "TSR task queued."}),
        202,
    )


@app.post("/api/logs/clear")
def clear_logs():
    with log_lock:
        logs.clear()
    return jsonify({"ok": True})
