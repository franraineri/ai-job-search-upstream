"""Run one read-only SELECT against job_search.db for the shell cycle scripts; exit 1 (and say why) when it fails.

    python scripts/db_query.py "SELECT id FROM jobs LIMIT 3"            # first column, one value per line
    python scripts/db_query.py --table "SELECT id, title FROM jobs"     # all columns, tab-separated

`sqlite3 -readonly` can fail intermittently on a WAL database ("unable to open database file (14)") once the last
writer has removed the -wal/-shm files, and a script that reads its empty output as "no candidates" then does nothing
without saying why. This opens the database normally with `PRAGMA query_only`, so it can recreate those files but can
never write a row.
"""
import sqlite3
import sys
from pathlib import Path
from typing import List, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tools.db import resolve_db_path  # noqa: E402


def main(argv: Optional[List[str]] = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    table = "--table" in argv
    sql = next((a for a in argv if a != "--table"), "")
    if not sql.lstrip().upper().startswith(("SELECT", "WITH")):
        print("db_query: only SELECT/WITH queries are allowed", file=sys.stderr)
        return 1
    try:
        conn = sqlite3.connect(str(resolve_db_path()), timeout=30)
        conn.execute("PRAGMA query_only = ON")
        rows = conn.execute(sql).fetchall()
        conn.close()
    except sqlite3.Error as exc:
        print(f"db_query: {exc}", file=sys.stderr)
        return 1
    for row in rows:
        if table:
            print("\t".join("" if v is None else str(v) for v in row))
        else:
            print("" if row[0] is None else row[0])
    return 0


if __name__ == "__main__":
    sys.exit(main())
