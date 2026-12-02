# 宝塔面板「容器编排」零手动部署指南

目标：**只填编排、点启动**，不建文件夹、不传文件、不敲 docker login。

## 一次性准备：把 GHCR 镜像包设为公开（浏览器操作，10 秒）

镜像里只有代码，**没有任何 Cookie、收藏数据或密钥**。设为公开后服务器可匿名拉取，无需登录；GitHub 仓库本身仍是私有的。

1. 打开 https://github.com/users/YOUR_GH_USER/packages/container/package/eh-archive
2. 右侧点 **Package settings**
3. 找到 **Visibility**，从 Private 改成 **Public**，保存

> 如果看不到 Visibility 选项（包继承了仓库权限）：先在同一页面取消勾选 **Inherit access from repository**，再改 Visibility。

改完后任何时候拉镜像都不用登录了。

## 宝塔编排配置

容器编排 → 添加容器编排 → 名称随意（如 `eh-archive`）→ 来源选「编辑」→ 粘贴：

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
      - /path/to/eh-archive/data:/app/data
    environment:
      - TZ=Asia/Shanghai
```

`.env` 留空。保存 → 启动。

**就这些，没有别的步骤**：
- `data` 目录不存在？Docker 会自动创建
- `config.json` 不存在？应用首次启动自动生成
- 端口被占用？把 `8765:8765` 改成 `8766:8765`（左边是外网端口），并在宝塔「安全」+ 云安全组放行

## 首次使用

访问 `http://服务器IP:8765` → 跳登录页 → 设置用户名密码（初始化令牌在编排日志里）→ 进设置页填 EH Cookie（可用「Cookie 快速获取助手」一键复制）。

Cookie 会存到 `data/config.json`，容器重启不丢。

## 日常更新（零操作）

1. 本地 `git push`
2. GitHub Actions 自动构建新镜像推到 GHCR（1-2 分钟）
3. 宝塔编排里点**重启** → 自动拉最新镜像

## 排错

| 现象 | 原因 | 解决 |
|---|---|---|
| 拉镜像 `denied` | 镜像包没设为 Public | 做上面"一次性准备" |
| 容器起不来 | data 目录权限 | `chmod -R 755 /path/to/eh-archive/data` |
| 打不开网页 | 端口没放行 | 宝塔「安全」+ 云安全组放行 8765 |
| 更新后还是旧版 | 没触发 pull | 点「重启」而非「启动」 |
| Cookie 失效 | 需重新填 | 设置页用「Cookie 快速获取助手」重填 |

## 数据说明

只需备份 `/path/to/eh-archive/data/` 一个目录，里面包含全部配置、Cookie、收藏元数据、封面、OneDrive token、同步历史。
