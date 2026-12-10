#!/usr/bin/env bash
# Install the complete XNOBrain development runtime on Linux without Docker.
#
# The layout is intentionally project-local for executable tooling:
#   .tools/hermes-agent/  internal agent-engine checkout and runtime
#   .tools/python        symlink to the agent-engine Python environment
#   .tools/office-python office/document helpers
#   .tools/npm-global    browser and package tooling
#
# Agent data lives in the explicit location supplied by the user,
# so installing or removing this checkout never removes profiles or keys.
set -euo pipefail

project_dir="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
tools_dir="$project_dir/.tools"
node_root="$tools_dir/node"
npm_prefix="$tools_dir/npm-global"
hermes_install_dir="$tools_dir/hermes-agent"
office_python_dir="$tools_dir/office-python"
project_python_link="$tools_dir/python"

hermes_version="${XNOBRAIN_AGENT_ENGINE_VERSION:-v2026.8.16}"
hermes_commit="${XNOBRAIN_AGENT_ENGINE_COMMIT:-df4b65147d7ddd74dd449f9067aabbca5aef0ec7}"
node_version="${XNOBRAIN_NODE_VERSION:-22.23.1}"
agent_browser_version="${XNOBRAIN_AGENT_BROWSER_VERSION:-0.26.0}"
skip_system_packages=false
skip_office_tools=false
skip_browser=false
check_only=false

usage() {
  cat <<'EOF'
Install XNOBrain locally on Linux (no Docker runtime required).

Usage: scripts/install-linux.sh [options]

Options:
  --skip-system-packages  Do not install the Dockerfile-derived apt/dnf packages
  --skip-office-tools     Do not install the large office/document Python set
  --skip-browser          Do not install Chromium for agent-browser
  --check                 Validate prerequisites and print the planned layout
  -h, --help              Show this help

Environment overrides:
  XNOBRAIN_NODE_VERSION, XNOBRAIN_AGENT_ENGINE_VERSION,
  XNOBRAIN_AGENT_ENGINE_COMMIT,
  XNOBRAIN_AGENT_BROWSER_VERSION,
  RUNTIME_HERMES_HOME (required)
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --skip-system-packages) skip_system_packages=true; shift ;;
    --skip-office-tools) skip_office_tools=true; shift ;;
    --skip-browser) skip_browser=true; shift ;;
    --check) check_only=true; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "Unknown option: $1" >&2; usage >&2; exit 2 ;;
  esac
done

hermes_home="${RUNTIME_HERMES_HOME:-}"
: "${hermes_home:?RUNTIME_HERMES_HOME is required. Set it in .env or the environment}"
profiles_root="${RUNTIME_HERMES_PROFILES_ROOT:-${HERMES_PROFILES_ROOT:-$hermes_home/profiles}}"

if [[ "$(uname -s)" != "Linux" ]]; then
  echo "This installer is for Linux." >&2
  exit 1
fi
if [[ "${EUID}" -eq 0 ]]; then
  echo "Run this installer as your normal user; it requests sudo for system packages." >&2
  exit 1
fi

package_manager=""
if command -v apt-get >/dev/null 2>&1; then
  package_manager=apt
elif command -v dnf >/dev/null 2>&1; then
  package_manager=dnf
elif command -v pacman >/dev/null 2>&1; then
  package_manager=pacman
fi

if [[ "$skip_system_packages" == false && -z "$package_manager" ]]; then
  echo "Unsupported Linux package manager. Use --skip-system-packages after installing the prerequisites manually." >&2
  exit 1
fi
if [[ "$skip_system_packages" == false && ! -x "$(command -v sudo 2>/dev/null || true)" ]]; then
  echo "sudo is required to install system packages. Use --skip-system-packages only if they are already installed." >&2
  exit 1
fi

if [[ "$check_only" == true ]]; then
  printf 'Linux package manager: %s\n' "${package_manager:-not detected (system package step skipped)}"
  printf 'Project tools: %s\n' "$tools_dir"
  printf 'Project Python: %s\n' "$project_python_link/bin/python"
  printf 'Agent home: %s\n' "$hermes_home"
  printf 'Node: %s\n' "$node_version"
  exit 0
fi

