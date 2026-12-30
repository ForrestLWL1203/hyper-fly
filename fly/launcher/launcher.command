#!/usr/bin/env bash
set -e
cd "$(dirname "$0")/../.."
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"
if ! command -v npm >/dev/null && [ -s "$HOME/.nvm/nvm.sh" ]; then
  . "$HOME/.nvm/nvm.sh"
fi
base=python3.11
command -v "$base" >/dev/null || base=python3
venv=fly/launcher/data/venv
if [ ! -x "$venv/bin/python" ]; then
  "$base" -m venv --system-site-packages "$venv"
fi
if ! "$venv/bin/python" -c 'import paramiko,bcrypt' 2>/dev/null; then
  echo '准备 VPS 运维依赖，离线时仍可使用本机部署。'
  "$venv/bin/python" -m pip install -r fly/launcher/requirements.txt --disable-pip-version-check --retries 1 || echo 'SSH 依赖安装未完成。'
fi
exec "$venv/bin/python" -B -m fly.launcher "$@"
