#!/usr/bin/env python3
"""Browser-based UI for the Dell iDRAC firmware/TSR tool on QNAP."""

from __future__ import annotations

import os
import threading
from collections import deque
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path
from typing import Any

from flask import Flask, jsonify, render_template_string, request

import firmware_core as core


# -----------------------------------------------------------------------------
# Container configuration
# -----------------------------------------------------------------------------
core.IP_PREFIX = os.getenv("IP_PREFIX", "192.168.5.")
core.USERNAME = os.getenv("IDRAC_USERNAME", "root")
core.OLD_PASSWORD = os.getenv("IDRAC_OLD_PASSWORD", "calvin")
core.NEW_PASSWORD = os.getenv("IDRAC_NEW_PASSWORD", "calvin1")
core.PATHS_JSON = Path(os.getenv("PATHS_JSON", "/app/config/paths.json"))
core.TSR_LOCAL_ROOT = Path(os.getenv("TSR_LOCAL_ROOT", "/data/tsr"))
core.MAX_WORKERS = int(os.getenv("MAX_WORKERS", "3"))

LOG_FILE = Path(os.getenv("LOG_FILE", "/data/logs/app.log"))

core.TSR_LOCAL_ROOT.mkdir(parents=True, exist_ok=True)
LOG_FILE.parent.mkdir(parents=True, exist_ok=True)

app = Flask(__name__)

state_lock = threading.RLock()
log_lock = threading.Lock()
operation_slots = threading.BoundedSemaphore(max(1, core.MAX_WORKERS))
servers: dict[str, dict[str, Any]] = {}
logs: deque[str] = deque(maxlen=3000)
paths_data: dict[str, Any] | None = None


def log(message: str) -> None:
    line = f"{datetime.now().strftime('%Y-%m-%d %H:%M:%S')} {message}"
    with log_lock:
        logs.append(line)
        with LOG_FILE.open("a", encoding="utf-8") as handle:
            handle.write(line + "\n")




def public_server(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "ip": item["ip"],
        "sn": item.get("sn", ""),
        "model": (item.get("server_info") or {}).get("model", ""),
        "status": item.get("status", ""),
        "running": bool(item.get("running")),
        "last_result": item.get("last_result"),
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
                "server_info": None,
                "login_status": None,
                "last_result": None,
            },
        )
        current.update(updates)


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
        )
        log(f"[{ip}] Ready. SN={sn}")
    except Exception as exc:
        set_server(ip, sn="N/A", status=f"Load failed: {exc}", running=False)
        log(f"[{ip}] Failed to read server info: {exc}")


def load_servers_background(ips: list[str]) -> None:
    with ThreadPoolExecutor(max_workers=core.MAX_WORKERS) as executor:
        futures = {executor.submit(load_one_server, ip): ip for ip in ips}
        for future in as_completed(futures):
            try:
                future.result()
            except Exception as exc:
                ip = futures[future]
                set_server(ip, status=f"Load failed: {exc}", running=False)


def run_update(ip: str) -> None:
    global paths_data
    with operation_slots:
        try:
            with state_lock:
                item = servers[ip]
                cached_info = item.get("server_info")
                login_status = item.get("login_status")
            if not cached_info:
                raise RuntimeError("Server information is not loaded.")
            if paths_data is None:
                paths_data = core.load_paths_json()

            set_server(ip, status="Firmware update running...", running=True)
            result = core.update_one_server_with_cached_info(
                ip=ip,
                paths_data=paths_data,
                log_func=log,
                cached_info=cached_info,
                login_status=login_status,
            )
            status = "Update completed with failures" if result["failed"] else "Update success"
            if not result["jobs_created"]:
                status = "No update job created"
            set_server(ip, status=status, running=False, last_result=result)
        except Exception as exc:
            log(f"[{ip}] Firmware update error: {exc}")
            set_server(ip, status=f"Update failed: {exc}", running=False)


def run_tsr(ip: str) -> None:
    with operation_slots:
        try:
            with state_lock:
                item = servers[ip]
                service_tag = item.get("sn") or "Unknown"
            set_server(ip, status="Collecting TSR...", running=True)
            updater = core.RedfishFirmwareUpdater(ip, log)
            updater.auto_login()
            result = updater.collect_support_assist_report(
                service_tag=service_tag,
                selectors=core.TSR_LOCAL_SELECTORS,
            )
            set_server(
                ip,
                status=f"TSR saved: {result['local_path']}",
                running=False,
                last_result={"tsr": str(result["local_path"])},
            )
        except Exception as exc:
            log(f"[{ip}] TSR collection failed: {exc}")
            set_server(ip, status=f"TSR failed: {exc}", running=False)


@app.get("/health")
def health():
    return jsonify({"status": "ok"})


@app.get("/")
def index():
    return render_template_string(INDEX_HTML, ip_prefix=core.IP_PREFIX)


@app.get("/api/state")
def get_state():
    with state_lock:
        items = [public_server(servers[ip]) for ip in sorted(servers)]
    with log_lock:
        log_items = list(logs)
    return jsonify({"servers": items, "logs": log_items})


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
        servers.clear()
        for ip in ips:
            set_server(ip, status="Queued for loading")
    threading.Thread(target=load_servers_background, args=(ips,), daemon=True).start()
    return jsonify({"ok": True, "ips": ips})


