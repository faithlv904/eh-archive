# EH 收藏归档系统

一个自建 Web 应用：网页里管理 EH（表站/里站）收藏，漫画存 OneDrive，看封面墙、进度、下载到本地。

## 当前状态

- ✅ 最小验证通过：`probe.py` 实测双站登录、收藏解析、元数据/封面获取全部成功
- ✅ 后端骨架：API、EH 抓取、纯文件存储、异步同步任务
- ✅ 前端：封面墙、分类筛选、内存索引搜索、详情弹窗、设置抽屉（含精致 UI）
- ✅ Docker 打包：Dockerfile + docker-compose.yml，一键部署
- ✅ 定时同步：可设置自动同步间隔 + 手动触发
- ✅ OneDrive 转存：世纪互联 OAuth、原图下载打包、上传后删本地 zip、状态可见
- ⏳ 下载到本地：占位（需从 OneDrive 拉回）

## 架构决策

| 项 | 决定 | 原因 |
|---|---|---|
| 部署 | 海外服务器，全栈 | EH 对机场共享 IP 封禁严重，必须独立 IP 直连 |
| EH 登录 | 手动填 Cookie | 无 OAuth，无头浏览器/油猴脚本维护成本高 |
| 双站 | 按 gid 去重，里站优先 | 表站/里站是同一份收藏，里站可见范围更大 |
| 存储 | 纯文件，不用 SQLite | 个人自用，可直接拷贝备份，避免过度工程化 |
| 封面 | 后端下载到本地 | 里站封面 `s.exhentai.org` 前端直引会失败 |
| 搜索 | 前端内存索引 | 一次性加载 meta.json，零依赖、毫秒级 |
| OneDrive | 世纪互联 OAuth 授权码流程 | 用户是管理员，有授权权限 |

## 目录结构

```
eh-archive/
├── probe.py                 # EH 公共工具模块（HTTP/登录校验/收藏解析，被后端依赖）
├── cookies.json             # 实际配置（含真实 Cookie，勿提交仓库）
├── cookies.example.json     # 配置模板
├── Dockerfile               # Docker 镜像定义
├── docker-compose.yml       # Docker Compose 部署
├── .dockerignore            # 排除真实凭证与数据
├── backend/
│   ├── app.py               # HTTP API 服务
│   ├── eh_client.py         # EH 抓取（复用 probe.py 解析）
│   └── store.py             # 纯文件存储层
├── frontend/
│   ├── index.html
│   ├── style.css
│   └── app.js
└── data/                    # 数据目录
    └── {gid}/
        ├── cover.webp       # 本地封面
        ├── meta.json        # 元数据（原子写）
        └── state.txt        # pending/downloading/done/failed
```

## 部署

### 方式 A：Docker（推荐，服务器一键部署）

前置：服务器装好 Docker + Docker Compose。

```bash
cd /path/to/eh-archive
cp cookies.example.json cookies.json
# 编辑 cookies.json（proxy 留空、填 Cookie，见下）
chmod 600 cookies.json

docker compose up -d --build
docker compose logs -f        # 看日志
docker compose down           # 停止
```

访问 `http://服务器IP:8765`。

要点：
- 镜像内**不含真实凭证**，`cookies.json` 与 `data/` 通过 volume 挂载，容器重建不丢数据
- `cookies.json` 挂载为可写（设置页要写回 Cookie）
- 零第三方 Python 依赖，镜像基于 `python:3.13-slim`，约 60MB
- 自带健康检查
- 更新代码后 `docker compose up -d --build` 重建即可

### 方式 B：本地直接跑（先看效果）

不需要 Docker，Python 3.8+ 即可，零依赖：

```bash
cd eh-archive
cp cookies.example.json cookies.json
# 本机走 Clash：proxy 填 http://127.0.0.1:7897
python backend/app.py 127.0.0.1 8765
```

浏览器打开 `http://127.0.0.1:8765`。确认效果后再传服务器。

### 方式 C：服务器直接跑（不用 Docker）

### 1. 上传

