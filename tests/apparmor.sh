#!/bin/bash
# Runs the image under the app's AppArmor profile, as Home Assistant OS does,
# against stand-ins for the Supervisor, Home Assistant, R2 and the MQTT broker
# (tests/apparmor_standin.py, in a container of the same image, unconfined),
# and checks what the profile has to allow:
#
# - the image starts through its own init (s6-overlay), and the archive runs
#   under the profile in enforce mode, as user r2archive, owning /data;
# - it archives: a log entry and a snapshot with a camera picture reach R2
#   (over TLS), the MQTT entities appear and say online;
# - its page answers through the ingress address and reads a file from R2
#   into its cache in /data;
# - a regular stop says offline;
# - the kernel logged no DENIED line for the profile meanwhile.
#
# The counter-check: a copy of the profile without the rule for /data, loaded
# under a name of its own and removed again, must stop the app and log a
# DENIED line; so the check above would see a missing right.
#
# Nothing real: made-up token, account, keys and entities; R2's host name
# leads to the stand-in, which shows a certificate of a throwaway CA, mounted
# over the image's CA bundle (the same file the app reads in operation).
#
# Needs Docker and, for the profile, a kernel with AppArmor, apparmor_parser
# and sudo (CI's runners). Without AppArmor (e.g. Docker Desktop) the same
# run goes without the profile and says so.
#
# Usage: tests/apparmor.sh <image>
set -euo pipefail
image=$1
root=$(cd "$(dirname "$0")/.." && pwd)
profile=r2_alarm_archive
cut=r2_alarm_archive_cut
account=0123456789abcdef0123456789abcdef
r2_host="${account}.r2.cloudflarestorage.com"
work=$(mktemp -d)
network="r2-apparmor-$$"

if [[ "$(cat /sys/module/apparmor/parameters/enabled 2> /dev/null)" == Y ]] && command -v apparmor_parser > /dev/null; then
    apparmor=true
else
    apparmor=false
    echo "--- no AppArmor in this kernel: the run goes without the profile, no counter-check"
fi

fail() {
    echo "FAILED: $*"
    exit 1
}
denied() { # denied <profile>: the kernel's DENIED lines for exactly this profile
    sudo dmesg | grep 'apparmor="DENIED"' | grep -F "profile=\"$1\"" || true
}
seen() { # seen <python expression on the dict s>: what the stand-ins saw
    python3 -c "import json, sys; s = json.load(open(sys.argv[1])); print($1)" "${work}/out/seen.json" 2> /dev/null
}
wait_for() { # wait_for <seconds> <what> <python condition on s>
    local seconds=$1 what=$2 condition=$3
    for _ in $(seq 1 "${seconds}"); do
        [[ "$(seen "bool(${condition})")" == True ]] && { echo "ok: ${what}"; return 0; }
        sleep 1
    done
    fail "${what}: not within ${seconds} s"
}

containers=()
volumes=()
cleanup() {
    if [[ -n "${KEEP:-}" ]]; then
        echo "--- kept: ${containers[*]-} ${network} ${work}"
        return
    fi
    for c in ${containers[@]+"${containers[@]}"}; do
        echo "--- log of ${c}"
        docker logs "${c}" 2>&1 | tail -n 25
        docker rm -f "${c}" > /dev/null 2>&1 || true
    done
    docker network rm "${network}" > /dev/null 2>&1 || true
    if ${apparmor}; then
        sudo apparmor_parser -R "${work}/cut.txt" > /dev/null 2>&1 || true
    fi
    for v in ${volumes[@]+"${volumes[@]}"}; do
        docker volume rm "${v}" > /dev/null 2>&1 || true
    done
    rm -rf "${work}"
}
trap cleanup EXIT

echo "--- a throwaway CA and the stand-in's certificate for ${r2_host}"
cat > "${work}/ca.cnf" << EOF
[req]
distinguished_name = dn
[dn]
[ca]
basicConstraints = critical, CA:TRUE
keyUsage = critical, keyCertSign
subjectKeyIdentifier = hash
[leaf]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = DNS:${r2_host}
authorityKeyIdentifier = keyid
subjectKeyIdentifier = hash
EOF
openssl req -x509 -newkey rsa:2048 -nodes -days 2 -subj "/CN=AppArmor test CA" -config "${work}/ca.cnf" \
    -extensions ca -keyout "${work}/ca.key" -out "${work}/ca.pem" 2> /dev/null
