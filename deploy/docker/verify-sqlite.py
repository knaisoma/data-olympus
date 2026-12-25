"""Check the library actually used by Python, including ordinary FTS5 searches."""

import sqlite3
from pathlib import Path

library = "/usr/lib/libsqlite3.so.3.55.0"
loaded = {
    line.split()[-1]
    for line in Path("/proc/self/maps").read_text().splitlines()
    if "/libsqlite3.so" in line
}
if loaded != {library} or sqlite3.sqlite_version != "3.55.0":
    raise SystemExit(f"Unexpected SQLite runtime {sqlite3.sqlite_version} {loaded}")

db = sqlite3.connect(":memory:")
print("SQLite", sqlite3.sqlite_version, library, db.execute("SELECT sqlite_source_id()").fetchone())
db.execute("CREATE VIRTUAL TABLE docs USING fts5(body)")
db.execute("INSERT INTO docs VALUES ('team handover')")
for query in ("hand*", "NEAR(team handover)"):
    if db.execute("SELECT rowid FROM docs WHERE docs MATCH ?", (query,)).fetchall() != [(1,)]:
        raise SystemExit("FTS5 smoke check failed")