把整个 `eh-archive/` 目录传到服务器，例如 `/www/wwwroot/eh-archive/`。

### 2. 配置

```bash
cd /www/wwwroot/eh-archive
cp cookies.example.json cookies.json
# 编辑 cookies.json（见下）
chmod 600 cookies.json
```

`cookies.json` 关键字段：

```json
{
  "proxy": "",
  "max_pages": 0,
  "delay": 1.5,
  "sites": {
    "e":  { "cookies": { "ipb_member_id": "...", "ipb_pass_hash": "..." } },
    "ex": { "cookies": { "ipb_member_id": "...", "ipb_pass_hash": "...", "igneous": "..." } }
  }
}
```

- **服务器直连**：`proxy` 留空字符串 `""`
- **本机走 Clash**：`proxy` 填 `http://127.0.0.1:7897`（Clash Verge Rev 混合端口）
- `max_pages: 0` 表示不限页数，抓到没有新条目为止；验证时可设 2

Cookie 从浏览器 F12 → Application → Cookies 复制。里站 `igneous` 必须从 `exhentai.org` 域下复制。

### 3. 启动（方式 C）

```bash
# 直接运行
python3 backend/app.py 0.0.0.0 8765

# 或后台运行（宝塔可用 supervisor / systemd 托管）
nohup python3 backend/app.py 0.0.0.0 8765 > app.log 2>&1 &
```

### 4. 宝塔反代（可选）

在宝塔新建站点，设置反向代理到 `http://127.0.0.1:8765`。注意加 HTTP Basic Auth 或其他认证——这个应用目前**没有登录功能**，直接暴露公网任何人都能看你的收藏。

## API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/config` | 获取配置（Cookie 打码） |
| POST | `/api/config/cookie` | 更新站点 Cookie |
| GET | `/api/galleries` | 所有画廊元数据（前端建索引） |
| GET | `/api/stats` | 统计 |
| POST | `/api/sync` | 触发全量同步（异步） |
| GET | `/api/task` | 当前任务状态 |
| GET | `/api/cover/{gid}` | 本地封面图片 |
| POST | `/api/download/{gid}` | 从 OneDrive 下载 zip 到本地 |
| GET | `/api/onedrive/auth` | OneDrive OAuth 授权（回调走 53682） |

## 自检

页面右上角「诊断」按钮会逐项检查运行环境、登录、Cookie、EH 双站连通性、本地数据、OneDrive 授权，并给出具体原因和修复建议。无需再单独跑验证脚本。

## 注意事项

- Cookie 是敏感凭证，`cookies.json` 不要提交任何仓库，传服务器后 `chmod 600`
- EH 对请求频率敏感，`delay` 不要低于 1 秒
- 表站/里站同一画廊按 gid 去重，以里站数据优先
- 目前没有用户认证，公网部署务必加反代认证
- OneDrive 授权和本地下载是占位接口，需要后续接入

## 定时同步与手动同步

**手动**：页面右上角「同步收藏」，随时触发全量同步（按 gid 去重，里站优先）。

**定时**：设置抽屉 → 同步 → 打开「定时同步」开关，设置间隔小时数（最小 0.5 小时）。调度器在应用运行期间生效，重启后从配置恢复。下次同步时间可在 `/api/config` 的 `schedule.next_run` 查看。

对应配置（`cookies.json`）：

```json
"schedule": { "enabled": true, "interval_hours": 24 }
```

## OneDrive 转存（世纪互联）

### 1. 注册应用

到 `https://portal.azure.cn` → Azure Active Directory → 应用注册 → 新注册：

- 受支持的账户类型：任何组织目录中的账户（世纪互联只支持组织账号，不支持个人 Microsoft 账号）
- 重定向 URI：填 `http://你的地址:8765/api/onedrive/callback`
- API 权限：添加 Microsoft Graph 的委派权限 `Files.ReadWrite.All`、`User.Read`、`offline_access`，并授予管理员同意
- 证书和密码：创建新密钥，记下 client_secret

### 2. 配置

