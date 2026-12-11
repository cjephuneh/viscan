"""Token management for the admin. Run inside the container:

  docker exec viscan-train python -m viscan_train_server.admin create-token alice
  docker exec viscan-train python -m viscan_train_server.admin create-token me --admin
  docker exec viscan-train python -m viscan_train_server.admin list-tokens
  docker exec viscan-train python -m viscan_train_server.admin revoke-token alice
"""

import argparse
import os
import sqlite3
import sys
import time
from pathlib import Path

from .store import Store


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    create = sub.add_parser("create-token", help="make a token for a trainer (shown once)")
    create.add_argument("name")
    create.add_argument("--admin", action="store_true", help="can upload datasets and pick images")
    sub.add_parser("list-tokens")
    revoke = sub.add_parser("revoke-token")
    revoke.add_argument("name")
    args = parser.parse_args()

    store = Store(Path(os.environ.get("VT_DATA_ROOT", "/srv/viscan-train")) / "state.db")
    if args.command == "create-token":
        try:
            secret = store.create_token(args.name, admin=args.admin)
        except sqlite3.IntegrityError:
            sys.exit(f"A token named {args.name!r} already exists. Revoke it or pick another name.")
        print(f"Token for {args.name}{' (admin)' if args.admin else ''}. It is shown only once:\n\n{secret}\n")
    elif args.command == "list-tokens":
        for row in store.list_tokens():
            state = "revoked " + time.strftime("%F", time.localtime(row["revoked_at"])) if row["revoked_at"] else "active"
            print(f"{row['name']:<24} {'admin' if row['admin'] else 'trainer':<8} {state}")
    elif args.command == "revoke-token":
        print("revoked" if store.revoke_token(args.name) else "no active token with that name")


if __name__ == "__main__":
    main()
