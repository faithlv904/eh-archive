FROM python:3.13-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    TZ=Asia/Shanghai

WORKDIR /app

# 构建版本标识（CI 注入），用于确认容器跑的是哪个 commit
ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}
RUN echo "${APP_VERSION}" > /app/VERSION

# openssl 用于 rclone 凭据解密回退（cryptography 缺失时）；ca-certificates 用于 HTTPS
RUN apt-get update \
 && apt-get install -y --no-install-recommends openssl ca-certificates \
 && rm -rf /var/lib/apt/lists/*

# 应用代码（零第三方 Python 依赖，无需 pip install）
COPY backend/ ./backend/
COPY frontend/ ./frontend/
COPY probe.py ./probe.py
COPY cookies.example.json ./cookies.example.json

# 只需挂载 /app/data 一个卷：应用首次启动会从 cookies.example.json
# 自动生成 data/config.json 空配置。镜像内不打包任何真实凭证。
RUN mkdir -p /app/data && chmod 755 /app/data && chmod +x /app/backend/app.py

EXPOSE 8765

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/auth/status', timeout=3)" || exit 1

CMD ["python", "backend/app.py", "0.0.0.0", "8765"]