设置抽屉 → OneDrive 区域，填 client_id、client_secret、保存文件夹（默认 `EH Archive`）。保存后点「连接 OneDrive」，在弹出窗口登录组织账号并授权。

### 3. 转存

- 单个：打开画廊详情 →「转存到 OneDrive」
- 全部：页面上方的 OneDrive 状态条 →「转存全部」

流程：下载原图 → 打包 zip → 上传到指定文件夹 → **自动删除本地 zip**（封面和元数据保留）。

状态可见：每个画廊卡片显示 `☁ 已转存` / `转存失败` / `上传中` 角标；顶部「已转存」统计；详情弹窗里有 OneDrive 状态和失败原因。数据存在 `meta.json` 的 `onedrive` 字段。

### 技术细节

- OAuth 端点：`login.chinacloudapi.cn/{tenant}/oauth2/v2.0/{authorize,token}`
- Graph API：`microsoftgraph.chinacloudapi.cn/v1.0`（注意不是 `graph.microsoft.com.cn`）
- token 加密落在 `data/.onedrive_token.json`（chmod 600），过期自动用 refresh token 刷新
- 小文件（<10MiB）简单 PUT；大文件用 upload session 分片（320KiB 整数倍）
- 如果你的租户用 `login.partner.microsoftonline.cn`，需在 `onedrive.py` 里改 `AUTH_HOST`

## 登录（简单持久，不绑 IP）

首次启动访问页面会进入初始化界面。出于防抢注考虑，设置密码需要一次性令牌：

- 令牌在服务启动日志里打印（`[初始化] xxxx`），或读取 `data/.setup_token`
- 在登录页输入令牌 + 设置密码即可
- 令牌用完即焚，之后只能正常登录

会话机制：

- Cookie `HttpOnly + SameSite=Lax`，30 天有效，**有操作自动续期**
- **不绑定 IP**：用 Clash 换出口 IP 不会掉登录
- token 存服务端 `data/.auth.json`（PBKDF2 加盐，chmod 600），不写进浏览器 JS
- 退出登录即销毁服务端会话

## OneDrive：个人账号（Microsoft 365 家庭版）

默认使用 **rclone 内置公共凭据**，个人账号授权无需注册 Azure 应用——就是"跳转微软登录 → 登录 → 同意"三步。

设置抽屉里：

- 账号类型选「个人版 / Microsoft 365」（默认）
- 点页面上方「连接 OneDrive」，在弹出窗口登录你的微软账号并授权
- 授权成功会自动关闭窗口，状态条变绿

**回调地址**：本机用默认 `http://localhost:8765/api/onedrive/callback` 即可。部署到服务器时，需在设置里填公网回调地址（如 `https://你的域名/api/onedrive/callback`），并在微软授权页同意该权限。

世纪互联组织账号：账号类型切到「世纪互联」，其余流程相同。

## 安全加固说明

已做的安全处理：

- 初始化令牌防抢注（未设密码时不会被公网抢先设置）
- 所有 API 强制鉴权，免鉴权仅限登录页与 OAuth 回调
- 路径遍历防护（gid 纯数字校验 + `relative_to` 目录包含检查）
- OAuth state 128 位随机 + 600 秒过期 + 单次使用
- Cookie/token 不通过 API 明文回传（Cookie 打码、proxy 脱敏）
- 日志过滤授权码/密码
- `.gitignore` / `.dockerignore` 排除所有凭证文件
- 密码 PBKDF2-HMAC-SHA256 加盐（21 万轮），`hmac.compare_digest` 比对

建议：公网部署务必走 HTTPS 反代（Cookie 加 Secure 标志），并限制访问来源。

## 排障：浏览器 "Failed to fetch" 但命令行能通

Windows 上 `localhost` 同时解析到 IPv6 `::1` 和 IPv4 `127.0.0.1`。如果服务只监听 IPv4，浏览器（Chrome/Edge 优先试 IPv6）连 `::1` 被拒，就会 Failed to fetch；而命令行 curl/python 会回退到 IPv4，所以能通。

