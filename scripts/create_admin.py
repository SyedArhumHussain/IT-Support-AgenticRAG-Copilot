"""Create a staff account for the operations dashboard. The password is typed, never passed
on the command line. Later accounts can be added in the dashboard under Settings.

    uv run python scripts/create_admin.py --email you@example.com --name "Your Name"
"""

from __future__ import annotations

import argparse
import getpass
import sys

from pydantic import ValidationError

from it_copilot.core import database
from it_copilot.operations.schemas import UserIn
from it_copilot.services import admin_service
from it_copilot.services.ticket_service import ServiceError


def main() -> int:
    parser = argparse.ArgumentParser(description="Create a dashboard account.")
    parser.add_argument("--email", required=True)
    parser.add_argument("--name", required=True)
    parser.add_argument(
        "--role", default="admin", choices=["admin", "it_support", "approver", "viewer"]
    )
    args = parser.parse_args()
    if not database.is_configured():
        print("DATABASE_URL is not set.", file=sys.stderr)
        return 1
    password = getpass.getpass("Password (at least 12 characters): ")
    if password != getpass.getpass("Repeat password: "):
        print("The passwords do not match.", file=sys.stderr)
        return 1
    try:
        user = UserIn(email=args.email, name=args.name, role=args.role, password=password)
        with database.transaction() as session:
            admin_service.create_user(session, **user.model_dump())
    except ValidationError as exc:
        for problem in exc.errors(include_input=False):
            print(f"{problem['loc'][0]}: {problem['msg']}", file=sys.stderr)
        return 1
    except ServiceError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    print(f"Created {args.role} account for {user.email}.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
