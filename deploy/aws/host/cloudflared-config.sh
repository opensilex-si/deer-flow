#!/usr/bin/env bash
# Write the connector config and credential from SSM into /run at each start, so
# that neither is stored on a volume.
set -euo pipefail
umask 077

RUN_DIR=${RUN_DIR:-/run/cloudflared}
export AWS_DEFAULT_REGION=${AWS_DEFAULT_REGION:-us-east-1}

parameter() {
    aws ssm get-parameter --name "/deerflow/$1" --with-decryption --query Parameter.Value --output text
}

tunnel_id=$(parameter tunnel-id)
team=$(parameter access-team)
audience=$(parameter access-aud)
hostname=$(parameter hostname)
credentials=$(parameter tunnel-credentials)
for value in "$tunnel_id" "$team" "$audience" "$hostname" "$credentials"; do
    [ -n "$value" ] || { echo "an SSM parameter is empty" >&2; exit 1; }
done

mkdir -p "$RUN_DIR"
printf '%s' "$credentials" >"$RUN_DIR/credentials.json"
cat >"$RUN_DIR/config.yml" <<YAML
tunnel: "$tunnel_id"
credentials-file: $RUN_DIR/credentials.json
ingress:
  - hostname: "$hostname"
    service: http://127.0.0.1:2026
    originRequest:
      access:
        required: true
        teamName: "$team"
        audTag: ["$audience"]
  - service: http_status:404
YAML
