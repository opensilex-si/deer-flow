#!/usr/bin/env bash
# Prepare the host and start DeerFlow from the checkout this file is in. Run as
# root. Safe to run twice.
#
#   setup.sh <data-volume-id>
set -euo pipefail

VOLUME_ID=${1:?usage: setup.sh <data-volume-id>}
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../.." && pwd)"
export AWS_DEFAULT_REGION=${AWS_DEFAULT_REGION:-us-east-1}
export DEBIAN_FRONTEND=noninteractive

# ── Data volume ──────────────────────────────────────────────────────────────
device="/dev/disk/by-id/nvme-Amazon_Elastic_Block_Store_${VOLUME_ID/-/}"
for _ in $(seq 60); do
    [ -e "$device" ] && break
    sleep 2
done
[ -e "$device" ] || { echo "data volume $VOLUME_ID is not attached" >&2; exit 1; }
if ! blkid "$device" >/dev/null; then
    mkfs.ext4 -L deerflow-data "$device"
fi
uuid=$(blkid -s UUID -o value "$device")
if ! grep -q " /data " /etc/fstab; then
    echo "UUID=$uuid /data ext4 defaults,nofail 0 2" >>/etc/fstab
fi
mkdir -p /data
mountpoint -q /data || mount /data
[ "$(findmnt -n -o UUID /data)" = "$uuid" ] || { echo "/data is not volume $VOLUME_ID" >&2; exit 1; }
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

# ── Config ───────────────────────────────────────────────────────────────────
parameter() {
    aws ssm get-parameter --name "/deerflow/$1" --query Parameter.Value --output text
}
sonnet=$(parameter sonnet-profile-arn)
haiku=$(parameter haiku-profile-arn)
python3 "$REPO/deploy/aws/render_config.py" \
    --base "$REPO/config.example.yaml" \
    --overlay "$REPO/deploy/aws/config.overlay.yaml" \
    --out /data/config/config.yaml \
    --set "SONNET_PROFILE_ARN=$sonnet" --set "HAIKU_PROFILE_ARN=$haiku"
printf 'DEER_FLOW_ENV=production\nGATEWAY_ENABLE_DOCS=false\n' >/data/config/deerflow.env

# ── Sandbox images, then the stack ───────────────────────────────────────────
docker build -q -t deer-flow-sandbox-network-proxy:local -f "$REPO/docker/sandbox-network-proxy/Dockerfile" "$REPO"
docker pull -q "$(python3 -c 'import yaml; print(yaml.safe_load(open("/data/config/config.yaml"))["sandbox"]["image"])')"
export REPO
bash "$REPO/deploy/aws/host/compose.sh"
curl -fsS --retry 30 --retry-delay 5 --retry-all-errors http://127.0.0.1:2026/health/ready >/dev/null
echo "DeerFlow is up on 127.0.0.1:2026"
