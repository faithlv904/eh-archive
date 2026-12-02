#!/usr/bin/env bash
# 服务器部署/更新脚本（在服务器上有 docker + docker compose 的目录里运行）
# 用法：
#   bash deploy.sh <github-owner>     # 首次部署
#   bash deploy.sh                    # 后续更新（沿用已有 IMAGE）
set -euo pipefail

OWNER="${1:-}"
IMAGE_FILE=".image-name"

if [ -n "$OWNER" ]; then
  echo "ghcr.io/${OWNER}/eh-archive:latest" > "$IMAGE_FILE"
fi

if [ ! -f "$IMAGE_FILE" ]; then
  echo "用法: bash deploy.sh <github-owner>" >&2
  echo "（首次需要告诉脚本你的 GitHub 用户名，之后更新直接 bash deploy.sh）" >&2
  exit 1
fi

IMAGE="$(cat "$IMAGE_FILE")"
echo ">>> 镜像: $IMAGE"

# GHCR 私有仓库需要先登录（PAT 只需 read:packages 权限）
# echo "<PAT>" | docker login ghcr.io -u <username> --password-stdin

export IMAGE
echo ">>> 拉取最新镜像..."
docker pull "$IMAGE"

echo ">>> 启动/更新容器..."
docker compose up -d --remove-orphans

echo ">>> 当前状态:"
docker compose ps
echo ">>> 完成。日志: docker compose logs -f"
