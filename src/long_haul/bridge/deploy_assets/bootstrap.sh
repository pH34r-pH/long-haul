#!/bin/sh
# Installs the Long Haul bridge for the current user only. No sudo, no system Python, no shell profiles.
# Arguments: <wheel> <tailnet-ip> <owner-login> <uv-sha256-aarch64> <uv-sha256-x86_64>
set -eu
wheel=$1 ip=$2 owner=$3 sha_arm=$4 sha_x86=$5
root="$HOME/.local/share/long-haul"
unit_dir="$HOME/.config/systemd/user"
version=0.12.17
python_version=3.12.13

case "$(uname -m)" in
  aarch64|arm64) arch=aarch64 expect=$sha_arm ;;
  x86_64|amd64)  arch=x86_64  expect=$sha_x86 ;;
  *) echo "unsupported architecture $(uname -m)" >&2; exit 20 ;;
esac

mkdir -p "$root/downloads" "$root/python" "$root/cache" "$unit_dir"
step() { printf 'STEP %s\n' "$1"; }

step "fetch pinned uv $version ($arch)"
archive="$root/downloads/uv-$arch.tar.gz"
if [ ! -x "$root/uv/uv" ]; then
  curl --fail --silent --show-error --location --proto '=https' --tlsv1.2 --connect-timeout 10 --max-time 180 \
    "https://github.com/astral-sh/uv/releases/download/$version/uv-$arch-unknown-linux-gnu.tar.gz" -o "$archive"
  printf '%s  %s\n' "$expect" "$archive" | sha256sum -c - >/dev/null
  rm -rf "$root/uv.new" && mkdir "$root/uv.new"
  tar -xzf "$archive" -C "$root/uv.new" --strip-components=1
  rm -rf "$root/uv" && mv "$root/uv.new" "$root/uv"
fi
uv="$root/uv/uv"

export UV_NO_CONFIG=1 UV_NO_PROGRESS=1 UV_CACHE_DIR="$root/cache" UV_PYTHON_INSTALL_DIR="$root/python"
export UV_PYTHON_INSTALL_BIN=0 UV_PYTHON_PREFERENCE=only-managed UV_HTTP_TIMEOUT=60

step "private Python $python_version"
"$uv" python install --no-bin "$python_version" >/dev/null

step "virtual environment and wheel"
rm -rf "$root/venv.new"
"$uv" venv --python "$python_version" "$root/venv.new" >/dev/null
"$uv" pip install --python "$root/venv.new/bin/python" "$wheel" >/dev/null
"$root/venv.new/bin/python" -I -c 'import long_haul.bridge.fleet'
rm -rf "$root/venv.previous"
[ -d "$root/venv" ] && mv "$root/venv" "$root/venv.previous"
mv "$root/venv.new" "$root/venv"

step "systemd user service"
cat >"$unit_dir/long-haul-bridge.service" <<UNIT
[Unit]
Description=Long Haul fleet bridge (read-only inventory on the tailnet)
After=network-online.target

[Service]
ExecStart=$root/venv/bin/python -m long_haul.bridge.fleet --host $ip --port 8787 --owner $owner --console-port 0
Restart=on-failure
RestartSec=5
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=read-only
MemoryMax=512M
TasksMax=64

[Install]
WantedBy=default.target
UNIT
systemctl --user daemon-reload
systemctl --user enable long-haul-bridge.service
# restart, not start: an update must replace the running process, and starting an active unit does nothing
systemctl --user restart long-haul-bridge.service
sleep 2
systemctl --user is-active long-haul-bridge.service
rm -rf "$(dirname "$wheel")"
step "done"