本项目已用 `DualStackHTTPServer` 解决——默认绑定 `::` 并关闭 `IPV6_V6ONLY`，两个协议栈都能连。验证方式：

```bash
python -c "import socket; print(socket.socket(socket.AF_INET6).connect_ex(('::1',8765)))"
# 0 = 正常
```

其他排查项：Clash 系统代理是否把 localhost 也代理了（加入绕过列表）。页面右上角 ⚕ 诊断面板可逐项查看。

## OAuth 回调说明（重要）

使用内置 rclone 公共 client_id 时，微软只允许回调到它注册的地址：`http://localhost:53682/`。所以：

- 应用会在本机额外启动一个临时回调服务器监听 **53682** 端口（授权完成后自动关闭）
- 点「连接 OneDrive」→ 微软登录页 → 同意 → 自动回调到 53682 → token 存本地 → 显示"授权成功"
- 主界面会每 2 秒轮询授权状态，成功后自动刷新

如果用自己注册的 Azure 应用，可在设置里填 `client_id` + `client_secret` + 自定义 `redirect_uri`（需与 Azure 应用注册时填写的完全一致），此时不走 53682 回调。

## 六项功能改进

1. **OneDrive 文件夹选择**：设置 → OneDrive → 保存文件夹 →「浏览」按钮，列出 OneDrive 目录，单击选中、双击进入、↑ 返回上级、「选择当前目录」确认。
2. **打开 OneDrive 文件**：详情弹窗里已转存的画廊会显示「↗ 打开 OneDrive 文件」，通过 Graph 取 webUrl 在浏览器打开。
3. **远端核对**：状态条「核对远端」按钮，逐一检查已标记"已转存"的文件是否真在 OneDrive。手动删除或上传中断的会标为 `missing`（红字提示），可重新转存。
4. **诊断图标**：换成 SVG 波形图标。
5. **磁盘保护与并发**：设置 → 存储与并发显示磁盘剩余/本地 zip 占用；「磁盘最低剩余空间」阈值（默认 5GB），转存前检查，低于阈值立即停止后续任务，防止硬盘写满。
6. **Cookie 快速获取**：设置 → EH Cookie →「快速获取助手」，打开引导页，把两个书签拖到书签栏；在 EH 登录状态点书签即复制 Cookie，回设置页整段粘贴即可自动拆分到各字段。

### 状态说明

`meta.json` 的 `onedrive.state`：`pending`（未转存）/ `uploading`（上传中）/ `done`（已转存）/ `failed`（失败）/ `missing`（远端核对发现文件丢失）。

## 下载到本地 + 转存进度

**下载到本地**：详情弹窗 →「下载到本地」→ 系统从 OneDrive 下载 zip 到本地缓存目录 → 完成后浏览器自动弹出下载。本地缓存路径 `data/{gid}/archive.zip`，供下次快速下载；可通过 `/api/archive/{gid}` 直接取。

**转存进度**：任务条显示四类信息——阶段标签（准备/下载原图/打包完成/上传 OneDrive/完成）、当前操作、全局百分比进度条、`已完成/总数`。批量转存时百分比按整体进度计算，不再只显示当前页。

注意：下载到本地需要本地有足够磁盘空间（受"磁盘最低剩余空间"阈值保护）。

## EH 额度查询

页面上方「查看 EH 额度」按钮，抓取 EH 账号页显示：

- **图片额度**：账户制显示 已用/上限/剩余/重置花费；IP 制显示当前是否受限
- **余额**：GP、Credits、Hath（来自 exchange.php）
- **额度规则说明**：原图下载消耗 `10 × 文件大小(MB)` 点；普通图片页 1 点、1600x 3 点、2400x 5 点；额度持续回复（约 3–5 点/分钟），不是每日重置

用户当前是 **IP 制额度**（无铜星/More Pages Hathperk），不显示数值上限，只提示是否受限。批量转存下载原图可能触发 IP 限制，届时会强制低分辨率或自动扣 GP。

## 登录

用户名 + 密码（当前：`faithlv` / `eh123456`）。会话 30 天、不绑 IP。

