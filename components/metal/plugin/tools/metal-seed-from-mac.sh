#!/bin/bash
# The stage cache's seed for a system image, compiled on this Mac instead of on the Quest: a Mac boot (build/mac/
# run-mac.sh, hvf, the host GPU server) of the plug-in now built, with an empty seed and boot-arg metal_cache_dump=1,
# through to Home and SETTLE seconds past it; then its stages out of the console log (metal-cache-from-log.py).
# The Mac's plug-in compiles for the Quest's GPU whatever it draws with (metal_nogpu's null GPU has the A740's chip id,
# and every pipeline is compiled by ir3 even with metal_host=1): its stages are the Quest's, names and code -- a boot of
# about a minute here instead of 40 of the Quest's TCG.
#
#   metal-seed-from-mac.sh OUT_DIR [EXTRA_LOG...]
#     OUT_DIR      the seed directory to write (build-var.py --seed OUT_DIR); must not exist yet
#     EXTRA_LOG    other boots' logs of the same plug-in (a Quest's, with metal_cache_dump=1): their stages added
#   BASE=payload   a Mac payload whose kernel and command line are taken (default build/mac/payload-mac161.bin);
#                  metal_cache_dump=1 is added to its command line if it lacks it
#   KERNEL=file    another kernel (build-var.py --kernel)
#   SYSTEM=apfs    the system volume (default the headless build's system-metal-var-surfboard-allapps.apfs)
#   HG=binary      the host GPU server (default: built from components/metal/host/hm-hostgpu.m into WORK)
#   SETTLE=s       seconds to run past Home (default 60): the apps' and the grid's pipelines come after it
#   TIMEOUT=s      the most the boot runs (default 600)
#   WORK=dir       where the payload, the log and the guest's RAM go (default a new temporary folder)
#
# Only one Mac boot at a time (run-mac.sh's monitor port); this script stops only the QEMU and the server it started.
set -euo pipefail
repo=$(cd "$(dirname "$0")/../../../.." && pwd)
tools="$repo/components/metal/plugin/tools"
headless="$repo/build/visionos27/original-path/headless"
mac="$repo/build/mac"
out=${1:?usage: metal-seed-from-mac.sh OUT_DIR [EXTRA_LOG...]}; shift
[ -e "$out" ] && { echo "metal-seed-from-mac.sh: $out exists" >&2; exit 1; }
out=$(cd "$(dirname "$out")" && pwd)/$(basename "$out")
extra=()
for l in "$@"; do extra+=("$(cd "$(dirname "$l")" && pwd)/$(basename "$l")"); done
base=${BASE:-$mac/payload-mac161.bin}
system=${SYSTEM:-$headless/system-metal-var-surfboard-allapps.apfs}
settle=${SETTLE:-60}
timeout=${TIMEOUT:-600}
work=${WORK:-$(mktemp -d "${TMPDIR:-/tmp}/metal-seed.XXXXXX")}
mkdir -p "$work"
plugin="$repo/components/metal/plugin/out/guest-plugin/HakiosMetal.bundle/HakiosMetal"
[ -f "$plugin" ] || { echo "metal-seed-from-mac.sh: no plug-in; build it first (tools/guest-metal.sh)" >&2; exit 1; }
if nc -z 127.0.0.1 45556 2>/dev/null; then echo "metal-seed-from-mac.sh: another Mac boot is running (port 45556)" >&2; exit 1; fi

# the server
hg=${HG:-}
if [ -z "$hg" ]; then
  hg="$work/hm-hostgpu"
  clang -fobjc-arc -O1 -Wall -Wno-four-char-constants -framework Foundation -framework Metal \
    "$repo/components/metal/host/hm-hostgpu.m" -o "$hg"
fi

# the payload: BASE's kernel and command line (with metal_cache_dump=1), an empty seed, the plug-in now built
cmdline=$(python3 - "$base" <<'EOF'
import struct, sys
b = open(sys.argv[1], 'rb').read(); o = 8
while o + 24 <= len(b):
    name, size, _ = struct.unpack_from('<16sII', b, o); name = name.rstrip(b'\0')
    if not name: break
    if name == b'cmdline':
        c = b[o + 24:o + 24 + size].rstrip(b'\0').decode()
        print(c if 'metal_cache_dump=1' in c.split() else c + ' metal_cache_dump=1'); break
    o += 24 + (size + 15) // 16 * 16
EOF
)
[ -n "$cmdline" ] || { echo "metal-seed-from-mac.sh: no command line in $base" >&2; exit 1; }
mkdir -p "$work/empty-seed"
(cd "$headless" && python3 build-var.py "$base" "$work/payload.bin" --seed "$work/empty-seed" --cmdline "$cmdline" \
  ${KERNEL:+--kernel "$KERNEL"}) > "$work/build-var.out"

# the boot: QEMU and the server, each in its own session; stopped by their pids on any way out
qpid=; hpid=
stop() {
  [ -n "$hpid" ] && kill "$hpid" 2>/dev/null || true
  [ -n "$qpid" ] && kill "$qpid" 2>/dev/null || true
}
trap stop EXIT
rm -f "$work/guest-ram.bin"
HOSTRAM="$work/guest-ram.bin" PAYLOAD="$work/payload.bin" SYSTEM="$system" RUN=$((timeout + 30)) ESP=esp-mac \
  python3 -c 'import os,sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' /opt/homebrew/bin/bash "$mac/run-mac.sh" \
  > "$work/run.out" 2>&1 < /dev/null &
for _ in $(seq 1 30); do grep -q '^log .* pid ' "$work/run.out" 2>/dev/null && [ -f "$work/guest-ram.bin" ] && break; sleep 1; done
read -r _ log _ qpid < <(grep '^log .* pid ' "$work/run.out")
log="$mac/$log"
HG_MLOCK=1 python3 -c 'import os,sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' "$hg" "$work/guest-ram.bin" \
  > "$work/hostgpu.log" 2>&1 < /dev/null &
hpid=$!
echo "metal-seed-from-mac.sh: booting (QEMU $qpid, server $hpid, log $log)"

t0=$(date +%s); home=
while kill -0 "$qpid" 2>/dev/null; do
  now=$(date +%s)
  if [ -z "$home" ] && grep -aq 'HomeSceneSettings setting counterpart' "$log" 2>/dev/null; then
    home=$now; echo "metal-seed-from-mac.sh: Home at $((now - t0)) s; $settle s more"
  fi
  [ -n "$home" ] && [ $((now - home)) -ge "$settle" ] && break
  [ $((now - t0)) -ge "$timeout" ] && { echo "metal-seed-from-mac.sh: no Home in $timeout s; taking what there is" >&2; break; }
  grep -aq 'panic(' "$log" 2>/dev/null && { echo "metal-seed-from-mac.sh: the guest panicked; taking what there is" >&2; break; }
  sleep 5
done
stop; qpid=; hpid=
cp "$log" "$work/boot.log"

# the stages: this boot's generation alone (the plug-in now built), with the extra logs' of the same generation
gen=$(grep -ao 'HMSTAGE [0-9a-f]\{8\}-' "$work/boot.log" | head -1 | cut -c9-16 || true)
[ -n "$gen" ] || { echo "metal-seed-from-mac.sh: no stage in the log ($work/boot.log)" >&2; exit 1; }
python3 "$tools/metal-cache-from-log.py" --generation "$gen" "$out" "$work/boot.log" ${extra[@]+"${extra[@]}"}
echo "metal-seed-from-mac.sh: seed $out (generation $gen, $(ls "$out" | wc -l | tr -d ' ') stages); work in $work"
