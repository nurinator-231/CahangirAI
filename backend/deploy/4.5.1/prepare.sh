#!/bin/bash
# Builds the 4.5.1 package on the server from the GitHub source archive (CahangirAI is public, no login needed).
# Run as `user` from the folder the archive was extracted into:
#   bash CahangirAI-<commit>/backend/deploy/4.5.1/prepare.sh
# Read-only for production: writes only into ~/cahangir-deploy-4.5.1 (the package, SHA256SUMS, deploy.sh, rollback.sh).
set -euo pipefail
EXPECTED=a6086f33f6d863b8e55ecec8287306fd5338ee51e29e3ea1f191fc0e1628717b   # app/ + requirements.txt of 4.5.1
SRC="$(cd "$(dirname "$0")/../.." && pwd)"          # .../backend
H="$HOME/cahangir-deploy-4.5.1"
[ "$(id -un)" = "user" ] || { echo "run as user 'user'"; exit 1; }
grep -q 'APP_VERSION = "4.5.1"' "$SRC/app/config.py" || { echo "source is not 4.5.1: STOP"; exit 1; }
GOT=$(cd "$SRC" && find app requirements.txt -type f ! -path '*/__pycache__/*' -print0 | LC_ALL=C sort -z | xargs -0 sha256sum | sha256sum | cut -d' ' -f1)
echo "content checksum: $GOT"
[ "$GOT" = "$EXPECTED" ] || { echo "content checksum does not match the reviewed 4.5.1 code: STOP"; exit 1; }
mkdir -p "$H"
tar -cf "$H/cahangir-backend-4.5.1.tar" --exclude=__pycache__ -C "$SRC" app requirements.txt
cp "$SRC/deploy/4.5.1/deploy.sh" "$SRC/deploy/4.5.1/rollback.sh" "$H/"
(cd "$H" && sha256sum cahangir-backend-4.5.1.tar > SHA256SUMS)
echo "ready in $H:"; ls -l "$H"