install_apt_packages() {
  # This list follows Dockerfile.backend's Ubuntu office/engineering image.
  local packages=(
    antiword bash-completion build-essential ca-certificates
    catdoc csvkit curl default-jre-headless dnsutils docx2txt ffmpeg file
    fontconfig fonts-crosextra-caladea fonts-crosextra-carlito fonts-dejavu
    fonts-freefont-ttf fonts-liberation fonts-liberation2 fonts-noto
    fonts-noto-cjk fonts-noto-color-emoji fonts-urw-base35 ghostscript git
    gnupg htop hunspell-en-us hunspell-vi hyphen-en-us
    imagemagick img2pdf iproute2 iputils-ping jq less libffi-dev
    libimage-exiftool-perl libreoffice-calc libreoffice-draw libreoffice-impress
    libreoffice-math libreoffice-writer locales lsb-release
    lsof mtr-tiny mythes-en-us nano netcat-openbsd
    ocrmypdf odt2txt openssh-client pandoc pdftk-java pkg-config poppler-utils
    procps psmisc python3 python3-dev python3-pip
    python3-uno python3-venv qpdf ripgrep rsync socat
    software-properties-common sqlite3 strace
    sudo tar tcpdump tesseract-ocr tesseract-ocr-eng tesseract-ocr-vie tmux
    traceroute tree ttf-mscorefonts-installer unoconv unzip vim weasyprint
    wget wv xlsx2csv xz-utils zip
  )
  # Intentionally excluded with the Docker image: postgresql,
  # postgresql-contrib, redis-server, redis-tools, the libreoffice meta/base/
  # Java/script-provider packages, gnumeric, graphicsmagick, wkhtmltopdf,
  # apt-transport-https, man-db, manpages, and net-tools. Restore individual
  # entries above if a verified native-install regression requires one.
  sudo debconf-set-selections <<'EOF'
ttf-mscorefonts-installer msttcorefonts/accepted-mscorefonts-eula select true
EOF
  # Ubuntu's ARM archive endpoint intermittently drops long HTTP package
  # transfers behind Colima NAT. Use HTTPS and retry the whole transaction;
  # Acquire::Retries only retries individual downloads and can still leave a
  # large install with dozens of failed archives.
  if [[ -f /etc/apt/sources.list.d/ubuntu.sources ]]; then
    sudo sed -i 's|http://ports.ubuntu.com/ubuntu-ports|https://ports.ubuntu.com/ubuntu-ports|g' \
      /etc/apt/sources.list.d/ubuntu.sources
  fi
  local apt_args=(-o Acquire::Retries=10 -o Acquire::http::Timeout=60 -o Acquire::https::Timeout=60)
  local attempt
  for attempt in 1 2 3 4 5; do
    if sudo apt-get "${apt_args[@]}" update &&
      sudo DEBIAN_FRONTEND=noninteractive apt-get "${apt_args[@]}" install -y --no-install-recommends "${packages[@]}"; then
      return 0
    fi
    echo "apt package installation failed (attempt $attempt/5); retrying in 10s" >&2
    sleep 10
  done
  return 1
}

install_dnf_packages() {
  sudo dnf install -y \
    ca-certificates curl gcc gcc-c++ git make openssh-clients \
    python3 python3-devel python3-pip python3-tkinter \
    ripgrep rsync sqlite tar unzip util-linux-user wget xz zip
}

install_pacman_packages() {
  sudo pacman -Sy --needed --noconfirm \
    base-devel ca-certificates curl git make openssh python python-pip \
    ripgrep rsync sqlite tar unzip wget xz zip
}

if [[ "$skip_system_packages" == false ]]; then
  case "$package_manager" in
    apt) install_apt_packages ;;
    dnf) install_dnf_packages ;;
    pacman) install_pacman_packages ;;
  esac
fi

