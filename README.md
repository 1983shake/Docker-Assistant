# Docker-Assistant

> **镜像加速 · 容器更新** —— 一体化 Docker 管理平台

---

## 功能特点

### 镜像加速

- **多 registry 支持**：Docker Hub / GHCR / GCR / Quay / MCR / Elastic / NVCR
- **多源聚合**：自动从上游 API 拉取免费镜像节点，一键同步
- **按速度排序**：定期速度测试，拉取时按速度降序尝试所有节点
- **在线检测**：只探测 `/v2/`，快速判断节点可达性；离线自动熔断、冷却后恢复
- **流式转发**：1MB 分块流式返回，支持大镜像续传
- **智能重定向跟随**：自动跟随 3xx，兼容 CDN 节点
- **低速切换**：预热探测 + 中途监测，低速自动换节点
- **访问控制**：IP 白名单、镜像白/黑名单正则

### 容器更新

- **自动检测**：比对本地 digest 与远程 digest，判断是否有新版本
- **本地镜像智能识别**（V1.3.7）：自动区分本地构建 / `docker load` 导入 / 经代理拉取 / 正常 pull 镜像，避免误判更新状态
- **内容级比对**（V1.3.7）：用本地镜像 config digest 与远程 manifest 的 `config.digest` 复核，防止上游重建 manifest 导致的误报
- **分级状态显示**（V1.3.7）：已是最新 / 有更新 / 本地镜像无上游 / 远端无此标签 / 远程不可达 / 本地信息不可读，每种状态都有明确说明
- **本地构建保护**（V1.3.7）：本地构建/导入镜像不参与自动更新；手动更新时拒绝覆盖并给出提示
- **RepoDigest 不丢失**（V1.3.8）：代理拉取后保留代理前缀 tag，镜像不再因清理 tag 而丢失 RepoDigest、不会误判为本地镜像而永久停止更新
- **本地 RepoDigest 可见**（V1.3.8）：代理拉取的 RepoDigest 直接用于更新比对，容器列表「当前镜像」一行直接显示本地 RepoDigest 值
- **RepoTag 来源识别**（V1.3.9）：RepoDigest 丢失但保留源仓库标签的镜像（含 `namespace/repo:tag` 写法）识别为上游拉取并走内容级比对，不再误判为「本地镜像」拒绝更新；裸名本地构建镜像保护不削弱
- **加载提速**（V1.3.9）：前端并发请求去重（同路径进行中请求合并为一次）+ 后端镜像列表 3 秒 TTL 缓存（镜像变更后即时失效）；检测链路 registry 鉴权 token 缓存 + 内容比对复用已命中镜像源，减少重复网络请求
- **更新策略**：`track`（跟随当前 tag）/ `latest`（固定 latest）/ `pin`（指定版本）
- **一键更新**：拉取新镜像 + 安全重建容器
- **批量更新**：一次勾选多个容器并发更新
- **镜像管理**：列出、删除、清理悬空/未使用镜像
- **构建缓存**：独立标签页，查看已下载未清理的构建层缓存，支持勾选清理与一键清理

### 运行日志

- 镜像加速与容器更新共享同一日志
- 支持按级别过滤、自动滚动、清空、保留天数配置

### 一体化体验

- **单容器、单端口、单配置文件**，无外部依赖（SQLite 内嵌）
- **首次启动自动生成配置**，无需手动准备
- **Web 管理后台**：镜像加速 / 容器列表 / 镜像管理 / 构建缓存 / 运行日志
- **顶栏实时统计**：拉取状态、容器状态、网络速率（拉取中实时更新，始终常显）
- **配置在线编辑**：修改后自动备份并立即重载

---

## 界面预览

> 以下截图来自真实 Web 管理后台（演示数据）。

### 主界面

**镜像加速** —— 加速节点列表（在线检测 / 速度排序 / 手动禁用）、7 天流量趋势、顶栏实时统计

![镜像加速](docs/screenshots/01-镜像加速.png)

**容器列表** —— 更新检测状态：有更新 / 已最新 / 本地镜像 / 无上游 / 检测错误 / 已停止 / 自身容器（V1.3.7 新增「本地镜像」「无上游」独立徽标）

![容器列表](docs/screenshots/02-容器列表.png)

**镜像管理** —— 本地镜像（使用中 / 未使用 / 悬空）

![镜像管理](docs/screenshots/03-镜像管理.png)

**构建缓存** —— 独立标签页（位于镜像管理与运行日志之间），展示缓存统计与明细，支持勾选清理、清理全部与手动刷新

