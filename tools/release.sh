#!/bin/sh
# Stamp a new version on every app file so browsers never mix old and new code.
# usage: tools/release.sh 2.2      (works on macOS and Linux)
set -e
v="$1"; [ -n "$v" ] || { echo "usage: $0 VERSION"; exit 1; }
cd "$(dirname "$0")/../docs"
perl -pi -e "s/\.(js|css)(\?v=[0-9.]+)?\"/.\1?v=$v\"/g" *.js index.html
perl -pi -e "s/^const VERSION = \"[0-9.]+\";/const VERSION = \"$v\";/" app.js
perl -pi -e "s/stencil-v[0-9.]+/stencil-v$v/" sw.js
grep -c "?v=$v" *.js index.html | grep -v ':0' || true
