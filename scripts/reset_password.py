"""Set a new password for a console account, on the machine that holds the database.

  python scripts/reset_password.py <username> [--db poc.db]

The new password is typed twice and never shown. The account is enabled again if it was disabled. The server need
not be restarted; if the account was locked after wrong passwords, wait 10 minutes before signing in.
"""
from __future__ import annotations

import argparse
import getpass
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from vrm.console.accounts import hash_password, MIN_PASSWORD  # noqa: E402
from vrm.core.store import Store  # noqa: E402


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("username")
    p.add_argument("--db", default=os.environ.get("VRM_DB", "poc.db"), help="database file (default: VRM_DB or poc.db)")
    args = p.parse_args()
    if not Path(args.db).exists():
        sys.exit(f"No database at {args.db}.")
    store = Store(args.db)
    row = store.get_user(args.username.strip().lower())
    if not row:
        names = ", ".join(u["username"] for u in store.users()) or "none yet (use first-time setup in the console)"
        sys.exit(f"No account '{args.username}'. Accounts: {names}")
    password = getpass.getpass(f"New password for {row['username']} (at least {MIN_PASSWORD} characters): ")
    if getpass.getpass("Type it again: ") != password:
        sys.exit("The two passwords differ. Nothing was changed.")
    if len(password) < MIN_PASSWORD or row["username"] in password.lower():
        sys.exit(f"Use at least {MIN_PASSWORD} characters, without the username. Nothing was changed.")
    store.update_user(row["username"], password_hash=hash_password(password), disabled=0,
                      password_changed_at=datetime.now(timezone.utc).isoformat())
    print(f"Password changed. Sign in to the console as '{row['username']}'.")


if __name__ == "__main__":
    main()
