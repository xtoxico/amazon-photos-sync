#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
[ -f "${BASE_DIR}/.env" ] && set -a && source "${BASE_DIR}/.env" && set +a

export TZ="${TZ:-Europe/Madrid}"
DATA_DIR="${BASE_DIR}/data"
LOG_FILE="${DATA_DIR}/sync.log"
LOCK_FILE="/tmp/amazon-photos-sync.lock"
PHOTOS_HOST_DIR="${PHOTOS_HOST_DIR:?Define PHOTOS_HOST_DIR in .env}"
PHOTOS_SUBDIR="${PHOTOS_SUBDIR:-}"
REMOTE_ROOT_FOLDER="${REMOTE_ROOT_FOLDER:-Photos}"
AMAZON_TLD="${AMAZON_TLD:-es}"
MAX_FILES="${MAX_FILES:-4000}"
MAX_GB="${MAX_GB:-35}"
DOCKER_USER="${DOCKER_USER:-$(id -u):$(id -g)}"

if [ -n "$PHOTOS_SUBDIR" ]; then
  CONTAINER_PHOTOS_ROOT="/photos_root/${PHOTOS_SUBDIR#/}"
else
  CONTAINER_PHOTOS_ROOT="/photos_root"
fi

mkdir -p "$DATA_DIR"

if [ -f "$LOG_FILE" ] && [ "$(stat -c%s "$LOG_FILE")" -gt 20971520 ]; then
  mv "$LOG_FILE" "${LOG_FILE}.1"
fi

exec 9>"$LOCK_FILE"
if ! flock -n 9; then
  echo "$(date '+%F %T') [INFO] Ya hay una sincronización de amazon-photos-sync en curso; saliendo." >> "$LOG_FILE"
  exit 0
fi

{
  echo "============================================================"
  echo "$(date '+%F %T') [INFO] Iniciando amazon-photos-sync (max-files=${MAX_FILES}, max-gb=${MAX_GB})"

  # 1. Auto-verificación / renovación headless de cookies (0 MB RAM al terminar)
  if docker image inspect amazon-photos-auth:latest >/dev/null 2>&1; then
    if ! docker run --rm \
      --name amazon-photos-auth-refresh \
      --user "${DOCKER_USER}" \
      --shm-size=512m \
      -e HOME=/tmp \
      -e TZ="${TZ}" \
      -e AMAZON_TLD="${AMAZON_TLD}" \
      -v "${DATA_DIR}:/data" \
      amazon-photos-auth:latest refresh; then
      echo "$(date '+%F %T') [ERROR] No se pudo validar/renovar la sesión. Ejecuta ./start-login.sh."
      exit 41
    fi
  fi

  # 2. Subida incremental (JPG + RAW, sin vídeos)
  docker run --rm \
    --name amazon-photos-sync-run \
    --user "${DOCKER_USER}" \
    -e HOME=/tmp \
    -e TZ="${TZ}" \
    -e PHOTOS_ROOT="${CONTAINER_PHOTOS_ROOT}" \
    -e REMOTE_ROOT_FOLDER="${REMOTE_ROOT_FOLDER}" \
    -v "${PHOTOS_HOST_DIR}:/photos_root:ro" \
    -v "${DATA_DIR}:/data" \
    --tmpfs /tmp:size=1G,mode=1777 \
    amazon-photos-sync:latest \
    --max-files "${MAX_FILES}" \
    --max-gb "${MAX_GB}" \
    "$@"
  echo "$(date '+%F %T') [INFO] Finalizado amazon-photos-sync"
} >> "$LOG_FILE" 2>&1
