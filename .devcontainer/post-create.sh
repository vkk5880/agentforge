#!/usr/bin/env bash
# Prepares the Codespace. Stores no credentials: run `kiro-cli login` once afterwards.
set -euo pipefail

# Pinned Kiro Crew release (installer flag documented in the Kiro Crew install guide).
KIROCREW_VERSION="0.14.1"

cd "$(dirname "${BASH_SOURCE[0]}")/.."

python -m venv .venv
.venv/bin/pip install --upgrade pip
.venv/bin/pip install -r requirements.txt

(cd ui && npm ci)
(cd tests/e2e && npm ci)

if ! command -v unzip >/dev/null; then
  sudo apt-get update && sudo apt-get install -y --no-install-recommends unzip
fi

if ! command -v kiro-cli >/dev/null; then
  curl -fsSL https://cli.kiro.dev/install | bash
fi

curl -fsSL https://download.crew.kiro.dev/cli.sh | sh -s -- --version "$KIROCREW_VERSION"

echo "Setup done. Next: kiro-cli login, then make live"