@app.post("/api/update/<path:ip>")
def api_update(ip: str):
    with state_lock:
        item = servers.get(ip)
        if not item:
            return jsonify({"ok": False, "error": "Unknown server"}), 404
        if item.get("running"):
            return jsonify({"ok": False, "error": "An operation is already running"}), 409
        if not item.get("server_info"):
            return jsonify({"ok": False, "error": "Load server information first"}), 400
        item["running"] = True
        item["status"] = "Firmware update queued..."
    threading.Thread(target=run_update, args=(ip,), daemon=True).start()
    return jsonify({"ok": True})


@app.post("/api/tsr/<path:ip>")
def api_tsr(ip: str):
    with state_lock:
        item = servers.get(ip)
        if not item:
            return jsonify({"ok": False, "error": "Unknown server"}), 404
        if item.get("running"):
            return jsonify({"ok": False, "error": "An operation is already running"}), 409
        if not item.get("server_info"):
            return jsonify({"ok": False, "error": "Load server information first"}), 400
        item["running"] = True
        item["status"] = "TSR collection queued..."
    threading.Thread(target=run_tsr, args=(ip,), daemon=True).start()
    return jsonify({"ok": True})


@app.post("/api/logs/clear")
def clear_logs():
    with log_lock:
        logs.clear()
    return jsonify({"ok": True})


INDEX_HTML = r"""
<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Dell iDRAC Firmware Tool</title>
  <style>
    body { font-family: Arial, sans-serif; margin: 24px; background:#f5f6f8; color:#222; }
    .panel { background:white; border-radius:10px; padding:16px; margin-bottom:16px; box-shadow:0 1px 4px #bbb; }
    input { padding:9px; width:280px; }
    button { padding:8px 12px; margin:2px; cursor:pointer; }
    button:disabled { cursor:not-allowed; opacity:.55; }
    table { width:100%; border-collapse:collapse; }
    th,td { border-bottom:1px solid #ddd; padding:9px; text-align:left; vertical-align:top; }
    th { background:#f0f2f5; }
    pre { height:360px; overflow:auto; background:#111; color:#eee; padding:12px; white-space:pre-wrap; }
    .small { color:#666; font-size:13px; }
  </style>
</head>
<body>
  <div class="panel">
    <h2>Dell iDRAC Firmware Update Tool</h2>
    <div>
      <label>iDRAC IP 最后一段：</label>
      <input id="octets" value="8" placeholder="8 或 8,9 或 8-12">
      <button onclick="loadServers()">加载服务器</button>
    </div>
    <p class="small">固定网段：{{ ip_prefix }}x。更新会重启服务器，请确认业务已停止。</p>
  </div>

  <div class="panel">
    <table>
      <thead><tr><th>IP</th><th>SN</th><th>Model</th><th>Status</th><th>Action</th></tr></thead>
      <tbody id="rows"><tr><td colspan="5">尚未加载服务器</td></tr></tbody>
    </table>
  </div>

  <div class="panel">
    <button onclick="clearLogs()">清空页面日志</button>
    <pre id="logs"></pre>
  </div>

<script>
async function api(path, options={}) {
  const response = await fetch(path, options);
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}

async function loadServers() {
  try {
    await api('/api/load', {
      method:'POST', headers:{'Content-Type':'application/json'},
      body:JSON.stringify({octets:document.getElementById('octets').value})
    });
  } catch (e) { alert(e.message); }
}

async function startUpdate(ip) {
  if (!confirm(`确认开始 ${ip} 的固件更新？\n服务器可能会重启。`)) return;
  try { await api(`/api/update/${encodeURIComponent(ip)}`, {method:'POST'}); }
  catch (e) { alert(e.message); }
}

async function startTsr(ip) {
  try { await api(`/api/tsr/${encodeURIComponent(ip)}`, {method:'POST'}); }
  catch (e) { alert(e.message); }
}

async function clearLogs() {
  try { await api('/api/logs/clear', {method:'POST'}); }
  catch (e) { alert(e.message); }
}

function esc(value) {
  return String(value ?? '').replace(/[&<>'"]/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[c]));
}

async function refresh() {
  try {
    const data = await api('/api/state');
    const rows = document.getElementById('rows');
    if (!data.servers.length) {
      rows.innerHTML = '<tr><td colspan="5">尚未加载服务器</td></tr>';
    } else {
      rows.innerHTML = data.servers.map(s => `
        <tr>
          <td>${esc(s.ip)}</td><td>${esc(s.sn)}</td><td>${esc(s.model)}</td>
          <td>${esc(s.status)}</td>
          <td>
            <button ${s.running ? 'disabled' : ''} onclick="startUpdate('${esc(s.ip)}')">开始更新</button>
            <button ${s.running ? 'disabled' : ''} onclick="startTsr('${esc(s.ip)}')">获取 TSR</button>
          </td>
        </tr>`).join('');
    }
    const logBox = document.getElementById('logs');
    const atBottom = logBox.scrollTop + logBox.clientHeight >= logBox.scrollHeight - 30;
    logBox.textContent = data.logs.join('\n');
    if (atBottom) logBox.scrollTop = logBox.scrollHeight;
  } catch (e) {
    console.error(e);
  }
}
setInterval(refresh, 2000);
refresh();
</script>
</body>
</html>
"""
