"""Check that the running site refuses self-registration, without risking an account.

Usage: check_register.py <site url> <database>

The request uses an existing admin's address. A site that is still open answers
"already registered" and creates nothing.
"""

import json
import secrets
import sqlite3
import sys
import urllib.error
import urllib.request


def main(site: str, database: str) -> int:
    row = sqlite3.connect(f"file:{database}?mode=ro", uri=True).execute("select email from users where system_role = 'admin' limit 1").fetchone()
    if row is None:
        print("FAIL: no admin account to test registration with", file=sys.stderr)
        return 1
    body = json.dumps({"email": row[0], "password": secrets.token_urlsafe(24)}).encode()
    request = urllib.request.Request(f"{site}/api/v1/auth/register", data=body, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            status, answer = response.status, response.read()
    except urllib.error.HTTPError as error:
        status, answer = error.code, error.read()
    try:
        code = json.loads(answer)["detail"]["code"]
    except (ValueError, KeyError, TypeError):
        code = None
    if (status, code) != (403, "registration_disabled"):
        print(f"FAIL: registration is not refused: HTTP {status} {code}", file=sys.stderr)
        return 1
    print("ok: the site refuses self-registration")
    return 0


if __name__ == "__main__":
    sys.exit(main(*sys.argv[1:]))