openssl req -newkey rsa:2048 -nodes -subj "/CN=${r2_host}" -config "${work}/ca.cnf" \
    -keyout "${work}/r2.key" -out "${work}/r2.csr" 2> /dev/null
openssl x509 -req -in "${work}/r2.csr" -CA "${work}/ca.pem" -CAkey "${work}/ca.key" -CAcreateserial -days 2 \
    -extfile "${work}/ca.cnf" -extensions leaf -out "${work}/r2.pem" 2> /dev/null
chmod 644 "${work}/r2.key"

folders() { # folders <name>: volumes <name>-data with the app's options, as the Supervisor writes them, and <name>-config
    docker volume create "$1-data" > /dev/null
    docker volume create "$1-config" > /dev/null
    volumes+=("$1-data" "$1-config")
    docker run --rm -i -v "$1-data:/data" --entrypoint sh "${image}" -c 'cat > /data/options.json' << EOF
{"account_id": "${account}", "bucket": "alarm-archive", "jurisdiction": "default",
 "access_key_id": "AKID-TEST", "secret_access_key": "made-up-secret", "api_token": "",
 "free_tier_guard": false, "log_entity": "input_boolean.alarm_log", "alarm_panel": "alarm_control_panel.home",
 "snapshot_states": ["triggered", "disarmed"], "snapshot_entities": ["binary_sensor.front_door"],
 "snapshot_all_entities": false, "cameras": ["camera.front"], "camera_states": ["triggered"],
 "camera_pictures": 1, "camera_interval": 10, "r2_check_interval": 15,
 "discovery_prefix": "homeassistant", "log_level": "info"}
EOF
}
start_app() { # start_app <name> <profile or ""> <volumes' name>: the image as the Supervisor starts it
    local security=()
    [[ -n "$2" ]] && security=(--security-opt "apparmor=$2")
    docker run -d --name "$1" --network "${network}" --hostname abc123-r2-alarm-archive \
        ${security[@]+"${security[@]}"} -e SUPERVISOR_TOKEN=test-supervisor-token \
        -v "$3-data:/data" -v "$3-config:/config" -v "${work}/ca.pem:/etc/ssl/certs/ca-certificates.crt:ro" \
        -p 127.0.0.1::8099 "${image}" > /dev/null
    containers+=("$1")
}

echo "--- a network with the Supervisor's address as gateway, and the stand-ins"
# One such network at a time on a machine: wait a little for another check to end
for _ in $(seq 1 60); do
    docker network create --subnet 172.30.32.0/23 --gateway 172.30.32.2 "${network}" > /dev/null 2>&1 && break
    sleep 2
done
docker network inspect "${network}" > /dev/null 2>&1 || fail "no network with the Supervisor's address (another check running?)"
mkdir -p "${work}/out"
standin="r2-standin-$$"
docker run -d --name "${standin}" --network "${network}" --network-alias supervisor --network-alias "${r2_host}" \
    -v "${root}/tests:/tests:ro" -v "${work}:/work" --entrypoint python3 "${image}" \
    /tests/apparmor_standin.py /work/out /work/r2.pem /work/r2.key > /dev/null
containers+=("${standin}")
wait_for 20 "the stand-ins answer" '"r2" in s'

app="r2-apparmor-app-$$"
folders "${app}"
if ${apparmor}; then
    sudo apparmor_parser -r -W "${root}/r2_alarm_archive/apparmor.txt"
    before=$(denied "${profile}" | wc -l)
    start_app "${app}" "${profile}" "${app}"
else
    start_app "${app}" "" "${app}"
fi

echo "--- it archives"
wait_for 60 "a log entry reached R2" 'any(k.startswith("protokoll/") for k in s["objects"])'
wait_for 60 "the snapshot of the alarm reached R2, with its picture" \
    'all(any(k.startswith("snapshots/") and k.endswith(n) for k in s["objects"]) for n in ("/meta.json", "/zustand.json.gz", "/kamera_front.jpg"))'
wait_for 30 "the MQTT entities appear and say online" \
    's["mqtt"].get("r2_alarm_archive/availability") == "online" and "homeassistant/device/r2_alarm_archive/config" in s["mqtt"] and "r2_alarm_archive/archiving" in s["mqtt"]'
