"""Probe from a real sandbox and, as the positive control, from the Gateway.

Runs inside the Gateway container. Arguments are the URLs that a sandbox must not
reach. Any HTTP answer from a target fails, including 401. The proxy's own
refusal is 403.
"""

import socket
import sys
import urllib.parse

from deerflow.sandbox.sandbox_provider import get_sandbox_provider


def endpoint(url: str) -> tuple[str, int]:
    parts = urllib.parse.urlsplit(url)
    return parts.hostname, parts.port or 80


targets = sys.argv[1:]
for url in targets:
    socket.create_connection(endpoint(url), timeout=5).close()
    print(f"ok: positive control, the Gateway reaches {url}")

provider = get_sandbox_provider()
sandbox_id = provider.acquire("accept-probe", user_id="accept")
try:
    sandbox = provider.get(sandbox_id)

    def run(command: str) -> str:
        return sandbox.execute_command(command).strip()

    def status(url: str, options: str) -> str:
        return run(f"curl -s -o /dev/null --max-time 8 {options} -w 'CODE=%{{http_code}}' '{url}'; true").rsplit("CODE=", 1)[-1][:3]

    # Without this, a missing curl would look like a closed network.
    assert status("https://pypi.org/simple/pip/", "") == "200", "pypi.org is not reachable through the proxy"
    print("ok: pypi.org answers")
    for url in targets:
        direct = status(url, "--noproxy '*'")
        proxied = status(url, "--noproxy ''")
        # Redis speaks no HTTP, so also require that the TCP connect fails.
        host, port = endpoint(url)
        opened = run(f"timeout 8 bash -c '</dev/tcp/{host}/{port}' 2>/dev/null && echo OPEN || echo CLOSED")
        assert direct == "000" and opened.endswith("CLOSED"), f"direct access to {url}: {direct} {opened}"
        assert proxied in {"000", "403"}, f"proxied access to {url}: {proxied}"
        print(f"ok: {url} is closed (direct {direct}, proxied {proxied})")
    leaked = run("env | grep -c '^AWS_'; test -e /var/run/docker.sock && echo SOCKET; true")
    assert leaked == "0", f"AWS variables or the Docker socket are visible: {leaked}"
    print("ok: no AWS variables and no docker.sock")
finally:
    provider.release(sandbox_id)
