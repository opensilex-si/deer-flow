"""CLI tool to add one regular user, for deployments with registration closed.

Usage:
    python -m app.gateway.auth.create_user --email someone@example.com

The email's domain must be listed in ``auth.local.allowed_email_domains``.
The first password goes to a 0600 file and is never printed. The user has to
change it at first login.
"""

from __future__ import annotations

import argparse
import asyncio
import secrets
import sys

from pydantic import EmailStr, TypeAdapter, ValidationError

from app.gateway.auth.credential_file import write_user_credentials
from app.gateway.auth.local_provider import LocalAuthProvider
from app.gateway.auth.repositories.sqlite import SQLiteUserRepository


def _domain_allowed(email: str, allowed: list[str]) -> bool:
    domain = email.rpartition("@")[2]
    # ASCII only: lowercasing maps a few other characters onto ASCII letters.
    return domain.isascii() and domain.lower() in {entry.strip().lower() for entry in allowed}


async def _run(email: str) -> int:
    from deerflow.config import get_app_config
    from deerflow.persistence.engine import close_engine, get_session_factory, init_engine_from_config

    config = get_app_config()
    allowed = config.auth.local.allowed_email_domains
    if not allowed:
        print("Error: auth.local.allowed_email_domains is empty, so no user can be added.", file=sys.stderr)
        return 1
    try:
        email = TypeAdapter(EmailStr).validate_python(email.strip())
    except ValidationError:
        print(f"Error: '{email}' is not an email address.", file=sys.stderr)
        return 1
    if not _domain_allowed(email, allowed):
        print(f"Error: the domain of '{email}' is not in auth.local.allowed_email_domains.", file=sys.stderr)
        return 1

    await init_engine_from_config(config.database)
    try:
        session_factory = get_session_factory()
        if session_factory is None:
            print("Error: persistence engine not available (check config.database).", file=sys.stderr)
            return 1
        provider = LocalAuthProvider(SQLiteUserRepository(session_factory))
        if await provider.get_user_by_email(email) is not None:
            print(f"Error: '{email}' already exists and was not changed.", file=sys.stderr)
            return 1

        password = secrets.token_urlsafe(16)
        # Written before the account, so no account can exist without its password.
        path = write_user_credentials(email, password)
        try:
            await provider.create_user(email=email, password=password, needs_setup=True)
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        print(f"User added: {email}")
        print(f"Credentials written to: {path} (mode 0600)")
        print("The first login asks for a new password.")
        return 0
    finally:
        await close_engine()


def main() -> None:
    parser = argparse.ArgumentParser(description="Add a regular user")
    parser.add_argument("--email", required=True)
    args = parser.parse_args()
    sys.exit(asyncio.run(_run(args.email)))


if __name__ == "__main__":
    main()