## 两种"同步"的区别

| 操作 | 按钮 | 做什么 | 不做什么 |
|---|---|---|---|
| ① 抓取收藏夹 | 顶栏「① 抓取收藏夹」 | 访问 EH 读收藏列表、封面、元数据 | 不下载原图、不上传 OneDrive |
| ② 转存 OneDrive | 状态条「② 转存到 OneDrive」 | 下载原图→打包 zip→上传云端→删本地 zip | 不改 EH 收藏 |

顶栏图标均有文字标签与悬停提示：诊断/刷新（仅重读本地列表）/设置/退出。

## 画质选择

设置 → OneDrive → 下载画质：

- **原图**（默认）：下载 `fullimg.php` 原图，额度消耗 `10 × 文件大小(MB)` 点
- **标准画质**：下载图片页展示图（通常 1280x），额度消耗小（1–5 点/页）

EH 当前是 IP 制额度且可能受限，批量转存建议用标准画质。

## 同步历史与自动同步

页面 hero 区显示**上次抓取收藏夹**和**上次转存 OneDrive**的时间与数量；「同步记录」按钮打开完整历史（最近 50 条，含时间/数量/画廊 gid）。

**转存前自动同步**：点「② 转存到 OneDrive」时会先检查——本地无数据、或上次抓取超过 `sync_max_age_hours`（默认 24 小时，可在 cookies.json 配）时，自动先抓取收藏夹再转存。历史里标记为 `(转存前自动)`。

存储保护：磁盘剩余显示改为智能单位（B/KB/MB/GB），本地 zip 15KB 会正确显示 `15.2 KB` 而非 `0 GB`。

## 同步触发方式与时间

- 同步记录里每条标注触发方式：**手动 / 转存前自动 / 定时 / 跳过**（彩色标签）
- hero 区显示下次定时同步时间（需开启"定时同步"，应用运行时生效）
- 设置页"定时同步"下方也显示下次时间

## EH 额度自动查询

页面加载时自动查询 EH 额度并显示在 hero 区（账户制显示数值+进度条，IP 制显示是否受限），每 10 分钟自动刷新；点「详情 ↗」看完整余额和额度规则。查询在后台异步进行，不阻塞页面加载。

---

# 部署到服务器（Docker + GHCR 自动更新）

架构：本地/本机 git push → GitHub Actions 自动构建镜像 → 推送到 GHCR → 服务器 `docker pull` 更新。

## 一、首次部署（服务器）

1. 安装 Docker + docker compose（宝塔面板可在"软件商店"装 Docker 管理器）
2. 创建目录并进入：`mkdir -p /www/wwwroot/eh-archive && cd /www/wwwroot/eh-archive`
3. 把本仓库的 `docker-compose.yml`、`deploy.sh` 传上去
4. 准备配置文件（**这两个文件不要提交到 git**）：
   - `cookies.json`：从 `cookies.example.json` 复制并按你的 Cookie 填写
   - `data/` 目录：`mkdir -p data`
5. GHCR 私有仓库需登录（在 GitHub Settings → Developer settings → Personal access tokens 生成一个有 `read:packages` 权限的 token）：
   ```bash
   echo "你的PAT" | docker login ghcr.io -u 你的GitHub用户名 --password-stdin
   ```
6. 首次部署：`bash deploy.sh 你的GitHub用户名`
   之后更新：`bash deploy.sh`（自动沿用已记录的镜像名）

## 二、日常更新流程

- 本地改代码 → `git commit` → `git push`
- GitHub Actions 自动构建新镜像推送到 GHCR（约 1–3 分钟）
- 服务器执行 `bash deploy.sh` → 拉最新镜像 → 重启容器
- 配置和数据在 volume 里，**更新不会丢 Cookie 和收藏数据**

## 三、本机开发

```bash
# 用本地源码构建（不用 GHCR 镜像）
docker compose build
docker compose up -d
```

## 四、版本记录

`v1.0.0` — 第一个正式版本（2026-12-03）
