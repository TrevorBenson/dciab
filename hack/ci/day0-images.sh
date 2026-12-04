#!/usr/bin/env bash
# The Day 0 images bundle.lock pins (day0.images.<key>), pulled into root's podman storage by
# digest: on a hosted runner, what an archive's payload holds at a site. Run before the offline
# cut (hack/lab/offline.sh cut --local), so dciab services finds them present and pulls nothing.
#
#   hack/ci/day0-images.sh KEY...     e.g. coredns caddy kea
set -euo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
(( $# )) || { echo "day0-images: name the day0.images keys to pull" >&2; exit 2; }
for key in "$@"; do
  ref="$(python3 - "$ROOT/bundle.lock" "$key" <<'PY'
import sys, yaml
ref = (yaml.safe_load(open(sys.argv[1]))["day0"]["images"] or {}).get(sys.argv[2]) or ""
if "@sha256:" not in ref:
    sys.exit(f"day0-images: bundle.lock day0.images.{sys.argv[2]} isn't pinned by digest")
print(ref)
PY
)"
  sudo podman pull -q "$ref" >/dev/null
  sudo podman image exists "$ref" || { echo "day0-images: $ref isn't in root's storage after the pull" >&2; exit 1; }
  echo "day0-images: $ref"
done
