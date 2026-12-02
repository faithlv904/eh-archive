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
    container_name: eh-archive
    image: ghcr.io/YOUR_GH_USER/eh-archive:latest
    pull_policy: always                        # 每次 up 都强制拉取最新镜像
    environment:
      - TZ=Asia/Shanghai
      - EH_USER=YOUR_USER                        # 首启自动创建账号，改这里可换用户名
      - EH_PASSWORD=你的密码                   # 首启自动创建密码（至少6位）
    volumes:
      - /path/to/eh-archive/data:/app/data # 配置/收藏/token 全在这一个目录
    ports:
      - "8765:8765"
    restart: on-failure:3
```

`.env` 留空。保存 → 启动。

**就这些，没有别的步骤**：
- `data` 目录不存在？Docker 会自动创建
- `config.json` 不存在？应用首次启动自动生成
- 账号密码？`EH_USER` / `EH_PASSWORD` 环境变量会在首次启动时自动创建，**不用看日志、不用输令牌**
- 端口被占用？把 `8765:8765` 改成 `8766:8765`（左边是外网端口），并在宝塔「安全」+ 云安全组放行

> 密码只在**首次启动**生效（避免覆盖你后来在网页改的密码）。要改密码请在网页设置里改，或删掉 `data/.auth.json` 后重启让环境变量重新生效。

## 首次使用

访问 `http://服务器IP:8765` → 用编排里的 `EH_USER` / `EH_PASSWORD` 登录 → 进设置页填 EH Cookie（可用「Cookie 快速获取助手」一键复制）。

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

## 用域名访问 + OneDrive 配置（最省事：token 迁移）

通过 `eh.example.com` 访问时，内置公共凭据**无法用于 OneDrive**（回调会跳到 `localhost:53682`，那是你的设备而非服务器）。有三种办法，**推荐第一种**：

### 方案 A：本机授权一次，token 搬到服务器（推荐，不用注册 Azure）

token 文件是普通 JSON（含 refresh_token + client 信息），**不绑定机器**。

1. 在**本机** `http://localhost:8765` 正常点「连接 OneDrive」完成授权
2. 设置 → OneDrive → 展开「迁移授权令牌」→ 点「导出本机 token」→ 自动复制到剪贴板
3. 打开**域名** `https://eh.example.com` → 设置 → OneDrive → 展开「迁移授权令牌」→ 粘贴 → 点「导入 token」
4. 完成，域名侧 OneDrive 立刻可用（也能上传 `.json` 文件导入）

refresh_token 会自动续期，正常可用几个月到一年。

### 方案 B：注册自己的 Azure 应用（最正规，一劳永逸）

应用会自动检测并提示：

- 打开设置 → OneDrive，会看到红框警告和完整的 Azure 注册步骤
- 直接点「连接 OneDrive」会弹出明确错误，并自动打开设置页

注册步骤（摘要）：

1. https://portal.azure.com → Microsoft Entra ID → 应用注册 → 新注册
2. 名称随意，账户类型选「任何组织和个人 Microsoft 账户」
3. 重定向 URI：**Web** → `https://eh.example.com/api/onedrive/callback`
4. 证书和密码 → 新建客户端密码，复制**值**
5. API 权限 → Microsoft Graph → 委托权限 → `User.Read` + `Files.ReadWrite.All`
6. 把应用 ID、密码值、回调地址填到设置页对应三栏，保存

**只抓取收藏夹、看封面不需要这些**——只有用 OneDrive 转存时才需要。

### 方案 C：域名页面直接粘贴授权码（新增，同样免 Azure）

从 `https://eh.example.com` 点「连接 OneDrive」→ 登录微软并同意 → 浏览器跳到 `http://localhost:53682/?code=...&state=...` 显示「无法访问此网站」（正常）→ 复制**地址栏整段网址**粘回网页弹窗 → 「提交授权码」即可。授权码 10 分钟内有效、只能用一次。