# These values apply to the pinned Hermes installer and its Python/npm
# dependencies too. Individual CLI requests retry with exponential backoff;
# a failed command still aborts the image build rather than publishing a
# partial installation.
export PIP_RETRIES="${PIP_RETRIES:-5}"
export PIP_TIMEOUT="${PIP_TIMEOUT:-30}"
export npm_config_fetch_retries="${npm_config_fetch_retries:-8}"
export npm_config_fetch_retry_mintimeout="${npm_config_fetch_retry_mintimeout:-10000}"
export npm_config_fetch_retry_maxtimeout="${npm_config_fetch_retry_maxtimeout:-300000}"
# Runtime VM builds may traverse Colima/NAT and npm's default request timeout
# is too short for the browser package tree. Keep retries bounded while allowing
# a slow but healthy registry response to finish.
export npm_config_fetch_timeout="${npm_config_fetch_timeout:-600000}"
export npm_config_maxsockets="${npm_config_maxsockets:-4}"
export NODE_DEPS_TIMEOUT="${NODE_DEPS_TIMEOUT:-5400}"
mkdir -p "$tools_dir" "$npm_prefix/bin" "$hermes_home"

arch="$(uname -m)"
case "$arch" in
  x86_64|amd64) node_arch=x64 ;;
  aarch64|arm64) node_arch=arm64 ;;
  armv7l|armv7) node_arch=armv7l ;;
  *) echo "Unsupported Linux architecture for the Node runtime: $arch" >&2; exit 1 ;;
esac

system_node="$(command -v node 2>/dev/null || true)"
use_system_node=false
if [[ -n "$system_node" ]]; then
  system_node_major="$($system_node -p 'process.versions.node.split(".")[0]' 2>/dev/null || true)"
  [[ "$system_node_major" == "22" ]] && use_system_node=true
fi

if [[ "$use_system_node" == false ]]; then
  node_archive="node-v${node_version}-linux-${node_arch}"
  node_install_dir="$tools_dir/$node_archive"
  if [[ ! -x "$node_install_dir/bin/node" ]]; then
    archive_path="$tools_dir/$node_archive.tar.xz"
    # curl retries HTTP 429 with Retry-After or its exponential fallback;
    # retry transient 5xx/network failures too, but not a
    # permanent 404. Never extract a partial download after exhausting retries.
    if ! curl -fsSL --retry 8 --retry-max-time 300 \
      --connect-timeout 20 --max-time 90 \
      "https://nodejs.org/dist/v${node_version}/${node_archive}.tar.xz" -o "$archive_path"; then
      rm -f -- "$archive_path"
      exit 1
    fi
    tar -xJf "$archive_path" -C "$tools_dir"
    rm -f -- "$archive_path"
  fi
  if [[ -e "$node_root" && ! -L "$node_root" ]]; then
    echo "$node_root exists and is not the installer-managed Node symlink." >&2
    exit 1
  fi
  ln -sfn "$(basename "$node_install_dir")" "$node_root"
fi

if [[ "$use_system_node" == true ]]; then
  node_bin_dir="$(dirname "$system_node")"
else
  node_bin_dir="$node_root/bin"
fi
export PATH="$node_bin_dir:$npm_prefix/bin:$tools_dir/python/bin:$office_python_dir/bin:$PATH"
node --version
npm --version

installer_file="$(mktemp)"
trap 'rm -f "$installer_file"' EXIT
curl -fsSL --retry 8 --retry-max-time 300 \
  --connect-timeout 20 --max-time 90 \
  "https://raw.githubusercontent.com/NousResearch/hermes-agent/${hermes_commit}/scripts/install.sh" \
  -o "$installer_file"
hermes_args=(
  --branch "$hermes_version"
  --commit "$hermes_commit"
  --force-commit
  --skip-setup
  --non-interactive
  --dir "$hermes_install_dir"
  --hermes-home "$hermes_home"
)
if [[ "$skip_browser" == true ]]; then
  hermes_args+=(--skip-browser)
fi
HERMES_HOME="$hermes_home" HERMES_INSTALL_DIR="$hermes_install_dir" \
  bash "$installer_file" "${hermes_args[@]}"
rm -f "$installer_file"
trap - EXIT

installed_hermes_commit="$(git -C "$hermes_install_dir" rev-parse HEAD 2>/dev/null || true)"
if [[ "$installed_hermes_commit" != "$hermes_commit" ]]; then
  echo "XNOBrain agent engine revision mismatch." >&2
  exit 1
fi

hermes_python="$hermes_install_dir/venv/bin/python"
if [[ ! -x "$hermes_python" ]] || ! "$hermes_python" -c 'import hermes_cli' >/dev/null 2>&1; then
  echo "Hermes installation did not provide a working venv: $hermes_python" >&2
  exit 1
