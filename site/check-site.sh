#!/bin/sh
# Only a separate protected site file. No Docker, sourcing, eval or network.
set +x
set -eu
LC_ALL=C
export LC_ALL
fail() { printf '%s\n' "$1" >&2; exit 1; }
[ "$#" = 1 ] || fail "Usage: sh check-site.sh /absolute/private/site.env"
site=$1
case "$site" in /*) ;; *) fail "Absolute settings path required";; esac
[ -f "$site" ] && [ ! -L "$site" ] && [ -r "$site" ] || fail "Unsafe or missing settings file"
[ "$(ls -ld "$site" | cut -c 1-10)" = "-rw-------" ] || fail "Expected private mode 0600"
[ "$(cd -P "$(dirname "$site")" && pwd -P)" = "$(dirname "$site")" ] || fail "Noncanonical site directory"
awk '
BEGIN {
  for (key in ENVIRON) if (key ~ /^Q_/ || key ~ /^COMPOSE_/) bad()
  count=split("CONFIG FIRMWARE LOGS DATA TSR STATE CA_FILE MAP_NAME LOG_NAME HISTORY_NAME TSR_TARGET STATE_TARGET HISTORY_ENABLED MANAGEMENT_NETWORK BIND_IP IP_PREFIX APP_USER APP_PASSWORD IDRAC_USERNAME IDRAC_OLD_PASSWORD IDRAC_NEW_PASSWORD MAX_WORKERS MAX_LOAD_WORKERS MAX_UPDATE_WORKERS MAX_ACTIVE_OPERATIONS MAX_FIRMWARE_STAGING MAX_REBOOT_MONITORING MAX_TSR_WORKERS MAX_UPDATE_QUEUE_SIZE MAX_TSR_QUEUE_SIZE MAX_PER_SERVER_TASK APP_LOG_MAX_BYTES APP_LOG_BACKUP_COUNT TASK_HISTORY_MAX_RECORDS", keys)
  for(i=1;i<=count;i++) allowed["Q_" keys[i]]=i
}
function bad() {failed=1; exit 1}
/^#/ || /^$/ {next}
{
 n=index($0,"="); if (!n || $0 ~ /[[:cntrl:]]/) bad()
 key=substr($0,1,n-1); value=substr($0,n+1)
 if (!(key in allowed) || seen[key]++ || length(value)==0) bad()
 idx=allowed[key]
 if (idx<=7) {
   if (value !~ /^\/[A-Za-z0-9_.\/-]+$/ || value ~ /\/\/|\/\.\.?\/|\/\.\.?$|\/$/ || tolower(value) ~ /idrac[-_]list|archive[-_]worker|docker\.sock/) bad()
 } else if (idx<=10) {
   if (value !~ /^[A-Za-z0-9_-][A-Za-z0-9_.-]*$/) bad()
 } else if(idx<=12) {
   if(value !~ /^\/app\/(data\/)?[A-Za-z0-9_-]+$/ || value ~ /^\/app\/(config|firmware|templates|static|logs|data)$/) bad()
 } else if(idx==13) {
   if (value!="true" && value!="false") bad()
 } else if(idx==14) {
   if (value !~ /^[A-Za-z0-9][A-Za-z0-9_.-]*$/ || value ~ /^(host|none|bridge)$/ || tolower(value) ~ /idrac[-_]list|archive/) bad()
 } else if(idx<=16) {
   if (idx==15 && (value=="0.0.0.0" || value !~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/)) bad()
   if (idx==16 && value !~ /^[0-9]+\.[0-9]+\.[0-9]+\.$/) bad()
   split(value,a,/[.]/); for(j=1;j<=(idx==15?4:3);j++) if (a[j]+0>255 || a[j] ~ /^0[0-9]/) bad()
 } else if (idx<=21) {
   q=sprintf("%c",39)
   if(substr(value,1,1)!=q || substr(value,length(value),1)!=q || length(value)<3) bad()
   inner=substr(value,2,length(value)-2)
   if(index(inner,q) || index(inner,"\\") || inner ~ /^ +$/) bad()
 } else if (value !~ /^[1-9][0-9]*$/) bad()
 if ((key=="Q_MAX_FIRMWARE_STAGING" || key=="Q_MAX_PER_SERVER_TASK") && value!="1") bad()
}
END {if (failed) exit 1; for (i=1;i<=count;i++) if(seen["Q_" keys[i]]!=1) exit 1}
' "$site" || fail "Missing, conflicting, duplicate or unsupported setting. Review privately."
get_path() { awk -v key="Q_$1" 'index($0,key "=")==1 { print substr($0,length(key)+2) }' "$site"; }
independent() {
  case "$1/" in "$2/"*) fail "Overlapping mounts";; esac
  case "$2/" in "$1/"*) fail "Overlapping mounts";; esac
}
for key in CONFIG FIRMWARE LOGS DATA TSR STATE; do
  dir=$(get_path "$key")
  [ -d "$dir" ] && [ -x "$dir" ] && [ "$(cd -P "$dir" && pwd -P)" = "$dir" ] || fail "Unsafe, absent or inaccessible directory ($key)"
  independent "$dir" "$site"
done
cfg=$(get_path CONFIG)
fw=$(get_path FIRMWARE)
logs=$(get_path LOGS)
data=$(get_path DATA)
tsr=$(get_path TSR)
state=$(get_path STATE)
tt=$(get_path TSR_TARGET)
st=$(get_path STATE_TARGET)
ca=$(get_path CA_FILE)
[ -f "$ca" ] && [ -r "$ca" ] && [ -s "$ca" ] && [ ! -L "$ca" ] || fail "CA file missing"
independent "$ca" "$site"
[ "$(cd -P "$(dirname "$ca")" && pwd -P)" = "$(dirname "$ca")" ] || fail "CA path not canonical"
map="$cfg/$(get_path MAP_NAME)"
[ -f "$map" ] && [ -s "$map" ] && [ -r "$map" ] && [ ! -L "$map" ] || fail "Check paths map"
independent "$cfg" "$fw"
independent "$logs" "$data"
independent "$tsr" "$state"
independent "$tt" "$st"
for d in "$logs" "$data" "$tsr" "$state"; do
  independent "$d" "$cfg"
  independent "$d" "$fw"
  independent "$d" "$ca"
done
for d in "$tsr" "$state"; do independent "$logs" "$d"; done
for p in "$logs/.write-test" "$tsr/.write-test"; do
  [ ! -e "$p" ] && [ ! -L "$p" ] || fail "Reserved startup probe name occupied. Stop."
done
for p in "$logs/$(get_path LOG_NAME)" "$state/$(get_path HISTORY_NAME)"; do
  [ ! -L "$p" ] && { [ ! -e "$p" ] || [ -f "$p" ]; } || fail "Unsafe file target"
done
split_mount() {
  case "$2" in
    /app/data/*)
      child="$data/$(basename "$2")"
      [ ! -L "$child" ] || fail "Symlink at nested mount point"
      if [ "$1" = "$child" ]; then return 0; fi
      [ -d "$child" ] || fail "Missing nested mount point"
      ;;
  esac
  independent "$1" "$data"
  return 1
}
s1=0; s2=0
split_mount "$tsr" "$tt" || s1=1
split_mount "$state" "$st" || s2=1
case "$s1$s2" in
  00) echo compose.yaml;;
  10) echo compose.tsr.yaml;;
  01) echo compose.state.yaml;;
  11) echo compose.split.yaml;;
esac
