# 版本管理与回退指南

## 现状

- 每个推送到 GitHub 的 commit，GitHub Actions 都会构建一个镜像并打两个 tag：
  - `sha-<commit前7位>`（固定，永不变化）——用于回退
  - `latest`（始终指向最新）——日常使用
- 打 `v*` tag 时还会生成 `v1.0.0` 这样的语义版本 tag

所以**每次代码变动都有对应的固定版本镜像，随时可回退**。

## 查看有哪些版本

在 GitHub 仓库右侧 Packages → eh-archive，或执行：

```bash
# 用浏览器打开
https://github.com/users/YOUR_GH_USER/packages/container/package/eh-archive
```

每个 `sha-xxxxxxx` 对应一次 git commit。查对应关系：

```bash
git log --oneline --all
```

## 回退方法

### 方式 A：改编排镜像 tag（宝塔，推荐）

把 compose 里的 `image:` 从 `latest` 改成目标版本的 sha tag：

```yaml
image: ghcr.io/YOUR_GH_USER/eh-archive:sha-abcdef0   # 改成你要回退的版本
```

保存 → 重启。`pull_policy: always` 会拉这个固定版本。

回退成功后，想再回到最新：把 image 改回 `:latest` 即可。

### 方式 B：git 层面回退代码（本地开发）

```bash
# 查看历史
git log --oneline

# 回退到某个版本（保留历史，生成新 commit）
git revert <commit-id>

# 或硬回退（谨慎，会丢后续改动）
git reset --hard <commit-id>
git push --force

# 打一个版本 tag
git tag -a v1.1.0 -m "说明"
git push origin v1.1.0
```

### 方式 C：用语义版本 tag

稳定版本可以打 tag（如 `v1.0.0`），compose 里用 `image: ghcr.io/YOUR_GH_USER/eh-archive:v1.0.0`，这样不受后续 commit 影响。

## 本地调试 vs 云端部署

| 环境 | 访问地址 | 数据位置 | 启动方式 | 用途 |
|---|---|---|---|---|
| 本机 | `http://localhost:8765` | 项目目录 `data/` | `python backend/app.py` | 开发调试、OneDrive 授权、导出 token |
| 云端 | `https://eh.example.com` | 服务器 `/path/to/eh-archive/data/` | 宝塔容器编排 | 正式使用、your-phone 手机/外访问 |

**两个环境的数据完全独立**——本机的 Cookie、token、收藏数据不会自动同步到云端。需要时用导出/导入功能手动搬：

- 设置 → OneDrive → 迁移授权令牌：本机导出 token → 云端导入
- Cookie：本机设置页复制 → 云端设置页粘贴（或用 Cookie 助手重新获取）

### 本地启动/停止

```bash
cd eh-archive
python backend/app.py            # 前台运行，Ctrl+C 停止
# 或改端口
python backend/app.py 127.0.0.1 8766
```

本地改代码后：
```bash
python -m py_compile backend/*.py && node --check frontend/app.js  # 语法检查
git add -A && git commit -m "说明" && git push                      # 推送触发云端构建
```

## 推荐工作流

1. **本地开发**：在本机改代码、调试，确认功能正常
2. **推送**：`git push` → CI 自动构建镜像到 GHCR
3. **云端更新**：宝塔编排点「重启」（自动拉 latest）
4. **出问题回退**：compose 里把 image 改成上一个 `sha-xxxxxxx` tag → 重启
5. **回退后修 bug**：本地修 → 推送 → 新 sha tag → 云端改回 latest 或新 sha
