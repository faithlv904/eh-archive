# 宝塔面板「容器编排」部署指南

适用：宝塔面板 → 容器 → 容器编排 → 添加容器编排（常规创建 / 编辑）。

## 前提：服务器先登录 GHCR（私有仓库必须）

镜像 `ghcr.io/YOUR_GH_USER/eh-archive` 是**私有**的，服务器不登录会拉取失败（`denied`）。
在服务器上用 SSH 执行（宝塔「终端」也可）：

```bash
echo "你的PAT" | docker login ghcr.io -u YOUR_GH_USER --password-stdin
```

PAT 需要 `read:packages` 权限（你建仓那个 token 如果没有这个权限，去 GitHub → Settings → Developer settings → Tokens 生成一个）。

## 第一步：准备目录和 Cookie 文件

宝塔文件管理器建目录：`/path/to/eh-archive/`，在里面新建 `cookies.json`。

最简单：把你电脑上跑着的 `eh-archive/cookies.json` 上传上去（它含你的 EH Cookie 和 OneDrive 授权配置，**不要提交到 git**）。内容结构参考 `cookies.example.json`，最小可用：

```json
{
  "max_pages": 2,
  "delay": 1.5,
  "sites": {
    "e": { "cookies": { "ipb_member_id": "你的", "ipb_pass_hash": "你的" } },
    "ex": { "cookies": { "ipb_member_id": "你的", "ipb_pass_hash": "你的", "igneous": "你的" } }
  },
  "proxy": ""
}
```

`data/` 目录不用建，容器启动会自动创建。

## 第二步：宝塔添加容器编排

编排名称随便填（如 `eh-archive`），来源选「编辑」，把下面内容贴进 **compose 内容**框：

```yaml
services:
  eh-archive:
    image: ghcr.io/YOUR_GH_USER/eh-archive:latest
    pull_policy: always
    container_name: eh-archive
    restart: unless-stopped
    ports:
      - "8765:8765"
    volumes:
      - /path/to/eh-archive/cookies.json:/app/cookies.json
      - /path/to/eh-archive/data:/app/data
    environment:
      - TZ=Asia/Shanghai
    healthcheck:
      test: ["CMD", "python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8765/api/auth/status', timeout=3)"]
      interval: 30s
      timeout: 5s
      retries: 3
      start_period: 15s
```

`.env` 框留空即可。点保存 → 启动。

**端口说明**：宿主机 `8765` 映射到容器 `8765`。如果 8765 被占用，改成 `"8766:8765"`（左边是外网端口）。记得在宝塔「安全」和云服务器安全组放行该端口。

## 第三步：首次登录

访问 `http://服务器IP:8765`，会跳登录页。首次需要设置用户名和密码（初始化令牌见容器日志：宝塔编排 → 日志）。

## 日常更新（重点）

compose 里写了 `pull_policy: always`，所以**只要在宝塔编排里点「重启」或重新「启动」**，它就会自动拉取最新镜像。流程：

1. 本地改代码 → `git push`
2. 等 1-2 分钟，GitHub Actions 自动构建新镜像推到 GHCR
3. 宝塔 → 容器编排 → 找到 eh-archive → 重启（会自动 pull 最新镜像）

不用手动 `docker pull`，不用改 compose。

## 排错

| 现象 | 原因 | 解决 |
|---|---|---|
| 拉取镜像报 `denied` / `unauthorized` | 服务器没登录 GHCR | SSH 执行 `docker login ghcr.io` |
| 容器起不来，日志 `PermissionError` | data 目录权限 | `chmod -R 755 /path/to/eh-archive/data` |
| 打不开网页 | 端口没放行 | 宝塔「安全」+ 云安全组放行 8765 |
| 更新后还是旧版本 | 没触发 pull | 编排里点「重启」而非单纯「启动」；或 SSH 执行 `docker compose pull && docker compose up -d` |
| Cookie 失效 | 上传的 cookies.json 过期 | 用页面「Cookie 快速获取助手」重新获取后覆盖服务器文件 |
