#!/bin/sh
# 守护：定时探测 nginx 前端与后端健康；异常时自动拉起，避免追剧/同步长任务后前端假死。
set -eu

BACKEND_URL="${WATCHDOG_BACKEND_URL:-http://127.0.0.1:8000/api/health}"
FRONTEND_URL="${WATCHDOG_FRONTEND_URL:-http://127.0.0.1:5115/}"
INTERVAL_SEC="${WATCHDOG_INTERVAL_SEC:-20}"
FAIL_THRESHOLD="${WATCHDOG_FAIL_THRESHOLD:-3}"

backend_fail=0
frontend_fail=0

log() {
  echo "[watchdog] $(date '+%Y-%m-%d %H:%M:%S') $*"
}

check_url() {
  url="$1"
  # busybox wget；失败返回非 0
  wget -q -O /dev/null --timeout=5 "$url" 2>/dev/null
}

restart_prog() {
  name="$1"
  log "restarting $name"
  supervisorctl -c /etc/supervisord.conf restart "$name" || true
}

log "started interval=${INTERVAL_SEC}s backend=${BACKEND_URL} frontend=${FRONTEND_URL}"

while true; do
  sleep "$INTERVAL_SEC"

  if check_url "$BACKEND_URL"; then
    backend_fail=0
  else
    backend_fail=$((backend_fail + 1))
    log "backend unhealthy fail=${backend_fail}/${FAIL_THRESHOLD}"
    if [ "$backend_fail" -ge "$FAIL_THRESHOLD" ]; then
      restart_prog uvicorn
      backend_fail=0
      sleep 3
    fi
  fi

  if check_url "$FRONTEND_URL"; then
    frontend_fail=0
  else
    frontend_fail=$((frontend_fail + 1))
    log "frontend/nginx unhealthy fail=${frontend_fail}/${FAIL_THRESHOLD}"
    if [ "$frontend_fail" -ge "$FAIL_THRESHOLD" ]; then
      restart_prog nginx
      frontend_fail=0
      sleep 2
    fi
  fi
done
