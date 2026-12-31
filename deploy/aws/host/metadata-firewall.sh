#!/usr/bin/env bash
# Only the Gateway container may reach instance metadata. Runs before Docker on
# every boot. Safe to run twice.
set -euo pipefail

GATEWAY_IP=172.30.0.200
METADATA=169.254.169.254/32
CHAIN=DEERFLOW-METADATA

iptables -N DOCKER-USER 2>/dev/null || true
iptables -N "$CHAIN" 2>/dev/null || true
iptables -F "$CHAIN"
iptables -A "$CHAIN" -s "$GATEWAY_IP/32" -j RETURN
iptables -A "$CHAIN" -j DROP
iptables -C DOCKER-USER -d "$METADATA" -j "$CHAIN" 2>/dev/null ||
    iptables -I DOCKER-USER -d "$METADATA" -j "$CHAIN"
