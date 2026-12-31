#!/usr/bin/env bash
# Prepare the host and start DeerFlow from the checkout this file is in. Run as
# root. Safe to run twice.
#
#   ALLOWED_EMAIL_DOMAIN=<domain> [KNOWLEDGE_REPO=<owner/name>] setup.sh <data-volume-id> [initialize]
set -euo pipefail

VOLUME_ID=${1:?usage: setup.sh <data-volume-id>}
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
export AWS_DEFAULT_REGION=${AWS_DEFAULT_REGION:-us-east-1}
export DEBIAN_FRONTEND=noninteractive

# First, so that a bad value changes nothing on the host.
python3 "$REPO/deploy/aws/email_domain.py" "${ALLOWED_EMAIL_DOMAIN:-}"

bash "$REPO/deploy/aws/host/prepare-volume.sh" "$VOLUME_ID" "${2:-}"
mkdir -p /data/deer-flow /data/docker /data/config
touch /data/config/.deerflow-data

# ── Metadata firewall, then Docker on the data volume ────────────────────────
apt-get update -qq
apt-get install -y -qq ca-certificates curl git iptables python3-yaml
install -d /usr/local/lib/deerflow /etc/docker /etc/systemd/system/docker.service.d
install -m 0755 "$REPO/deploy/aws/host/metadata-firewall.sh" /usr/local/lib/deerflow/
install -m 0644 "$REPO/deploy/aws/host/deerflow-metadata-firewall.service" /etc/systemd/system/
cat >/etc/systemd/system/docker.service.d/deerflow.conf <<'UNIT'
[Unit]
Requires=deerflow-metadata-firewall.service
After=deerflow-metadata-firewall.service
RequiresMountsFor=/data
UNIT
# The containerd image store ignores data-root and would fill the root disk.
echo '{"data-root": "/data/docker", "features": {"containerd-snapshotter": false}, "log-driver": "json-file", "log-opts": {"max-size": "20m", "max-file": "5"}}' \
    >/etc/docker/daemon.json
systemctl daemon-reload
systemctl enable --now deerflow-metadata-firewall
if ! command -v docker >/dev/null; then
    install -d -m 0755 /etc/apt/keyrings
    curl -fsSL https://download.docker.com/linux/ubuntu/gpg -o /etc/apt/keyrings/docker.asc
    # shellcheck disable=SC1091 # exists on the host
    echo "deb [arch=arm64 signed-by=/etc/apt/keyrings/docker.asc] https://download.docker.com/linux/ubuntu $(. /etc/os-release && echo "$VERSION_CODENAME") stable" \
        >/etc/apt/sources.list.d/docker.list
    apt-get update -qq
    apt-get install -y -qq docker-ce docker-ce-cli containerd.io docker-buildx-plugin docker-compose-plugin
fi
systemctl enable --now docker
command -v aws >/dev/null || snap install aws-cli --classic

# Before the config names the mount and before the stack can start a sandbox.
python3 "$REPO/deploy/aws/host/knowledge_mount.py" /var/lib/deerflow-knowledge

# ── Config ───────────────────────────────────────────────────────────────────
parameter() {
    aws ssm get-parameter --name "/deerflow/$1" --query Parameter.Value --output text
}
model_arns=$(parameter model-arns)
python3 "$REPO/deploy/aws/render_config.py" \
    --base "$REPO/config.example.yaml" \
    --overlay "$REPO/deploy/aws/config.overlay.yaml" \
    --out /data/config/config.yaml \
    --set "ALLOWED_EMAIL_DOMAIN=${ALLOWED_EMAIL_DOMAIN:-}" \
    --set "KNOWLEDGE_REPO=${KNOWLEDGE_REPO:-}" \
    --model-arns "$model_arns"
printf 'DEER_FLOW_ENV=production\nGATEWAY_ENABLE_DOCS=false\n' >/data/config/deerflow.env

# ── Sandbox images, then the stack ───────────────────────────────────────────
docker build -q -t deer-flow-sandbox-network-proxy:local -f "$REPO/docker/sandbox-network-proxy/Dockerfile" "$REPO"
docker pull -q "$(python3 -c 'import yaml; print(yaml.safe_load(open("/data/config/config.yaml"))["sandbox"]["image"])')"
export REPO
bash "$REPO/deploy/aws/host/compose.sh"
# `localhost`, because nginx redirects a GET for 127.0.0.1 and curl -f accepts
# the redirect without reaching the gateway.
status=$(curl -fsS --retry 30 --retry-delay 5 --retry-all-errors -o /dev/null -w '%{http_code}' http://localhost:2026/health/ready)
[ "$status" = 200 ] || { echo "the gateway is not ready: HTTP $status" >&2; exit 1; }
echo "DeerFlow is up on localhost:2026"
