import argparse
import json
import sqlite3
from pathlib import Path

from app.services.database_backup import backup_database


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Create a verified SQLite snapshot without overwriting files.")
    parser.add_argument("--source", type=Path, help="Defaults to the configured STUDIO_DB_PATH.")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    source = args.source
    if source is None:
        from app.database import DB_PATH
        source = DB_PATH
    try:
        counts = backup_database(source, args.output)
    except (OSError, ValueError, sqlite3.Error):
        print("Backup failed. Check the source, destination, database integrity, and file permissions.")
        return 1
    print(json.dumps({"backup_created": True, "row_counts": counts}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
