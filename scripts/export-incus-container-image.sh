#!/usr/bin/env bash
# Build and export a compiled binary Incus system container image (.tar.zst)
# directly from Dockerfile.incus-container using Docker Buildx layer caching.
# Produces:
#   <OUT_DIR>/xnobrain-runtime-<VERSION>-<ARCH>.tar.zst
#   <OUT_DIR>/xnobrain-runtime-<VERSION>-<ARCH>.json  (digest + Incus fingerprint)
set -euo pipefail

script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
repo_root="$(cd "${script_dir}/.." && pwd)"

runtime_version="${RUNTIME_VERSION:?RUNTIME_VERSION is required}"
source_revision="${SOURCE_REVISION:-$(git -C "$repo_root" rev-parse HEAD)}"
run_env="${RUN_ENV:-prod}"
arch="${TARGET_ARCH:-x86_64}"
platform="linux/amd64"
if [[ "$arch" == "aarch64" || "$arch" == "arm64" ]]; then
  arch="aarch64"
  platform="linux/arm64"
fi
out_dir="${OUT_DIR:-${repo_root}/dist/incus-images}"
nuitka_jobs="${NUITKA_JOBS:-4}"
cache_from="${BUILDX_CACHE_FROM:-}"
cache_to="${BUILDX_CACHE_TO:-}"

mkdir -p "$out_dir"
work_dir="$(mktemp -d "${TMPDIR:-/tmp}/xnobrain-incus-export.XXXXXX")"
container_id=""
image_tag="xnobrain-runtime-incus-export:${runtime_version}-${source_revision:0:12}"

cleanup() {
  if [[ -n "$container_id" ]]; then
    docker rm -f "$container_id" >/dev/null 2>&1 || true
  fi
  rm -rf -- "$work_dir"
}
trap cleanup EXIT

echo "[export-incus-image] Building compiled binary image (${runtime_version} @ ${source_revision:0:12}, ${platform})..."
if docker buildx version >/dev/null 2>&1; then
  build_args=(
    buildx build
    --platform "$platform"
    --file "${repo_root}/Dockerfile.incus-container"
    --target final
    --build-arg "SOURCE_REVISION=${source_revision}"
    --build-arg "RUNTIME_VERSION=${runtime_version}"
    --build-arg "RUN_ENV=${run_env}"
    --build-arg "NUITKA_JOBS=${nuitka_jobs}"
    --tag "$image_tag"
    --load
  )
  if [[ -n "$cache_from" ]]; then
    build_args+=(--cache-from "$cache_from")
  fi
  if [[ -n "$cache_to" ]]; then
    build_args+=(--cache-to "$cache_to")
  fi
  docker "${build_args[@]}" "$repo_root"
else
  DOCKER_BUILDKIT=1 docker build \
    --platform "$platform" \
    --file "${repo_root}/Dockerfile.incus-container" \
    --target final \
    --build-arg "SOURCE_REVISION=${source_revision}" \
    --build-arg "RUNTIME_VERSION=${runtime_version}" \
    --build-arg "RUN_ENV=${run_env}" \
    --build-arg "NUITKA_JOBS=${nuitka_jobs}" \
    --tag "$image_tag" \
    "$repo_root"
fi

echo "[export-incus-image] Verifying zero leaked Python source and systemd services inside compiled image..."
leaked="$(
  docker run --rm --entrypoint /bin/sh "$image_tag" -c \
    "set -e
    test \"\$(id -u xnobrain)\" = 1001
    test \"\$(id -g xnobrain)\" = 1002
    test -x /usr/local/bin/xnobrain-gateway-entrypoint
    test -L /etc/systemd/system/multi-user.target.wants/xnobrain-gateway.service
    test -L /etc/systemd/system/multi-user.target.wants/xnobrain-runtime.service
    find /opt/xnobrain-app/xnobrain -path '*/assets' -prune -o -name '*.py' ! -path '*/integrations/runtime_data_volume.py' -print | head -n 1"
)"
if [[ -n "$leaked" ]]; then
  echo "[export-incus-image] ERROR: unexpected Python source file in compiled rootfs: $leaked" >&2
  exit 1
