#!/usr/bin/env bash
# SPDX-License-Identifier: Apache-2.0
# Run records_power_cut.yaml against EDS examples/bms_ecu on native_sim:
# job capture, SIGKILL the ECU, start it again in the same directory (its
# ./flash.bin keeps NVM), job after_power_cut.
#
#   run_records_power_cut.sh <zephyr.exe> <bms diagnostics_config.yaml> [interface]
#
# The interface (default zcan0) must exist and be up, e.g. inside
#   unshare -rn sh -c 'ip link add zcan0 type vcan && ip link set zcan0 up && ...'
set -euo pipefail
EXE=$(realpath "$1"); CFG=$(realpath "$2"); IF=${3:-zcan0}
HERE=$(cd "$(dirname "$0")" && pwd)
WORK=$(mktemp -d)
trap 'kill -9 $ECU 2>/dev/null || true; rm -rf "$WORK"' EXIT
run() { ${TESTLAB_RUN:-testlab-run} --config "$CFG" --campaign "$HERE/records_power_cut.yaml" \
          --interface "$IF" --timeout 1.0 --job "$1"; }

(cd "$WORK" && exec "$EXE" >/dev/null 2>&1) & ECU=$!
sleep 2
run capture
kill -9 "$ECU"; wait "$ECU" 2>/dev/null || true
echo "--- power cut: ECU killed, restarting in $WORK"
(cd "$WORK" && exec "$EXE" >/dev/null 2>&1) & ECU=$!
sleep 2
run after_power_cut
