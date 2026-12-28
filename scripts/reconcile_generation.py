"""Resolve an uncertain generation cost after checking provider billing."""
import argparse

from app.database import init_db
from app.repositories.generation_recovery import reconcile_generation_cost


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--usage-id", type=int, required=True)
    parser.add_argument("--actual-micro-usd", type=int, required=True)
    parser.add_argument("--reason", required=True)
    args = parser.parse_args()
    init_db()
    reconcile_generation_cost(args.usage_id, args.actual_micro_usd, args.reason)
    print("Verified generation cost recorded; attempt limits remain unchanged.")


if __name__ == "__main__":
    main()