**运行日志** —— 分级着色日志流，支持按级别过滤

![运行日志](docs/screenshots/04-运行日志.png)

**拉取记录** —— 拉取历史浮窗：成功 / 失败 / 取消、大小、加速节点、错误信息

![拉取记录](docs/screenshots/05-拉取记录.png)

### 配置管理（配置文件浮窗）

**通用** —— 管理后台认证、服务器、访问控制、界面

![配置-通用](docs/screenshots/06-配置文件-通用.png)

**镜像加速** —— 超时、缓存与重定向、断开重试策略、节点粘性、低速切换

![配置-镜像加速](docs/screenshots/06-配置文件-镜像加速.png)

**容器列表** —— 容器更新、镜像检测条件、更新源与拉取、私有仓库认证

![配置-容器列表](docs/screenshots/06-配置文件-容器列表.png)

**运行日志** —— 日志级别与文件、运行时日志清理策略

![配置-运行日志](docs/screenshots/06-配置文件-运行日志.png)

**高级设置** —— 自定义节点、手动禁用列表、路由别名（JSON）

![配置-高级设置](docs/screenshots/06-配置文件-高级设置.png)

---

## 快速部署

### 1. 准备目录

```bash
mkdir -p /opt/docker-assistant && cd /opt/docker-assistant
```

创建 `docker-compose.yml`（内容见下方）。若本地保留源码与 `Dockerfile`，可再从仓库拷贝 `docker-compose.build.yml` 用于本地构建（见「本地源码构建」）。

### 2. 目录结构

镜像部署（默认，无需源码）：

```
/opt/docker-assistant/
├── docker-compose.yml
├── config/                # 空目录，首次启动自动生成 config.yaml
└── data/                  # 空目录，存放数据库与日志
```

本地源码构建（多一个覆盖文件）：

```
/opt/docker-assistant/
├── docker-compose.yml
├── docker-compose.build.yml   # 仅含 build 段，继承主文件配置
├── Dockerfile
├── app/                       # 源码目录
├── requirements.txt
├── config/
└── data/
```

> **无需提前准备 `config.yaml`**：首次启动时程序会自动生成一份带完整注释的默认配置。

### 3. docker-compose.yml

```yaml
services:
  docker-assistant:
    image: docker.cnb.cool/1983shake/docker-assistant:latest
    container_name: docker-assistant
    restart: unless-stopped
    ports:
      # 若 8000 端口冲突，改这一行的左侧
      - "8000:8000"
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
      - ./config:/app/config
      - ./data:/app/data
    environment:
      # 若需改时区，改这一行
      - TZ=Asia/Shanghai
      - CONFIG_DIR=/app/config
      - DATA_DIR=/app/data
```

### 4. 启动

按是否有本地 `Dockerfile` 选择：

**方式 A · 镜像部署（默认，无源码）**

```bash
docker compose up -d
```

**方式 B · 本地源码构建（项目根目录有 `Dockerfile`）**

```bash
docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build
```

`docker-compose.build.yml` 仅覆盖 `build` 段（含 `BASE_IMAGE` 参数），端口、挂载、环境变量等全部继承 `docker-compose.yml`，无需重复维护。

> 两种方式产出的镜像使用同一 tag（`:latest`），可在同一目录间切换，不会生成额外标签。

首次启动会自动完成：

1. 生成 `config/config.yaml`（内置默认值 + 说明注释）
2. 初始化 SQLite 数据库
3. 后台拉取免费镜像节点
4. 后台执行首次在线检测、速度测试
5. 后台执行首次容器检测

### 5. 访问

| 功能                   | 地址                     |
| ---------------------- | ------------------------ |
| Web 管理后台           | `http://<host>:8000/`    |
| 镜像代理入口           | `http://<host>:8000`     |
| 代理协议入口（v2 API） | `http://<host>:8000/v2/` |

默认管理后台账号：`admin` / `change_me`（**请务必修改**）。

### 6. 快速验证

```bash
# 本机直接验证代理是否工作
docker pull <host>:8000/library/nginx:latest
```

---

## 飞牛容器（fnOS）部署

飞牛 NAS 的「Docker → 项目」界面支持用 Compose 项目部署，也支持**本地源码构建**。仓库已提供一份面向飞牛的专用 compose：`docker-compose.fnos-build.yml`。

### 为什么单独提供 fnOS 版本

飞牛的 Compose 界面**只接受一份 compose 文件**，不支持 `docker compose -f a.yml -f b.yml` 叠加。所以 `docker-compose.fnos-build.yml` 是一份**单文件自包含**版本：

