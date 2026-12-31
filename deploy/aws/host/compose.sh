#!/usr/bin/env bash
# Run scripts/deploy.sh with the host's paths. Usage: compose.sh [build|start|down]
set -euo pipefail

REPO=${REPO:-/opt/deer-flow}
export DEER_FLOW_HOME=/data/deer-flow
export DEER_FLOW_CONFIG_PATH=/data/config/config.yaml
export DEER_FLOW_EXTENSIONS_CONFIG_PATH=/data/config/extensions_config.json
export DEER_FLOW_COMPOSE_ENV_FILE=/data/config/deerflow.env
export DEER_FLOW_COMPOSE_OVERRIDE="$REPO/deploy/aws/compose.override.yaml"
export UV_EXTRAS=bedrock
exec bash "$REPO/scripts/deploy.sh" "$@"
