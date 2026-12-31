"""The connector may serve exactly one hostname, behind exactly one Access check.

usage: check_ingress.py <config.yml> <hostname> <team> <audience>
"""

import sys

import yaml

path, hostname, team, audience = sys.argv[1:]
with open(path, encoding="utf-8") as handle:
    rules = yaml.safe_load(handle)["ingress"]
expected = [
    {
        "hostname": hostname,
        "service": "http://127.0.0.1:2026",
        "originRequest": {"access": {"required": True, "teamName": team, "audTag": [audience]}},
    },
    {"service": "http_status:404"},
]
if not (hostname and team and audience) or rules != expected:
    sys.exit("the connector config does not require an Access token for this application alone")
