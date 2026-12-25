#!/bin/sh
# Use the same installed-package check at build time and as the runtime user.
set -eu
dist=$1
arch=$(apk --print-arch) || exit 1
if apk --no-network info -e 'sqlite-libs=3.55.0_p20261216-r0' 'busybox>=1.37.0-r35' \
        'busybox-binsh>=1.37.0-r35' 'ssl_client>=1.37.0-r35' >/dev/null; then
    exit 0
fi
echo "Unapproved runtime package inventory for $arch $dist" >&2
exit 1
