#!/usr/bin/env bash
# Install and start cloudflared on the host. Run as root, after the admin account
# exists. The restore clone never runs this. Safe to run twice.
set -euo pipefail

SOURCE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v cloudflared >/dev/null; then
    install -d -m 0755 /usr/share/keyrings
    curl -fsSL https://pkg.cloudflare.com/cloudflare-main.gpg -o /usr/share/keyrings/cloudflare-main.gpg
    echo "deb [signed-by=/usr/share/keyrings/cloudflare-main.gpg] https://pkg.cloudflare.com/cloudflared any main" \
        >/etc/apt/sources.list.d/cloudflared.list
    apt-get update -qq
    apt-get install -y -qq cloudflared
fi
install -d /usr/local/lib/deerflow
install -m 0755 "$SOURCE/cloudflared-config.sh" "$SOURCE/start-guard.sh" "$SOURCE/check_ingress.py" /usr/local/lib/deerflow/
install -m 0644 "$SOURCE/deerflow-cloudflared.service" /etc/systemd/system/
systemctl daemon-reload
systemctl enable deerflow-cloudflared
systemctl restart deerflow-cloudflared
