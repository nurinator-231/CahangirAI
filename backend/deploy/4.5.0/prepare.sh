#!/bin/bash
# Builds the 4.5.0 package on the server from the GitHub source archive (CahangirAI is public, no login needed).
# Run as `user` from the folder the archive was extracted into:
#   bash CahangirAI-<commit>/backend/deploy/4.5.0/prepare.sh
# Read-only for production: writes only into ~/cahangir-deploy-4.5.0 (the package, SHA256SUMS, deploy.sh, rollback.sh).
set -euo pipefail
EXPECTED=c0b1c6afc80cc29cfcecfc51eaa90120f6f601ee7038b73bc422aa00b563b625   # app/ + requirements.txt of 4.5.0
SRC="$(cd "$(dirname "$0")/../.." && pwd)"          # .../backend
H="$HOME/cahangir-deploy-4.5.0"
[ "$(id -un)" = "user" ] || { echo "run as user 'user'"; exit 1; }
grep -q 'APP_VERSION = "4.5.0"' "$SRC/app/config.py" || { echo "source is not 4.5.0: STOP"; exit 1; }
GOT=$(cd "$SRC" && find app requirements.txt -type f ! -path '*/__pycache__/*' -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1)
echo "content checksum: $GOT"
[ "$GOT" = "$EXPECTED" ] || { echo "content checksum does not match the reviewed 4.5.0 code: STOP"; exit 1; }
mkdir -p "$H"
tar -cf "$H/cahangir-backend-4.5.0.tar" --exclude=__pycache__ -C "$SRC" app requirements.txt
cp "$SRC/deploy/4.5.0/deploy.sh" "$SRC/deploy/4.5.0/rollback.sh" "$H/"
(cd "$H" && sha256sum cahangir-backend-4.5.0.tar > SHA256SUMS)
echo "ready in $H:"; ls -l "$H"
