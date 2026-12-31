#!/usr/bin/env python3
"""email_domain.py <domain> — fail unless it is one domain name.

lib.sh runs it before a deploy changes anything, host/setup.sh before it touches
the host, and render_config.py before it writes the list of allowed domains.
"""

import re
import sys

_DOMAIN = re.compile(r"([A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z]{2,63}")
# RFC 1035 limits a name to 255 octets on the wire, 253 characters as written.
_MAX_LENGTH = 253


def check(domain: str) -> None:
    if len(domain) > _MAX_LENGTH or not _DOMAIN.fullmatch(domain):
        raise ValueError("ALLOWED_EMAIL_DOMAIN must be the one email domain whose users may have accounts")


if __name__ == "__main__":
    try:
        check(sys.argv[1] if len(sys.argv) > 1 else "")
    except ValueError as error:
        sys.exit(str(error))
