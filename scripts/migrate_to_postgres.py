"""One time: copy the SQLite database into the PostgreSQL named by DATABASE_URL, then compare them row by row.
The SQLite file is only read; it stays where it is.

    python -m scripts.migrate_to_postgres [path/to/app.db]
"""

import sys
from pathlib import Path

from sqlalchemy import create_engine

from backend.config import DATA_DIR
from backend.db import engine, init_db
from backend.dbcopy import copy_database, differences


def main() -> int:
    source_file = Path(sys.argv[1]) if len(sys.argv) > 1 else DATA_DIR / "app.db"
    if engine.dialect.name != "postgresql":
        print("DATABASE_URL does not point to PostgreSQL: nothing to do.")
        return 1
    if not source_file.is_file():
        print(f"No SQLite database at {source_file}")
        return 1
    source = create_engine(f"sqlite:///{source_file}")
    counts = copy_database(source, engine)
    for table, n in counts.items():
        print(f"  {table:18} {n}")
    problems = differences(source, engine)
    if problems:
        print("NOT THE SAME:", *problems, sep="\n  ")
        return 2
    init_db()  # the same small fix-ups every start runs
    print(f"Copied {sum(counts.values())} rows; both databases hold the same data.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
