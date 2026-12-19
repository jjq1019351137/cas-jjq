# ---------- frontend build ----------
FROM node:22-alpine AS frontend-builder
WORKDIR /fe
RUN corepack enable
COPY frontend/package.json frontend/pnpm-lock.yaml frontend/pnpm-workspace.yaml /fe/
RUN pnpm install --frozen-lockfile
COPY frontend/ /fe/
RUN pnpm build

# ---------- backend deps ----------
FROM python:3.13-alpine AS backend-builder
WORKDIR /app
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1
RUN apk add --no-cache build-base libffi-dev openssl-dev
COPY backend/requirements.txt /app/backend/requirements.txt
RUN pip install --no-cache-dir -r /app/backend/requirements.txt \
    && pip uninstall -y pip \
    && find /usr/local -type d -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true
COPY backend/ /app/backend/

# ---------- runtime (nginx + uvicorn + watchdog) ----------
FROM python:3.13-alpine
ARG BUILD_SHA
ARG BUILD_TAG
ENV BUILD_SHA=$BUILD_SHA \
    BUILD_TAG=$BUILD_TAG \
    TZ=Asia/Shanghai \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

RUN apk add --no-cache nginx supervisor tzdata ca-certificates libffi openssl wget \
    && ln -sf /usr/share/zoneinfo/Asia/Shanghai /etc/localtime \
    && mkdir -p /run/nginx /var/log/supervisor /var/log/nginx /app/backend/data

COPY --from=backend-builder /usr/local /usr/local
COPY --from=backend-builder /app/backend /app/backend
COPY --from=frontend-builder /fe/dist /usr/share/nginx/html
# Alpine nginx 默认 include /etc/nginx/http.d/*.conf；完整 http{} 配置覆盖主配置
COPY default /etc/nginx/nginx.conf
COPY docker/supervisord.conf /etc/supervisord.conf
COPY docker/watchdog.sh /app/docker/watchdog.sh
RUN chmod +x /app/docker/watchdog.sh

ENV TZ="Asia/Shanghai"

EXPOSE 5115
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD wget -q -O /dev/null http://127.0.0.1:5115/healthz && wget -q -O /dev/null http://127.0.0.1:8000/api/health || exit 1

CMD ["/usr/bin/supervisord","-c","/etc/supervisord.conf"]