| 项目            | `docker-compose.yml`（通用）          | `docker-compose.fnos-build.yml`（飞牛）       |
| --------------- | ------------------------------------- | --------------------------------------------- |
| 镜像来源        | 拉取远端 `:latest`                    | **本地源码构建**（内联 `build` 段）           |
| 顶层 `version:` | 不写                                  | 不写（飞牛用 Compose v2，该字段已废弃会告警） |
| 用法            | `docker compose -f ... up -d --build` | 飞牛「项目」界面直接选用本文件                |

### 1. 准备源码目录

把仓库放到 NAS 的共享目录下，例如 `/vol1/1000/docker/docker-assistant`：

```
/vol1/1000/docker/docker-assistant/
├── docker-compose.fnos-build.yml   ← 在飞牛「项目」界面选这个文件
├── Dockerfile
├── requirements.txt
├── app/
├── config/                   ← 首次启动自动生成 config.yaml
└── data/                     ← 存放数据库与日志
```

上传源码的两种方式：

- **文件管理 / SMB**：下载仓库 ZIP 解压后拷进共享文件夹。**注意** `Dockerfile`、`requirements.txt`、`app/` 必须与 compose 文件**同级**，不能多套一层目录。
- **SSH 终端**（推荐，带 git 时）：

  ```bash
  cd /vol1/1000/docker
  git clone https://github.com/1983shake/Docker-Assistant.git docker-assistant
  ```

### 2. 创建项目

飞牛「Docker」→「项目」→「新建项目」：

| 字段     | 填写内容                                               |
| -------- | ------------------------------------------------------ |
| 项目名称 | `docker-assistant`                                     |
| 项目路径 | `/vol1/1000/docker/docker-assistant`                   |
| 配置文件 | 选 `docker-compose.fnos-build.yml`（或直接粘贴其内容） |

点「部署」。首次会先拉取基础镜像再构建，约 **3-10 分钟**（取决于网速），构建完成后容器自动启动。

### 3. 访问

浏览器打开 `http://<NAS 的 IP>:8000`，默认账号 `admin` / `change_me`（**请务必修改**）。

### 飞牛专属注意事项

- **端口冲突**：`8000` 若已被 NAS 上其它服务占用，改 `docker-compose.fnos-build.yml` 中 `ports` 的**左侧**数字（容器内端口不要动），改完重新部署。
- **绑定挂载路径不存在会失败**：飞牛上 `config/` 与 `data/` 用的是相对路径（相对项目目录），Compose 会自动创建；若报 `bind source path does not exist`，手动建一下这两个目录即可。
- **基础镜像拉不动**：`build.args.BASE_IMAGE` 默认走 DaoCloud 代理；若仍拉不动，换成 `docker.1ms.run` 或 `docker.1panel.live` 的同路径地址。
- **Docker Socket 权限**：挂载 `/var/run/docker.sock` 等同宿主机 root 权限，务必在可信网络内使用并设置强口令。
- **构建上下文体积**：仓库根目录的 `.dockerignore` 已排除 `.git`、`docs`、`backup` 等非必需内容，把构建上下文从近 10MB 压到约 100KB，显著缩短 NAS 上的上传与构建时间。

---

## 客户端接入

### 单台 Docker 主机（本机 / 局域网）

#### 方式 A：作为 Docker Hub 镜像加速器（推荐）

编辑宿主机 `/etc/docker/daemon.json`：

```json
{
  "registry-mirrors": ["http://<host>:8000"]
}
```

然后重启 Docker：

```bash
sudo systemctl restart docker
```

之后所有 Docker Hub 官方镜像都会自动走本代理：

```bash
docker pull nginx:latest
docker pull library/redis:7
```

> **注意**：`registry-mirrors` 只对 **Docker Hub** 生效。GHCR / GCR / Quay 等必须用下面的「显式路径」方式。

#### 方式 B：显式路径（所有 registry 通用）

```bash
# Docker Hub
docker pull <host>:8000/library/nginx:latest

# GHCR
docker pull <host>:8000/ghcr.io/owner/image:tag

# GCR
docker pull <host>:8000/gcr.io/project-id/image:tag

# Quay
docker pull <host>:8000/quay.io/organization/image:tag

# MCR
docker pull <host>:8000/mcr.microsoft.com/dotnet/runtime:8.0

# Elastic
docker pull <host>:8000/docker.elastic.co/beats/filebeat:8.0.0

# NVCR
docker pull <host>:8000/nvcr.io/nvidia/cuda:12.0.0-base
```

