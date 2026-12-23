#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "${BASE_DIR}/.env" ] && set -a && source "${BASE_DIR}/.env" && set +a

DATA_DIR="${BASE_DIR}/data"
LAN_BIND_IP="${LAN_BIND_IP:-127.0.0.1}"
NOVNC_PORT="${NOVNC_PORT:-6080}"
AMAZON_TLD="${AMAZON_TLD:-es}"
DOCKER_USER="${DOCKER_USER:-$(id -u):$(id -g)}"
TZ="${TZ:-Europe/Madrid}"
TIMEOUT_MIN="${TIMEOUT_MIN:-20}"

mkdir -p "${DATA_DIR}/chrome_profile"
chmod 700 "${DATA_DIR}/chrome_profile"

# Stop any previous login container cleanly
docker rm -f amazon-photos-login >/dev/null 2>&1 || true

echo "Levantando contenedor temporal noVNC (se cerrará solo al guardar la sesión o tras ${TIMEOUT_MIN} min)..."
echo "URL: http://${LAN_BIND_IP}:${NOVNC_PORT}/vnc.html?autoconnect=true&resize=scale"

docker run --rm -d \
  --name amazon-photos-login \
  --user "${DOCKER_USER}" \
  --shm-size=512m \
  -e HOME=/tmp \
  -e TZ="${TZ}" \
  -e AMAZON_TLD="${AMAZON_TLD}" \
  -e LAN_BIND_IP="${LAN_BIND_IP}" \
  -e NOVNC_PORT="${NOVNC_PORT}" \
  -p "${LAN_BIND_IP}:${NOVNC_PORT}:6080" \
  -v "${DATA_DIR}:/data" \
  amazon-photos-auth:latest \
  login --timeout "${TIMEOUT_MIN}" >/dev/null

echo "Contenedor amazon-photos-login iniciado. Sigue los logs con: docker logs -f amazon-photos-login"