fi

if [[ -e "$project_python_link" && ! -L "$project_python_link" ]]; then
  project_python="$project_python_link"
else
  ln -sfn "hermes-agent/venv" "$project_python_link"
  project_python="$project_python_link"
fi
project_python="$project_python/bin/python"

# Hermes can create a working virtual environment without installing pip.  The
# environment is reused on subsequent installs, so bootstrap pip before any
# dependency or editable-package installation.
if ! "$project_python" -m pip --version >/dev/null 2>&1; then
  echo "Bootstrapping pip in project Python environment: $project_python"
  if ! "$project_python" -m ensurepip --upgrade; then
    echo "Project Python environment has no pip and could not bootstrap it: $project_python" >&2
    exit 1
  fi
fi

# Reuse an existing project venv when present, but make sure it also contains
# the freshly installed Hermes package instead of silently falling back to a
# user's unrelated global installation.
if ! "$project_python" -c 'import hermes_cli' >/dev/null 2>&1; then
  "$project_python" -m pip install -e "$hermes_install_dir"
fi
"$project_python" -m pip install --upgrade pip setuptools wheel
"$project_python" -m pip install -r "$project_dir/requirements.txt"
# The gateway imports these packages from the same venv as an unprivileged
# user, so keep everything the install writes world-readable even when the
# image build runs with a restrictive umask.
platform_umask="$(umask)"
umask 022
"$project_python" -m pip install -r "$project_dir/requirements-platforms.txt"
umask "$platform_umask"

if [[ "$skip_office_tools" == false ]]; then
  if [[ ! -x "$office_python_dir/bin/python" ]]; then
    python3 -m venv "$office_python_dir"
  fi
  "$office_python_dir/bin/python" -m pip install --upgrade pip setuptools wheel
  "$office_python_dir/bin/python" -m pip install --upgrade \
    'markitdown[pdf,docx,pptx,xlsx,xls,outlook]' \
    beautifulsoup4 docx2python extract-msg lxml mammoth markdown numpy odfpy \
    openpyxl pandas pdfplumber pikepdf pillow pymupdf pypdf pyxlsb pytesseract \
    python-docx python-magic python-pptx pyyaml reportlab xlrd xlwt xlsxwriter
fi

# npm 11 can deny package lifecycle scripts by policy. These packages use
# postinstall only to fetch/build their runnable CLI payloads; opt them in
# explicitly when the installed npm supports the flag (older npm runs scripts
# by default).
npm_script_args=()
if npm install --help 2>&1 | grep -q -- '--allow-scripts'; then
  npm_script_args+=(
    --allow-scripts=agent-browser
  )
fi
npm install --global --prefix "$npm_prefix" --no-audit --no-fund --include=optional \
  "${npm_script_args[@]}" \
  "agent-browser@${agent_browser_version}" \
  pnpm

if [[ "$skip_browser" == false ]]; then
  "$npm_prefix/bin/agent-browser" install --with-deps
fi

# npm's global install can replace the agent command. Install our wrapper last
# so native profile commands use the same profiles root as Runtime.
chmod 0755 "$project_dir/runtime/agent-cli.sh"
ln -sfn "$project_dir/runtime/agent-cli.sh" "$npm_prefix/bin/agent"

# Install an independent seed for future profiles and refresh Big Brother's
# packaged guidance. Existing named profiles remain untouched.
HERMES_ROOT_PROFILE="$hermes_home" HERMES_PROFILES_ROOT="$profiles_root" \
  bash "$project_dir/runtime/link-native-profiles.sh"
XNOBRAIN_REQUIRED_SKILLS_DIR="$project_dir/runtime/required-skills" \
  bash "$project_dir/scripts/apply-profile-templates.sh" "$hermes_home" "$profiles_root"

chmod 700 "$hermes_home"

cat <<EOF

XNOBrain local installation complete.

Project Python:  $project_python
Agent command:   $npm_prefix/bin/agent
Agent data:      $hermes_home
LLM router:      configured at runtime by RUNTIME_LLM_ROUTER_URL

Start development with:
  cd "$(dirname "$project_dir")"
  make dev
EOF
