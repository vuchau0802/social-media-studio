import argparse
import json
import sqlite3
from pathlib import Path

from app.services.database_backup import verify_backup


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Restore into temporary storage and verify without starting workers.")
    parser.add_argument("--backup", type=Path, required=True)
    parser.add_argument("--verify-tokens", action="store_true", help="Check tokens using the configured encryption key.")
    args = parser.parse_args(argv)
    try:
        cipher = None
        if args.verify_tokens:
            from app.config import load_token_cipher
            cipher = load_token_cipher()
        result = verify_backup(args.backup, cipher=cipher)
    except (OSError, ValueError, sqlite3.Error):
        print("Restore verification failed. Check the backup integrity and encryption configuration.")
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
