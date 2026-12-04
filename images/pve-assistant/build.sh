#!/usr/bin/env bash
# Build the proxmox-auto-install-assistant image from the pins in bundle.lock (pveAssistant).
#
#   images/pve-assistant/build.sh [--tag TAG] [--print-pins]
#   images/pve-assistant/build.sh --print-inputs
#
# Prints the pins to record after the build (the keyring's sha256, the package version
# installed and the base image's digest), so an empty pin can be filled from a first build. With every pin set, the build
# is reproducible from bundle.lock alone. Default tag: localhost/dciab/pve-assistant:<version>.
#
# The image is labelled with its inputs: io.dciab.inputs is the sha256 of the base image, the
# keyring's sha256, the repository, the package version, the Containerfile and this script
# (it sets the build arguments and labels), and io.dciab.inputs.* hold each value. CI's
# publish job compares io.dciab.inputs with the published <version> tag's: a release
# (<version>-N) is published only when the inputs changed, since two builds of the same
# inputs aren't byte for byte the same image (docs/VERSIONING.md). --print-inputs prints the
# labels without building; bundle.lock pveAssistant.inputs records io.dciab.inputs of the
# pinned image.
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(cd "$HERE/../.." && pwd)"
tag=""
print_inputs=false
while (( $# )); do
  case "$1" in
    --tag) tag="${2:?--tag needs a value}"; shift 2 ;;
    --print-pins) print_pins=true; shift ;;
    --print-inputs) print_inputs=true; shift ;;
    *) echo "build.sh: unknown argument '$1'" >&2; exit 2 ;;
  esac
done

read -r base keyring_url keyring_sha repo version < <(python3 - "$ROOT/bundle.lock" <<'PY'
import sys
import yaml
p = yaml.safe_load(open(sys.argv[1]))["pveAssistant"]
print(p["baseImage"], p["keyringURL"], p.get("keyringSHA256") or "-", p["repository"].replace(" ", "|"),
      p.get("version") or "-")
PY
)
[[ "$keyring_sha" == "-" ]] && keyring_sha=""
[[ "$version" == "-" ]] && version=""
repo="${repo//|/ }"
tag="${tag:-localhost/dciab/pve-assistant:${version:-unpinned}}"

# The inputs, one per line, in a fixed order; io.dciab.inputs is their sha256.
containerfile="sha256:$(sha256sum "$HERE/Containerfile" | cut -d' ' -f1)"
build_script="sha256:$(sha256sum "$HERE/build.sh" | cut -d' ' -f1)"
inputs_text="$(printf 'base=%s\nkeyringURL=%s\nkeyringSHA256=%s\nrepository=%s\nversion=%s\ncontainerfile=%s\nbuildScript=%s\n' \
  "$base" "$keyring_url" "$keyring_sha" "$repo" "$version" "$containerfile" "$build_script")"
inputs="sha256:$(printf '%s\n' "$inputs_text" | sha256sum | cut -d' ' -f1)"
labels=(
  "io.dciab.inputs=$inputs"
  "io.dciab.inputs.base=$base"
  "io.dciab.inputs.keyringURL=$keyring_url"
  "io.dciab.inputs.keyringSHA256=$keyring_sha"
  "io.dciab.inputs.repository=$repo"
  "io.dciab.inputs.version=$version"
  "io.dciab.inputs.containerfile=$containerfile"
  "io.dciab.inputs.buildScript=$build_script"
)
if [[ "$print_inputs" == true ]]; then
  printf '%s\n' "${labels[@]}"
  exit 0
fi
label_args=()
for l in "${labels[@]}"; do label_args+=(--label "$l"); done

podman build --pull=missing -t "$tag" "${label_args[@]}" \
  --build-arg "BASE_IMAGE=$base" \
  --build-arg "KEYRING_URL=$keyring_url" \
  --build-arg "KEYRING_SHA256=$keyring_sha" \
  --build-arg "REPOSITORY=$repo" \
  --build-arg "ASSISTANT_VERSION=$version" \
  "$HERE" >&2

if [[ "${print_pins:-false}" == true || -z "$keyring_sha" || -z "$version" || "$base" != *@sha256:* ]]; then
  got_version="$(podman run --rm --entrypoint dpkg-query "$tag" -W -f '${Version}' proxmox-auto-install-assistant)"
  got_sha="$(podman run --rm --entrypoint sha256sum "$tag" /usr/share/keyrings/proxmox-archive-keyring.gpg | cut -d' ' -f1)"
  # A pinned base is what this build used: print it as it is, not what its tag serves now (#249).
  # An unpinned one gets the digest hack/check_image_digests.py compares: the sha256 of the raw
  # manifest (an index for a multi-arch tag), not podman's per-platform digest.
  if [[ "$base" == *@sha256:* ]]; then
    got_base="$base"
  else
    got_base="$base@sha256:$(skopeo inspect --raw "docker://$base" | sha256sum | cut -d' ' -f1)"
  fi
  echo "pins to record in bundle.lock pveAssistant: version: \"$got_version\"  keyringSHA256: \"$got_sha\"  baseImage: \"$got_base\"" >&2
fi
echo "$tag"