fi

creation_date="$(date -u +%s)"
serial="$(date -u +%Y%m%d_%H:%M)"
cat > "${work_dir}/metadata.yaml" <<EOF
architecture: "${arch}"
creation_date: ${creation_date}
properties:
  architecture: "${arch}"
  description: "XNOBrain Compiled Runtime ${runtime_version} (${source_revision:0:12})"
  os: "ubuntu"
  release: "noble"
  serial: "${serial}"
  variant: "compiled-binary"
  xnobrain.runtime.architecture: "${arch}"
  xnobrain.runtime.delivery_mode: "compiled_binary"
  xnobrain.runtime.environment: "${run_env}"
  xnobrain.runtime.instance_type: "container"
  xnobrain.runtime.source_revision: "${source_revision}"
  xnobrain.runtime.version: "${runtime_version}"
EOF

artifact_base="xnobrain-runtime-${runtime_version}-${arch}"
artifact_path="${out_dir}/${artifact_base}.tar.zst"
manifest_path="${out_dir}/${artifact_base}.json"

echo "[export-incus-image] Streaming rootfs + metadata.yaml into ${artifact_path} (preserving numeric UIDs/GIDs)..."
container_id="$(docker create --platform "$platform" "$image_tag")"
docker export "$container_id" | python3 -c '
import copy, os, sys, tarfile

meta_path = sys.argv[1]
with tarfile.open(fileobj=sys.stdin.buffer, mode="r|*") as src, \
     tarfile.open(fileobj=sys.stdout.buffer, mode="w|", format=tarfile.PAX_FORMAT) as dst:
    meta_info = tarfile.TarInfo(name="metadata.yaml")
    meta_bytes = open(meta_path, "rb").read()
    meta_info.size = len(meta_bytes)
    meta_info.mode = 0o644
    meta_info.uid = 0
    meta_info.gid = 0
    meta_info.uname = "root"
    meta_info.gname = "root"
    import io
    dst.addfile(meta_info, io.BytesIO(meta_bytes))

    root_dir = tarfile.TarInfo(name="rootfs")
    root_dir.type = tarfile.DIRTYPE
    root_dir.mode = 0o755
    root_dir.uid = 0
    root_dir.gid = 0
    dst.addfile(root_dir)

    for member in src:
        clean = member.name.removeprefix("./").lstrip("/")
        if clean in ("", ".", ".dockerenv"):
            continue
        out = copy.copy(member)
        out.pax_headers = {
            k: v
            for k, v in (member.pax_headers or {}).items()
            if k not in ("path", "linkpath")
        }
        out.name = "rootfs/" + clean
        if out.islnk():
            out.linkname = "rootfs/" + out.linkname.removeprefix("./").lstrip("/")
        if out.isreg():
            dst.addfile(out, src.extractfile(member))
        else:
            dst.addfile(out)
' "${work_dir}/metadata.yaml" | zstd -T0 -6 -f -o "$artifact_path"

sha256_hex="$(sha256sum "$artifact_path" | awk '{print $1}')"
size_bytes="$(wc -c < "$artifact_path" | tr -d ' ')"

cat > "$manifest_path" <<EOF
{
  "schema_version": 1,
  "format": "incus_unified_tar_zst",
  "delivery_mode": "compiled_binary",
  "environment": "${run_env}",
  "version": "${runtime_version}",
  "source_revision": "${source_revision}",
  "architecture": "${arch}",
  "instance_type": "container",
  "artifact_file": "${artifact_base}.tar.zst",
  "artifact_sha256": "sha256:${sha256_hex}",
  "incus_fingerprint": "${sha256_hex}",
  "size_bytes": ${size_bytes},
  "created_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)"
}
EOF

echo "[export-incus-image] Done: ${artifact_path} (${size_bytes} bytes, fingerprint=${sha256_hex})"
