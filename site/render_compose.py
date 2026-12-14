"""Create four independent Compose files and a blank template, offline."""
import sys
from pathlib import Path

PROJECT = "qnap-workbench-8086-v101"
SERVICE = "tools-web-v101"
CONTAINER = "qnap-tools-8086-v101"
IMAGE = "idrac-tools-workbench:1.0.0"
TUNING = {
    "MAX_WORKERS":5, "MAX_LOAD_WORKERS":10, "MAX_UPDATE_WORKERS":5,
    "MAX_ACTIVE_OPERATIONS":5, "MAX_FIRMWARE_STAGING":1, "MAX_REBOOT_MONITORING":20,
    "MAX_TSR_WORKERS":3, "MAX_UPDATE_QUEUE_SIZE":100, "MAX_TSR_QUEUE_SIZE":50,
    "MAX_PER_SERVER_TASK":1, "APP_LOG_MAX_BYTES":10485760, "APP_LOG_BACKUP_COUNT":5,
    "TASK_HISTORY_MAX_RECORDS":1000
}
AUTH = ("APP_USER","APP_PASSWORD","IDRAC_USERNAME","IDRAC_OLD_PASSWORD","IDRAC_NEW_PASSWORD")
PROFILES = {"compose.yaml":(), "compose.tsr.yaml":("TSR",),
            "compose.state.yaml":("STATE",), "compose.split.yaml":("TSR","STATE")}


def ref(name):
    return "$" + "{Q_" + name + ":?required}"


def render(split):
    env = {"APP_HOST":"0.0.0.0", "APP_PORT":"8086", "APP_AUTH_ENABLED":"true",
           "IP_PREFIX":ref("IP_PREFIX"), "REQUESTS_CA_BUNDLE":"/run/idrac-ca.pem",
           "CONFIG_PATH":"/app/config/"+ref("MAP_NAME"), "PATHS_JSON":"/app/config/"+ref("MAP_NAME"),
           "FIRMWARE_ROOT":"/app/firmware", "LOG_DIR":"/app/logs", "DATA_DIR":"/app/data",
           "LOG_FILE":"/app/logs/"+ref("LOG_NAME"), "TSR_LOCAL_ROOT":ref("TSR_TARGET"),
           "TASK_HISTORY_ENABLED":ref("HISTORY_ENABLED"),
           "TASK_HISTORY_FILE":ref("STATE_TARGET")+"/"+ref("HISTORY_NAME")}
    env.update({k:ref(k) for k in (*AUTH,*TUNING)})
    s = f"""name: {PROJECT}
services:
  {SERVICE}:
    image: {IMAGE}
    pull_policy: never
    platform: linux/amd64
    container_name: {CONTAINER}
    restart: "no"
    security_opt:
      - no-new-privileges:true
    ports:
      - "{ref('BIND_IP')}:8086:8086/tcp"
    networks:
      - management
    environment:
"""
    for k,v in env.items():
        s += f'      {k}: "{v}"\n'
    s += "    volumes:\n"
    mounts = [("CONFIG","/app/config",True),("FIRMWARE","/app/firmware",True),
              ("CA_FILE","/run/idrac-ca.pem",True),("LOGS","/app/logs",False),
              ("DATA","/app/data",False)] + [(k,ref(k+"_TARGET"),False) for k in split]
    for name,target,ro in mounts:
        s += f"""      - type: bind
        source: "{ref(name)}"
        target: "{target}"
        read_only: {str(ro).lower()}
        bind:
          create_host_path: false
"""
    s += f"""networks:
  management:
    external: true
    name: "{ref('MANAGEMENT_NETWORK')}"
"""
    return s


def template():
    lines = ["# QNAP 8086 1.0.1 | Private NEW file outside mounts, mode 0600. See SITE.md",
             "# Verify existing canonical host locations. Do not source or print."]
    lines += ["Q_"+k+"=" for k in ("CONFIG","FIRMWARE","CA_FILE","LOGS","DATA","TSR","STATE")]
    lines += ["# Original container paths and approved operational settings",
              "Q_TSR_TARGET=", "Q_STATE_TARGET=", "Q_MAP_NAME=", "Q_LOG_NAME=",
              "Q_HISTORY_NAME=", "Q_HISTORY_ENABLED=", "Q_MANAGEMENT_NETWORK=", "Q_BIND_IP=",
              "Q_IP_PREFIX=", "# Required single-quoted values"]
    lines += ["Q_"+k+"=''" for k in AUTH]
    lines += ["# Verify all original limits. Serialized limits remain 1."]
    lines += ["Q_"+k+"="+str(v) for k,v in TUNING.items()]
    return "\n".join(lines)+"\n"


def generate(folder):
    folder.mkdir(mode=0o700, exist_ok=False)
    for name,split in PROFILES.items():
        (folder/name).write_text(render(split))
    (folder/"site.env.example").write_text(template())


if __name__ == "__main__":
    generate(Path(sys.argv[1]))
