#!/bin/sh
# Used during the build and again as the unprivileged runtime user (#584).
set -eu

if command -v sqlite3 >/dev/null 2>&1; then
    echo "SQLite command-line shell found on PATH" >&2
    exit 1
fi

# Read the complete inventory first. A failed or partial query cannot
# establish absence, even if it printed sqlite-libs before failing.
packages=$(apk --no-network info) || exit 1
library=no
while IFS= read -r package; do
    case "$package" in
        sqlite) echo "SQLite shell package installed" >&2; exit 1 ;;
        sqlite-libs) library=yes ;;
    esac
done <<EOF
$packages
EOF
test "$library" = yes
