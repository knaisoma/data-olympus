#!/bin/sh
# Use the same installed-package check at build time and as the runtime user.
set -eu
dist=$1
arch=$(apk --print-arch) || exit 1
if apk --no-network info -e 'sqlite-libs>=3.54.1-r1' 'busybox>=1.37.0-r35' \
        'busybox-binsh>=1.37.0-r35' 'ssl_client>=1.37.0-r35' >/dev/null; then
    exit 0
fi
# Only the complete reviewed ARM64 RC6 inventory qualifies. Reject partial
# upgrades and intervening revisions until all four patched minima are met.
if [ "$arch:$dist" = "aarch64:0.13.0rc6" ] &&
    apk --no-network info -e 'sqlite-libs=3.54.1-r0' 'busybox=1.37.0-r32' \
        'busybox-binsh=1.37.0-r32' 'ssl_client=1.37.0-r32' >/dev/null; then
    echo "ARM64 RC6 preview only. Check security findings before use. Do not promote." >&2
    exit 0
fi
echo "Unapproved runtime package inventory for $arch $dist" >&2
exit 1