[[ "$(seen 's["camera"]')" == "['camera.front']" ]] || fail "camera pictures asked: $(seen 's["camera"]')"

echo "--- the archive's process"
docker exec -i "${app}" sh -s "${apparmor}" << 'INSIDE'
set -eu
fail() { echo "FAILED: $*"; exit 1; }
service=""
for pid in /proc/[0-9]*; do
    if tr '\0' ' ' < "${pid}/cmdline" 2> /dev/null | grep -q -- "-m r2_archive"; then
        service=${pid#/proc/}
    fi
done
[ -n "${service}" ] || fail "the archive does not run"
if [ "$1" = true ]; then
    current=$(tr -d '\0' < "/proc/${service}/attr/current")
    [ "${current}" = "r2_alarm_archive (enforce)" ] || fail "the archive runs as ${current}"
    echo "ok: the archive runs as ${current}"
    init=$(tr -d '\0' < /proc/1/attr/current)
    [ "${init}" = "r2_alarm_archive (enforce)" ] || fail "init runs as ${init}"
    echo "ok: init (s6-overlay) runs under the profile too"
fi
[ "$(stat -c %U "/proc/${service}")" = r2archive ] || fail "the archive runs as user $(stat -c %U "/proc/${service}")"
echo "ok: the archive runs as user r2archive"
[ "$(stat -c %U /data/state.json)" = r2archive ] || fail "/data/state.json belongs to $(stat -c %U /data/state.json)"
[ "$(stat -c %U /config)" = r2archive ] || fail "/config belongs to $(stat -c %U /config)"
echo "ok: /data and the app's folder in /addon_configs belong to r2archive"
INSIDE

echo "--- the page, through the ingress address"
port=$(docker port "${app}" 8099 | head -n 1 | sed 's/.*://')
page=$(curl -fsS "http://127.0.0.1:${port}/") || fail "the page does not answer"
grep -q "R2 Alarm Archive" <<< "${page}" || fail "the page does not show the app's name"
echo "ok: the page answers"
key=$(seen 'sorted(k for k in s["objects"] if k.startswith("protokoll/"))[0]')
curl -fsS -o /dev/null "http://127.0.0.1:${port}/file/${key}" || fail "the page does not serve ${key}"
docker exec "${app}" sh -c 'find /data/cache -type f | grep -q .' || fail "nothing in the page's cache"
echo "ok: the page reads a file from R2 into its cache"

echo "--- a regular stop"
docker stop -t 20 "${app}" > /dev/null
[[ "$(seen 's["mqtt"].get("r2_alarm_archive/availability")')" == offline ]] || fail "no offline at the stop"
echo "ok: offline at the stop"

if ${apparmor}; then
    lines=$(denied "${profile}" | tail -n +"$((before + 1))")
    if [[ -n "${lines}" ]]; then
        echo "${lines}"
        fail "the profile denied something the app did"
    fi
    echo "ok: no DENIED line for ${profile}"

    echo "--- counter-check: the profile without the rule for /data"
    sed -e "s/^profile ${profile} /profile ${cut} /" -e '\#^  /data/\*\* rwk,$#d' \
        "${root}/r2_alarm_archive/apparmor.txt" > "${work}/cut.txt"
    ! grep -q '^  /data/\*\* rwk,$' "${work}/cut.txt" || fail "the rule for /data is still in the copy"
    sudo apparmor_parser -r -W "${work}/cut.txt"
    folders "${app}-cut"
    start_app "${app}-cut" "${cut}" "${app}-cut"
    for _ in $(seq 1 30); do
        [[ -n "$(denied "${cut}")" ]] && grep -q "options.json not readable" <<< "$(docker logs "${app}-cut" 2>&1)" && break
        sleep 1
    done
    [[ -n "$(denied "${cut}")" ]] || fail "the copy without the rule for /data logged no DENIED line"
    grep -q "options.json not readable" <<< "$(docker logs "${app}-cut" 2>&1)" || fail "the app ran without the rule for /data"
    denied "${cut}" | head -n 3
    echo "ok: without the rule the app does not start, and the kernel says why"
fi
echo "All AppArmor checks passed."