#### 方式 C：HTTP 明文接入

Docker 默认要求 registry 使用 HTTPS，代理默认是 HTTP，需要在 `daemon.json` 中加入：

```json
{
  "registry-mirrors": ["http://192.168.1.100:8000"],
  "insecure-registries": ["192.168.1.100:8000"]
}
```

重启 Docker 后生效。

> **生产环境建议**：使用 Nginx / Caddy 加一层 HTTPS。

### Kubernetes / containerd

编辑 `/etc/containerd/config.toml`：

```toml
[plugins."io.containerd.grpc.v1.cri".registry.mirrors]
  [plugins."io.containerd.grpc.v1.cri".registry.mirrors."docker.io"]
    endpoint = ["http://192.168.1.100:8000"]

[plugins."io.containerd.grpc.v1.cri".registry.configs]
  [plugins."io.containerd.grpc.v1.cri".registry.configs."192.168.1.100:8000".tls]
    insecure_skip_verify = true
```

重启 containerd：

```bash
sudo systemctl restart containerd
```

### Podman / nerdctl

**Podman**：编辑 `/etc/containers/registries.conf`：

```toml
[[registry]]
prefix = "docker.io"
location = "192.168.1.100:8000"
insecure = true
```

重启 Podman 后生效。

---

## 需要修改点

部署后建议按以下顺序调整，全部在 Web 后台完成：

### 1. 修改管理后台账号（必做）

打开「配置文件 → 通用 → 管理后台认证」，修改：

- `用户名`
- `密码`

> 生产环境务必修改，默认 `admin / change_me` 非常危险。

### 2. 端口冲突（按需）

若 8000 端口被占用，编辑 `docker-compose.yml`：

```yaml
ports:
  - "9000:8000" # 左侧改为宿主机想要的端口
```

然后 `docker compose up -d`。

### 3. 时区（按需）

编辑 `docker-compose.yml`：

```yaml
environment:
  - TZ=Asia/Shanghai # 改为你的时区
```

---

## 需要注意事项

### 1. Docker Socket 权限

容器更新功能需要挂载 `/var/run/docker.sock`。**这等效于宿主机 root 权限**，请务必：

- 仅在可信网络中部署
- 通过反向代理（Nginx / Caddy）加一层 HTTPS 与访问控制
- 设置强口令

如果**只需要镜像加速**、不需要容器更新功能：

- 移除 `docker-compose.yml` 中 `/var/run/docker.sock` 挂载
- 在 Web 后台「配置文件 → 容器列表」中关闭「启用容器更新」

### 2. 首次启动较慢是正常的

首次启动会拉取节点、做在线检测和速度测试，节点越多耗时越长。Web 页面可以立即访问，后台任务在右下角浮层展示进度。

### 3. 部分字段需要重启才能生效

以下配置**修改后需重启服务**（Web 后台会提示）：

- 服务器（host / port / debug）
- 日志（级别、文件等）
- 自动拉取间隔 / 在线检测间隔 / 速度测试间隔 / 容器检测间隔

其他字段（代理超时、熔断、粘性、访问控制等）**保存即生效**。

### 4. 无 `.env` 文件也能正常工作

本项目**没有 `.env.example`，也不依赖 `.env` 文件**。所有容器级参数（端口、时区）都硬编码在 `docker-compose.yml` 里，需要修改时直接编辑该文件。

应用级配置统一放在 `config/config.yaml`，首次启动自动生成，之后通过 Web 后台或直接编辑修改。

### 5. 数据持久化

- `config/`：`config.yaml` 与备份 `config.yaml.bak`
- `data/`：SQLite 数据库、日志、容器检测状态

升级或迁移时，保留 `config/` 与 `data/` 目录即可。

### 6. 升级步骤

```bash
docker compose pull
docker compose up -d
```

**不会丢失配置**：`config/` 与 `data/` 在宿主机挂载，容器重建不受影响。

---

## 常见问题（FAQ）

### Q1：容器列表里没有我的容器？

- 确认已挂载 `/var/run/docker.sock` 且权限正确（可 `docker compose logs -f` 查看是否报 Docker 连接错误）
- 点击「刷新」按钮
- Docker-Assistant 自身的容器会被识别为「自身容器」，跳过检测（这是正常的）

### Q2：容器列表一直显示「加载中…」，无法完成？（V1.3.7 已修复）

**V1.3.7 已彻底解决此问题**。若仍遇到，检查：

