# 小内存服务器 IO 保护配置（给运维）

## 背景

eh-archive 下载大画廊（如 1.25GB WEBP 动图合集）时需要持续写磁盘。应用侧已做两项优化：

1. `ZIP_STORED` 替代 `ZIP_DEFLATE`：WEBP/JPG 是已压缩格式，二次压缩无收益却吃 CPU+IO。实测快 12 倍、体积不变。
2. 边下边写 + 断点续传：内存恒定、中断后可续。

但**纯写入 1.25GB 本身仍会占用磁盘 IO**。在 960MB / 小磁盘 IO 的机器上，为防止 IO 队列饱和影响宝塔等基础服务，建议在**容器层**限制 eh-archive 的 IO 优先级。

## 核心原则：降低 eh-archive 优先级，不是调高

`ionice -c3`（idle 级）= 只在磁盘空闲时写入，**把带宽让给宝塔/Suwayomi/系统**。这样不会让服务器卡死，反而保护基础服务。

- `ionice -c1` realtime：危险，可能饿死其他服务，**不要用**
- `ionice -c2` best-effort：默认级别
- `ionice -c3` idle：推荐，仅在磁盘空闲时写

## 方案 A：docker-compose 配置

**先确认镜像里有 ionice**（python:3.13-slim 默认可能没有）：

```bash
docker exec eh-archive which ionice || echo "镜像内无 ionice，请改用方案 B 或 C"
```

只有确认存在才用下面的配置，否则 command 覆盖会让容器启动失败。

在 `docker-compose.yml` 的 eh-archive 服务里加 `cap_add` 和 `command` 覆盖：

```yaml
services:
  eh-archive:
    image: ghcr.io/YOUR_GH_USER/eh-archive:latest
    pull_policy: always
    container_name: eh-archive
    restart: unless-stopped
    # ↓ 新增：允许容器内设置 IO 优先级
    cap_add:
      - SYS_NICE
    # ↓ 新增：用 ionice 启动（idle 级 IO）
    command: ["ionice", "-c3", "-n7", "python", "backend/app.py", "0.0.0.0", "8765"]
    ports:
      - "8765:8765"
    volumes:
      - /path/to/eh-archive/data:/app/data
    environment:
      - TZ=Asia/Shanghai
      - EH_USER=${EH_USER:-YOUR_USER}
      - EH_PASSWORD=${EH_PASSWORD:-<set-a-strong-password>}
    # ↓ 新增：内存限制（运维已做，这里一并列出）
    mem_limit: 128m
```

应用后验证：

```bash
docker compose up -d --force-recreate
# 确认 ionice 生效（容器内）
docker exec eh-archive ionice -p 1
# 应输出: idle prio: 7
```

> 注意：如果镜像里没有 `ionice` 命令（python:3.13-slim 默认可能没有），改用方案 B。

## 方案 B：宿主机设置（无需改镜像）

不改容器配置，直接在宿主机对容器主进程设 IO 优先级：

```bash
# 找到容器主进程 PID
PID=$(docker inspect -f '{{.State.Pid}}' eh-archive)

# 设为 idle 级 IO
ionice -c3 -n7 -p $PID

# 验证
ionice -p $PID
```

缺点：容器重启后失效，需重新设置。可写个 systemd service 或 cron 在容器启动后自动执行。

## 方案 C：systemd drop-in（最稳，宿主机级别）

如果担心所有容器 collectively 打满 IO，可以在 docker.service 里加 IO 限制：

```ini
# /etc/systemd/system/docker.service.d/20-io-limit.conf
[Service]
IOWeight=100
```

`IOWeight` 范围 1-10000，默认 100。设低一些让 docker 整体不抢占系统 IO。

## 建议组合

- **先查镜像有没有 ionice**：有 → 方案 A（一次配置，重启不失效）；没有 → 方案 B
- 方案 B 重启会失效，用 cron 固化：
  ```bash
  # /etc/cron.d/eh-io-nice（每分钟检查一次，容器重启后自动重设）
  * * * * * root PID=$(docker inspect -f '{{.State.Pid}}' eh-archive 2>/dev/null); [ -n "$PID" ] && [ "$PID" != "0" ] && ionice -c3 -n7 -p $PID 2>/dev/null
  ```
- 宿主机全局保险 → 方案 C
- **所有方案都是"降低 eh-archive 优先级"，给宝塔/系统留出 IO 带宽，不会让服务器卡死**

## 断点续传说明

应用用**独立文件目录**做续传：每张图下完立即存成 `data/{gid}_pages/{页码}`，中断（断电/重启/看门狗超时）后下次转存会扫描该目录，跳过已下页、只补剩余部分。全部下完才打包成 `archive.zip`。

- 若 `archive.zip` 已存在（下完但没传上云），下次转存直接复用，不重新下载
- 进度条从已有百分比起步（如 50%）是正常续传行为
- **不要手动删除 `{gid}_pages/` 目录**，除非想强制重新下载

## 验证清单

```bash
# 1. 大文件下载时观察 IO 压力（应明显低于 99%）
cat /proc/pressure/io

# 2. 负载（目标 <2）
cat /proc/loadavg

# 3. 容器内存（应在 128MB 内）
docker stats --no-stream eh-archive

# 4. 版本确认（日志第一行）
docker logs eh-archive 2>&1 | head -3
# 应看到 [启动] 版本: <commit>
```
