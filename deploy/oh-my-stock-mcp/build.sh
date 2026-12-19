#!/bin/bash
set -euo pipefail
HERE=$(cd "$(dirname "$0")" && pwd)
PIN=$(tr -d '[:space:]' < "$HERE/PIN")
TARGET=${1:?usage: build.sh TARGET_DIR}
if [ -e "$TARGET" ]; then
  echo "target exists: $TARGET" >&2
  exit 1
fi
git clone --quiet https://github.com/rootnix/Oh-My-Stock-MCP "$TARGET"
git -C "$TARGET" checkout --quiet --detach "$PIN"
test "$(git -C "$TARGET" rev-parse HEAD)" = "$PIN"
git -C "$TARGET" apply --whitespace=nowarn "$HERE/request-policy.patch"
cd "$TARGET"
npm ci --ignore-scripts --no-audit --no-fund
npm run build
node --test tests/request-policy.test.mjs