### 关于 Azure 门户的「Microsoft Services 租户」报错

个人 Microsoft 账号登录 `portal.azure.com` 会落到默认租户 **Microsoft Services**（`f8cdef31-a31e-4b4a-93e4-5f571e91255a`），报「所选的用户账户在租户 Microsoft Services 中不存在 / 无法访问应用程序 74658136-14ec-4630-ad9b-26e160ff0fc6」。这是微软设计如此——该租户没有可管理的目录，**不是密码错了、也不需要把账号加为外部用户**。个人账号请走方案 A 或 C，不用注册 Azure 应用；方案 B 需要先创建自己的 Azure 订阅/Entra 租户。

## 核对逻辑（双向）

点「核对」会做两件事：
1. 本地标记已转存的 → 检查 OneDrive 上文件是否真在（缺失会标记）
2. **扫描 OneDrive 文件夹 → 发现已上传但本地没标记的，自动标为已转存**

所以如果你之前手动上传过文件到 `EH Archive` 文件夹，核对后会自动识别，不再显示"转存 0 个"的误导信息。

## Token 自动保活

应用每 6 小时自动检查一次 OneDrive token，剩余有效期不足 30 分钟时主动刷新，保持 refresh_token 活跃——**长期不用也不容易失效**，无需手动干预。

## 取消收藏

打开任意画廊详情 → 底部点「取消收藏」→ 确认后：
- 删除本地元数据、封面、zip
- 如果该画廊已转存到 OneDrive，**同时删除云端对应 zip**

有二次确认，且**先删云端成功才删本地**，避免数据丢失。

## 在线观看（方案 A）

画廊详情 → 点「▶ 在线观看」进入看图页：
- 支持翻页（按钮 / 手机左右滑动 / 键盘方向键）
- **服务端缓存**：看过的图存在 `data/_cache/{gid}/`，再点不重复请求 EH，**不重复消耗额度**
- 默认用标准画质（1280x，省额度）
- 清空缓存：取消收藏时自动删除该画廊缓存

> 注意：第一次看某页仍会从 EH 拉图（消耗额度），之后走缓存。手机通过域名看时，请求由服务器发出，用的是服务器 IP 的额度。

## 收藏夹分类管理

- 同步收藏夹时会解析 EH 的 10 个收藏夹分类（**含空分类**，之前空分类不显示的问题已解决）
- 画廊详情 → 「移动到收藏夹」下拉 → 选择目标分类 → 移动
- 下拉最后一项「从 EH 移除收藏」：把画廊从 EH 收藏里删掉（本地数据保留，可再用「取消收藏」彻底删）

> EH 分类名称本身要在 EH 官网账号设置里改；这里只能移动画廊到已有分类，不能删除分类定义。

## 手机 UI

详情弹窗在手机上全屏显示，关闭按钮加大到 44×44px 并固定在右上角，底部按钮两列整齐排列。

## 批量操作

顶部「批量」按钮进入批量模式 → 点卡片勾选（✓）→ 出现批量栏：
- **全选/取消**、**批量转存**、**批量下载**（从 OneDrive 拉回本地 zip）、**批量取消收藏**
- 批量删除有二次确认，且先删云端成功才删本地

## 任务取消

任务进度条右侧的 **×** 现在会真正取消任务（不是只隐藏进度条）：
- 点击后发送取消请求，任务在当前图片/画廊处理完后停止
- 取消时进度条会显示"已取消"，刷新页面也不会再出现
- 已完成的部分保留（不会回滚）

## 页数与速度

**页数 bug 已修复**：EH 画廊页每页只显示 20 个缩略图，旧代码只解析第一页 → 所有超过 20 页的画廊被截断。现在自动翻页抓全部（实测 30 页画廊能解析出 30 页，第 25 页可正常观看/下载）。

**速度设置**：设置 → 同步 → 「转存下载页间隔」，默认 0.15 秒。调小加速（如 0.05），但过低可能触发 EH 风控。建议 0.05–0.3。