- Docker daemon 是否正常运行（`docker ps` 能否执行）
- 查看运行日志是否有 `DockerUnavailableError` 或超时提示
- 点击表格内的「刷新」按钮重试（V1.3.7 新增）

### Q3：容器显示「本地镜像」或「无上游」，无法检测更新？

这是 V1.3.7 新增的分级判定结果：

- **本地镜像**：该容器使用的是本地构建（`docker build`）或 `docker load` 导入的镜像，没有上游 registry 可比对。如需更新，需手动重新构建/拉取上游镜像并重新 tag
- **无上游**：远端仓库中不存在该标签。本地是唯一来源，不会自动更新

> V1.3.8 起，经代理拉取的镜像不再被判为「本地镜像」——代理拉取后镜像保留 RepoDigest 并直接参与更新比对。若你在 V1.3.7 及更早版本中遇到过「更新后变成本地镜像」，升级到 V1.3.8 后下次检测会自动恢复；存量已损坏镜像也可手动 `docker pull` 一次重建 RepoDigest。
>
> V1.3.9 起，RepoDigest 丢失但保留源仓库标签（含 `namespace/repo:tag` 写法）的镜像会识别为上游拉取并走内容级比对，同样不再误判为「本地镜像」。仅裸名本地构建镜像（如 `my-build:latest`）仍判「本地镜像」。

### Q4：容器列表里「当前镜像」下面那行显示什么？

V1.3.8 起该行**仅显示本地 RepoDigest 值**（形如 `本地 RepoDigest: sha256:…`）。这是判定镜像能否参与更新比对的直接依据；为空说明该镜像确实没有上游 provenance（本地构建 / `docker load` 导入）。

### Q5：容器显示「有更新」，但点击更新失败？

常见原因：

- **私有镜像**：未配置「配置文件 → 容器列表 → 私有仓库认证」
- **镜像源不通**：尝试关闭「拉取走加速源」，直连 registry
- **容器名冲突**：重建过程中若出现同名容器残留，手动 `docker rm <name>` 后重试
- **查看详细错误**：切到「运行日志」标签，搜索容器名

### Q6：检测一直显示「等待镜像加速」，很久不动？

说明镜像加速尚未就绪（无可用节点）。处理方式：

- 在「加速节点」列表检查是否有可用节点
- 手动点击「获取免费节点」
- 或在「配置文件 → 容器列表」中关闭「等待镜像加速就绪」

### Q7：Docker 报 `http: server gave HTTP response to HTTPS client`？

代理默认是 HTTP，但 Docker 默认要求 HTTPS。三种解决方案（任选其一）：

1. **加 `insecure-registries`**（最简单）：
   ```json
   {
     "insecure-registries": ["192.168.1.100:8000"]
   }
   ```
2. **使用 `localhost`**：Docker 对 localhost 默认允许 HTTP，但仅限本机
3. **配置 HTTPS 反向代理**（推荐生产）

### Q8：升级到新版本会丢失配置吗？

不会。

- `config/config.yaml` 与 `data/` 在宿主机挂载，容器重建不受影响
- 配置新增字段会使用默认值（除非显式修改）

### Q9：拉取记录里为什么有重复条目？

正常情况下一拉取只记录一条。若发现大量重复，请检查：

- 是否为多次独立拉取（Docker daemon 会重试）
- 若仍有重复，可到「运行日志」搜索 `[pull]` 关键字确认

### Q10：`config.yaml` 删了会怎样？

下次启动会重新生成一份**默认配置**（`admin / change_me`）。如果你的自定义配置较多，**先备份再删除**。

### Q11：更新容器时报 `Duplicate mount point`？

**当前版本已修复**。重建时会按「容器内目标路径」去重。

若仍遇到：

- 确认使用的是最新镜像（`docker compose pull` 后再启动）
- 检查容器本身是否真的配置了重复挂载

---

## 更新日志

完整版本变更记录见 [CHANGELOG.md](CHANGELOG.md)。

> 未正式发版（测试阶段）的改动记录在 CHANGELOG.md 顶部的 `[Unreleased]` 段落，发版时整段转为正式版本记录。

---

## 授权协议

本项目基于 **GNU General Public License v3.0（GPL-3.0）** 发布。

- 你可以自由使用、修改、分发本软件
- 分发修改版时**必须开源**，并以相同协议授权
- 必须保留原作者版权声明
- 作者不对使用本软件产生的任何后果负责
- 协议全文：<https://www.gnu.org/licenses/gpl-3.0.html>
- 中文参考：<https://www.gnu.org/licenses/gpl-3.0.zh-cn.html>
