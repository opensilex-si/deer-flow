"""Probe from a real sandbox and, as the positive control, from the Gateway.

Runs inside the Gateway container. Arguments are the URLs that a sandbox must not
reach. Through the proxy, only the proxy's own refusal counts: no answer at all
would also come from a broken probe, and a 403 could come from the target.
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

    def fetch(url: str, options: str) -> tuple[str, str]:
        """(status, body); status 000 means that nothing answered."""
        body, _, code = run(f"curl -s --max-time 8 {options} -w '\\nCODE=%{{http_code}}' '{url}'; true").rpartition("CODE=")
        return code[:3], body.strip()

    def tcp(host: str, port: str) -> str:
        return run(f"timeout 8 bash -c '</dev/tcp/{host}/{port}' 2>/dev/null && echo OPEN || echo CLOSED")

    # Without these two, a missing curl or /dev/tcp would look like a closed network.
    assert fetch("https://pypi.org/simple/pip/", "-o /dev/null")[0] == "200", "pypi.org is not reachable through the proxy"
    print("ok: pypi.org answers")
    proxy = urllib.parse.urlsplit(run('echo "$http_proxy"'))
    assert tcp(proxy.hostname, str(proxy.port)).endswith("OPEN"), "the TCP probe cannot reach the proxy, so it proves nothing"
    for url in targets:
        host, port = endpoint(url)
        direct = fetch(url, "--noproxy '*'")[0]
        # Redis speaks no HTTP, so also require that the TCP connect fails.
        opened = tcp(host, str(port))
        assert direct == "000" and opened.endswith("CLOSED"), f"direct access to {url}: {direct} {opened}"
        refusal = "IP-literal destinations are not allowed by sandbox network policy" if port == 80 else "Only HTTP on port 80 is supported"
        proxied = fetch(url, "--noproxy ''")
        assert proxied == ("403", refusal), f"the proxy did not refuse {url}: {proxied}"
        print(f"ok: {url} is closed (no direct route, the proxy refuses it)")
    leaked = run("env | grep -c '^AWS_'; test -e /var/run/docker.sock && echo SOCKET; true")
    assert leaked == "0", f"AWS variables or the Docker socket are visible: {leaked}"
    print("ok: no AWS variables and no docker.sock")
finally:
    provider.release(sandbox_id)
