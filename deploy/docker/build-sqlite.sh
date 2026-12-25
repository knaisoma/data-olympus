#!/bin/sh
# Temporary backport until Alpine 3.24 ships the FTS5 fixes. Keep the
# version distinct from both upstream 3.55.0 and an official Alpine revision.
set -eu
work=$(mktemp -d)
trap 'rm -rf "$work"' EXIT
cd "$work"
wget -q https://www.sqlite.org/2026/sqlite-src-3550000.zip
# CVE-2026-152923, CVE-2026-154740/154742, CVE-2026-154739 and
# CVE-2026-154741. Apply the two cursor fixes in order.
cursor=3504ed01978e059f6cdc1610d91e6ce77b59cd2b
prefix=2e21a28e8d6f579abceae3e995797a866e83356e
near=2f98790dd224128726c92a5771334d50fbab5f3a
aux=028c36f0c9d947aae67fe00aa37b7464c6596d7a
for commit in "$cursor" "$aux" "$prefix" "$near"; do
    wget -q "https://github.com/sqlite/sqlite/commit/$commit.diff"
done
sha256sum -c - <<EOF_HASH
253298b330bb5c78035db3334610b7aad3f03f92f6079a667ab22d58e3c91a8f  sqlite-src-3550000.zip
f209c2a3f685b013792a577059b3d9ba003e37209e03bc5b1614c810f006c3a4  $prefix.diff
a2813a6bb6331badeeebbd37bb42371e228cdd38c0150a9bb01aed817fbf9470  $near.diff
782bd514ab14ae67cf4e9147acf4f2e5cf7fa0c55b1a5c453052b23154fa7a50  $cursor.diff
04f6296d5f8bd05b79da17a01f52ccd1f043a143dc9cf34fb7924308caf75bc9  $aux.diff
EOF_HASH
unzip -q sqlite-src-3550000.zip
cd sqlite-src-3550000
for commit in "$cursor" "$aux" "$prefix" "$near"; do
    git apply --include='ext/fts5/*.c' --include='ext/fts5/*.h' "../$commit.diff"
done
# A partial patch or a skipped include must fail before compilation.
sha256sum -c - <<'EOF_HASH'
feec7cac35969e1614c154f71865b5206efe804c9932aa573240e16a495bd21c  ext/fts5/fts5Int.h
5af01ac83d1eccb04bab4713b7fbdcaebf1349f50245e9b632051defc6dcb049  ext/fts5/fts5_config.c
e73efb77ceedeecb251067e643e78bafd974f9f7e3045e2887e0061d1030cf26  ext/fts5/fts5_expr.c
47ddfb98f4af7e8a0bd663ba202f6a1e50037813c0739e50448f87dcf9f4880f  ext/fts5/fts5_index.c
9179e2f6e9b2faf3466c072e9f83da0f68811a21e05fb0d503c4b617bf10eb75  ext/fts5/fts5_buffer.c
1c0eb84f5de4b2d54b5706d62d6f95713a6bbff8e9d8e145c52356a255fa53cf  ext/fts5/fts5_main.c
EOF_HASH
# Match Alpine's main/sqlite library features and legacy SONAME.
# Retain the 3.54.1 mmap limit. SQLite raised its default in 3.55.
export CFLAGS="-O2 -fstack-clash-protection -fstack-protector-strong \
-DSQLITE_MAX_MMAP_SIZE=0x7fff0000 -DSQLITE_ENABLE_FTS3_PARENTHESIS -DSQLITE_ENABLE_COLUMN_METADATA \
-DSQLITE_SECURE_DELETE -DSQLITE_ENABLE_UNLOCK_NOTIFY -DSQLITE_ENABLE_RTREE \
-DSQLITE_ENABLE_GEOPOLY -DSQLITE_USE_URI -DSQLITE_ENABLE_DBSTAT_VTAB \
-DSQLITE_SOUNDEX -DSQLITE_MAX_VARIABLE_NUMBER=250000"
./configure --prefix=/usr --enable-threadsafe --enable-session --enable-fts3 \
    --enable-fts4 --enable-fts5 --soname=legacy --disable-readline
make -j2 libsqlite3.so
lib="$work/pkg/usr/lib"
mkdir -p "$lib" /fix/keys
install -m755 libsqlite3.so "$lib/libsqlite3.so.3.55.0"
strip --strip-unneeded "$lib/libsqlite3.so.3.55.0"
ln -s libsqlite3.so.3.55.0 "$lib/libsqlite3.so.0"

# The pins above establish source trust. Sign the local package for this
# offline install only. Neither the key nor the toolchain enters the image.
openssl genrsa -out "$work/build.rsa" 3072
openssl rsa -in "$work/build.rsa" -pubout -out /fix/keys/build.rsa.pub
apk mkpkg --sign-key "$work/build.rsa" --files "$work/pkg" -o /fix/sqlite-libs.apk \
    -I name:sqlite-libs -I version:3.55.0_p20261216-r1 -I arch:"$(apk --print-arch)" \
    -I origin:sqlite -I license:blessing -I url:https://sqlite.org/ \
    -I description:"SQLite with FTS5 backports $cursor $prefix $near $aux" \
    -I depends:musl -I provides:so:libsqlite3.so.0=3.55.0
