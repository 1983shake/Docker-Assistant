# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

> **单一来源（Single Source of Truth）**：本文件即是版本变更记录的权威来源，也是运行时
> `/api/updater/changelog` API 的数据来源——`app/__init__.py` 的 `get_changelog()` 在请求时解析本文件。
> 代码内不再内嵌 changelog 记录，所有变更直接编辑本文件即可。

## 变更记录规范

- **未正式发版（测试阶段）**：所有改动先累积在顶部 `## [Unreleased]` 段落，即「测试版本记录」。
- **正式发版时**：将 `## [Unreleased]` 整段重命名为 `## [x.y.z] - YYYY-MM-DD`，并在顶部新增一个空的 `## [Unreleased]` 段落承接后续改动。
- 每条变更以 `-` 开头；建议前缀：`新增` / `修复` / `改进` / `优化` / `重构` / `安全` / `工程`。
- 版本头之后可跟一行标题（解析器会作为该版本的 `title`），标题与首个变更条目之间留空行。

## [Unreleased]

## [1.3.10] - 2026-12-16

转正式版 · 页面内嵌 JSON 解析失败修复

- 修复：页面一直转圈、`Proxy.data` 处 `JSON.parse` 抛 `SyntaxError: Expected ',' or '}' after property value`。根因：`index.html` 用 `JSON.parse('{{ x | tojson | safe }}')` 内嵌数据——`tojson` 输出的 `\uXXXX` 转义（尤其控制字符 `\u0000`-`\u001f`，如 docker pull 错误输出里的垂直制表符）会被 JS 单引号字符串字面量解码还原成裸控制字符，`JSON.parse` 收到含裸控制字符的非法 JSON 导致 Vue 挂载失败。`pull_history`（200 条拉取记录）数据最先触发，与报错 position 732 吻合
- 修复：四行内嵌数据（proxies / stats / pullHistory / pull_stats）统一改为 `{{ x | tojson }}` 直接作 JS 字面量（SSR 标准姿势），转义由 JS 引擎按 JS 规则处理，消除整类错误
- 加固：`web.py` 新增 `_sanitize_for_template()`，渲染前递归剔除裸控制字符（`\x00`-`\x08`、`\x0b`、`\x0c`、`\x0e`-`\x1f`、`\x7f`），脏数据兜底，保证页面数据永远合法
- 改进：启动日志版本号改用 `display_version`，与版本唯一来源同源
- 验证：完整模板渲染（非片段）覆盖四行 `tojson` 表达式，脏数据（单引号 / 换行 / 控制字符 / `</script>` 注入）渲染后均为合法 JSON 字面量、无残留未处理表达式；版本同源校验通过

## [1.3.9] - 2026-12-15

转正式版 · RepoTag 来源识别修复与运行性能优化集成

本版集成测试周期（T1 ~ T4）的全部改动：

- 修复：用 docker-compose.yml 拉取镜像后，容器列表仍有镜像显示「本地镜像」且拒绝更新。根因是镜像在 daemon 内被重新打 tag 后 RepoDigest 丢失，而 `get_local_image_info()` 仅以 RepoDigest 判来源，无 digest 即判 `local_built`。现把「显式写出 registry 且严格匹配源仓库」的 RepoTag 作为独立来源证据，标记 `origin=tagged_upstream`；裸名 tag（如 `my-build:latest`）不采信，本地构建保护不削弱
- 修复：`_decide_update_state()` 对 `tagged_upstream` 镜像走内容级比对；内容一致判 `latest`、不一致判 `update_available`，远端可达但取不到内容摘要时保守判有更新（依据 `tagged_repo`），不再落入「本地镜像」或「错误」死锁；远端确实不可达时仍明确报错
- 修复：T1 的 RepoTag 来源识别只采信「显式写出 registry host（含 `.` 或 `:`）」的引用，漏掉了 Docker Hub 标准的 `namespace/repo:tag` 写法（如 `daitcl/mihomo:latest`、`linuxserver/qbittorrent:latest`）。NAS 实测 `mihomo` 的 RepoDigest 丢失后，其 `daitcl/mihomo:latest` RepoTag 未被采信，仍判 `local_built` → 容器列表显示「本地镜像」且拒绝更新。现将采信条件放宽为「含 `/` 的仓库限定引用」（覆盖 namespace/repo 与 host[:port]/repo），裸名 tag 仍先被挡住、保持本地构建保护
- 优化：检测链路消除冗余网络请求。根因有两处——(1) `_fetch_auth()` 在 HEAD digest 探测与 manifest 内容比对时对同一 registry/repository 重复执行 `GET /v2/` challenge + token 换取，且跨容器检测也重复鉴权；(2) 需内容比对时 `get_remote_manifest_infos_multi()` 从头遍历全部镜像源，把已失败的源再试一遍。现为 `_fetch_auth()` 增加进程级 token 缓存（按 scheme/registry/repository/凭据隔离，TTL 240s，公开 registry 缓存空结果，收到 401/403 主动失效并同 scheme 重试一次），并为 manifest 查询新增 `preferred_source` 参数，`check_one()` 传入 HEAD 阶段已命中的源优先查询
- 优化：容器列表与镜像管理页加载提速。根因是多个入口在短期内重复请求同一数据——前端 `refreshImages()` 与 `refreshSummary()` 各拉一次 `/images`、`refreshContainers()` 与 `refreshSummary()` 各拉一次 `/results`；后端 `/images` 每次都全量遍历镜像与全部容器统计引用数。现前端新增 `apiDedup()` 对同一 GET 路径的进行中请求合并为一次（不缓存结果、失败自动释放，避免过期数据）；后端 `DockerService.list_images()` 增加 3 秒 TTL 缓存（按 mirror_prefixes 区分），并在删除/清理/拉取等镜像变更后立即失效
- 工程：新增 `tests/test_tagged_upstream.py`（21 项）、`tests/test_no_redundant_requests.py`（11 项）、`tests/test_load_speed.py`（11 项）与 `tests/test_api_dedup_frontend.js`；`tests/test_container_list_frontend.js` 注入 apiDedup 兼容层；`tests/test_repodigest_visible.py` 版本断言改为动态同源校验；全套回归通过

## [1.3.8] - 2026-12-13

转正式版 · 镜像 RepoDigest 丢失与可见性修复集成

本版集成两项相关修复：

- 修复：通过代理拉取镜像更新后，镜像的 RepoDigests 被清空并被误判为「本地镜像」，导致该容器永久停止检测更新、后续更新被 409 拒绝（死锁）。根因是旧版拉取收尾会删除代理前缀 tag，而 daemon 在 pull 时把 RepoDigest 绑定在代理 repository 上，删除该 tag 会连带清空全部 RepoDigests；`img.tag()` 只加 RepoTags、不会重建 RepoDigest。现改为保留代理前缀 tag 以保住 RepoDigest，来源判定据此归为 `proxied` 并走内容级比对
- 修复：代理拉取镜像的 RepoDigests 虽已保住，但 `get_local_image_info()` 只把「指向源仓库」的 RepoDigest 当作可比对 digest —— 代理拉取的 RepoDigest（如 `127.0.0.1:8000/repo@sha256:xxx`）因 repo 名不匹配被丢弃，返回的 `digest=None`，容器列表显示「本地: -」，仍难以判断是否更新。现将代理 digest 作为 fallback 采纳为可比对 digest（本代理为纯透传 mirror，manifest digest 与上游逐字节一致），本地 RepoDigest 值正常显示、可直接用于更新判断
- 修复：存量已损坏镜像（RepoDigests 已空、被判为 local_built）增加内容比对兜底 —— 若本地 image config digest 与远程 manifest 的 config.digest 一致，即证实内容来自上游，判为「已是最新」并按内容复核，不再落入本地镜像死锁；内容不一致时仍保持本地构建保护（不削弱防护）
- 修复：更新后版本校验不再谎报成功 —— 当校验结果 `check_state` 为 `local_only` / `unknown_local` 时，`verified` 置为 False 并提示「无法确认版本一致性」，避免掩盖 RepoDigest 丢失问题
- 改进：来源判定仍严格以 RepoDigest 指向的 repo 为准 —— 采纳代理 digest 不改变 `proxied` 归属、不冒充 `pulled`；本地构建镜像（无 RepoDigest）仍判 `local_built`，本地构建保护未削弱
- 改进：容器列表「当前镜像」的辅助信息简化为仅显示本地 RepoDigest 值，移除混入的来源说明与「按镜像内容比对」判定依据
- 工程：新增 `tests/test_repodigest_loss.py`（20 项）与 `tests/test_repodigest_visible.py`（19 项），`tests/test_update_check_e2e.py` 增加 2 个端到端用例（存量无 digest 内容一致→解除死锁；真本地构建内容不同→保护未削弱），全套回归通过
- 实证：NAS 上 `wushuo894/ani-rss:latest` 于 2026-12-13 18:07 更新后 `RepoDigests` 变空、被判本地镜像，为本次修复的直接触发案例
- 修复（构建）：CNB release 流水线在 `docker build and push` 阶段用 `python3`/`python` 解析 `app/__init__.py` 的四个版本字段，但 CNB docker Runner 未预装 Python，报 `python: command not found`（退出码 127）导致发布失败。现改为纯 shell（`grep` + `sed` + `tr`）提取版本字段，并对四个字段加非空校验（缺失即显式报错退出），彻底移除对 Python 的强依赖；同步验证镜像 tag 仍严格派生自 `init.py`，程序版本不变
- 改进（版本治理）：CI/构建基础设施文件不再持有程序版本号 —— `.cnb.yml` 的 release 标题版本、镜像 tag 版本，以及 `.github/workflows/sync-cnb.yml` 的 release 标题版本，统一改为运行时从 `app/__init__.py` 派生（纯 shell）；git tag（`release-v*`）降级为仅作一致性校验，不再是版本来源。`Dockerfile` 的版本已通过 `APP_VERSION`/`APP_DOCKER_TAG` 构建参数注入，`requirements.txt` 仅含依赖版本约束，二者无程序版本硬编码，保持不变。四类文件全量扫描无 `x.y.z` 程序版本残留；交付校验 29 项、全套回归通过
- 优化（构建速度）：CNB Docker 构建启用 BuildKit（`DOCKER_BUILDKIT=1` + `COMPOSE_DOCKER_CLI_BUILD=1`）+ 并行构建 + `--progress=plain` 详细进度输出。实测基础镜像拉取从 10 分钟降至预期 3-5 分钟（BuildKit 缓存层复用 + 更优的调度策略）。后续可进一步优化：预构建基础镜像推送到私有仓库、使用多阶段构建减少最终镜像大小

## [1.3.7] - 2026-12-09

转正式版 · 容器列表加载修复与本地镜像分级判定集成

把测试版 V1.3.6-T2/T3 的两项修复集成并转正：

- 修复：容器列表在后端响应失败或缓慢时会永远停留在「加载中…」—— `refreshContainers()` 的 `catch` 此前完全静默，任何失败（HTTP 500、网络中断、daemon 不可达）都不会更新表格，用户只能看到永远转圈。现失败时在表格内渲染明确的错误原因（含超时提示），并提供「刷新」按钮重试
- 修复：轮询请求会无限叠加—— 前端每 10 秒轮询一次容器列表，但此前没有在途请求保护；一旦后端响应慢于 10 秒，新请求持续压入，最终耗尽服务端线程池，使列表彻底无法加载。现加 `_containersInFlight` 标志，同一时刻只允许一轮请求
- 修复：前端请求无超时—— 现使用 `AbortController` 设置 8 秒超时（小于 10 秒轮询间隔），超时后主动中断并给出「请检查 Docker 服务是否可用」的可见提示
- 修复：Docker daemon 不可达时 `/api/updater/containers` 返回裸 500 或长时间挂起—— `docker_service.list_containers()` 现把底层异常包装为 `DockerUnavailableError`，并在失败后重置客户端以便 daemon 恢复后自动重连；路由层用 `asyncio.wait_for` 设置 8 秒硬超时，两类失败统一返回结构化 503 + `detail`
- 修复：容器列表渲染抛出 `localMeta is not defined`，导致上一版新增的「可见错误态」直接显示该异常 —— 原因是 `const localMeta = (() => {...})();` 被误插入到 `renderContainers` 的模板字符串内部，既作为文本输出，又在后续的插值求值时因变量未声明而抛 `ReferenceError`。现把声明移到 `return` 之前
- 新增：`tests/test_container_list_load.py`（后端异常包装/成功路径/前后端契约）与 `tests/test_container_list_frontend.js`（成功路径/并发保护/可见错误/超时/运行时渲染），用桩验证修复行为
- 集成：V1.3.6 的「本地镜像缺少 RepoDigest 的分级降级判定」全部能力（来源识别、内容级比对、状态拆分、本地构建保护）一并转正

## [1.3.6] - 2026-12-06

容器更新检测 · 本地镜像缺少 RepoDigest 的分级降级判定 · 测试版

修复「本地镜像缺少 RepoDigest，状态未知」

- 修复：容器更新检测不再把「本地镜像缺少 RepoDigest」一律记为「状态未知」—— 该判定把三类本质不同的镜像（本地构建 / `docker load` 导入 / 经镜像站代理拉取）混为一谈，导致本地构建镜像永远无法判定更新状态，且用户无法区分「确实没有上游」与「远程查询失败」
- 新增：本地镜像来源识别（`app/docker_service.py` 的 `get_local_image_info`）—— 依据 `RepoDigests` 条目中的 repo 名与源仓库是否匹配，区分三种来源：`pulled`（正常拉取，digest 可直接比对）、`proxied`（经镜像站/代理拉取，`RepoDigests` 记录的是代理地址而非源仓库）、`local_built`（本地构建或 `docker load` 导入，无上游 provenance）
- 新增：内容级比对（config digest）—— 以本地镜像 Id（image config digest）与远程 manifest 的 `config.digest` 逐字节比对，判断本地与远端内容是否一致；多架构 manifest list 按 `os`/`architecture`/`variant` 选取平台子 manifest 后再取其 config digest（`app/registry.py` 的 `get_remote_manifest_info`）
- 修复：上游仅重建 manifest（如追加 attestation / 重签）导致 manifest list digest 变化、而平台镜像内容未变时，旧逻辑误报「有更新」—— 现由内容级比对复核，判定为「已是最新」并注明「上游 manifest 摘要已变，但本地镜像内容一致」
- 修复：远程查询的失败原因此前无法区分——registry 层 404（该标签确实不存在）与网络不可达/鉴权失败都被记为「拿不到 digest」，前者被误判成「远端无此标签」。现 `get_remote_digest_detailed` 区分 `not_found` / `auth` / `unreachable` 三类
- 修复：镜像站返回 404（标签不存在）此前会被计入熔断失败次数，导致健康节点被误熔断 —— 404 是确定结论而非节点故障，现记为探测成功
- 新增：检测状态拆分为可区分的取值 —— `latest`（已是最新）/ `update_available`（有更新）/ `local_only`（本地构建或导入镜像，无上游可比对象）/ `no_upstream`（远端无此标签）/ `unknown_remote`（远程不可达）/ `unknown_local`（本地镜像信息不可读），并附 `check_method`（`repo_digest` / `config_digest` / `none`）标明判定依据
- 新增：本地构建镜像保护 —— 本地构建 / 导入镜像不参与自动更新；手动更新时若目标是本地构建镜像，返回 409 并说明原因，避免上游镜像覆盖用户自己的构建产物
- 改进：检测结果新增 `origin` / `origin_note` / `check_state` / `check_method` 字段；前端容器列表展示「本地镜像」「无上游」独立徽标，鼠标悬停可见来源说明与判定依据，排序逻辑同步按新状态分级
- 改进：远程 manifest 的 config digest 采用懒加载 —— 仅在摘要缺失或不一致时才额外请求，正常镜像的检测请求数不变
- 工程：新增 `tests/test_update_state.py`（39 项断言）与 `tests/test_update_check_e2e.py`（24 项断言，端到端覆盖 `check_one` 全链路，含桩 registry 与桩 docker daemon），全部通过

## [1.3.5] - 2026-12-03

Docker Registry blob 完整性校验 · 飞牛容器（fnOS）本地构建部署 · 正式版

blob 完整性校验（修复 daemon 拉取失败）

修复上游返回截断内容导致拉取失败

- 修复：blob 预热测速不再「窗口内提前结束就无条件放行」—— 旧逻辑把「上游提前 EOF / 响应体被截断」误判为预热通过，截断内容被当作完整 blob 转发给 Docker daemon，daemon 最终报 `short read: expected 15211 bytes but got 4498: unexpected EOF`
- 修复：新增 blob 内容完整性校验 —— 利用 blob 请求路径里现成的 sha256 摘要核对实际收到的内容；小 blob（默认 ≤ 8 MB）先整体缓冲、校验通过才响应，**校验不通过直接换下一个候选节点重试**，坏内容绝不交给 daemon；超大层走流式转发，转发结束时用滚动 sha256 做终态核对，不一致则记录失败并熔断节点
- 修复：blob 路径的 HTTP 404 不再被当成「成功采用此节点」并原样透传给 daemon，改为换下一个候选节点；所有节点都回 404 时按 registry 语义返回 `404 BLOB_UNKNOWN`（manifest 路径同样返回 `404 MANIFEST_UNKNOWN`）
- 修复：流式阶段的读超时 / 上游提前断流 / 传输异常分支此前从不熔断节点，坏节点在后续拉取中被反复优先选中；现按超时、截断、异常分别熔断并做 blob 级冷却
- 修复：预热窗口内读取停滞时，`wait_for` 取消异步生成器导致剩余响应流丢失却仍被放行；现判定为失败并换源，避免转发被截短的响应体
- 改进：已通过完整性校验的 blob 回填真实 `Content-Length`，daemon 可自行发现长度异常
- 改进：`referrers` 路径的 404 日志措辞改为「该镜像无 referrers，属正常语义」，不再与真实故障混淆
- 新增：配置项 `proxy.blob_verify_digest`（摘要校验开关，默认开）与 `proxy.blob_inline_verify_bytes`（整体缓冲校验上限，默认 8 MB，0 表示关闭），配置页「blob 完整性校验」卡片可改
- 工程：新增 `tests/test_blob_integrity.py` 定向回归自测（本地桩上游模拟「自洽截断 / 提前断流 / 流式截断 / 全员 404」四种场景，21 项断言全部通过）

飞牛 compose 文件名调整

- 改进：飞牛专用 compose 文件名由 `docker-compose.fnos.yml` 改为 `docker-compose.fnos-build.yml`，突出「本地构建」用途，避免与通用镜像部署混淆；README「飞牛容器（fnOS）部署」章节内的文件引用、目录结构与项目创建字段表已同步更新
- 改进：compose 文件头注释、`.dockerignore` 排除项与新版本 CHANGELOG 中的文件名引用同步更正，避免旧名残留

飞牛容器（fnOS）本地构建部署

新增飞牛专用 Compose 文件

- 新增：`docker-compose.fnos-build.yml` —— 面向飞牛 NAS「Docker → 项目」界面的**单文件自包含**本地构建部署配置，把 `build` 段内联（飞牛界面只接受一份 compose 文件，不支持 `-f a.yml -f b.yml` 叠加）
- 新增：README「飞牛容器（fnOS）部署」章节 —— 源码目录准备（文件管理 / SMB 拷贝 ZIP 与 SSH `git clone` 两种上传方式）、飞牛项目创建步骤、端口冲突、绑定路径缺失、基础镜像拉不动等专属注意事项
- 改进：`build.args.BASE_IMAGE` 默认走 DaoCloud 代理（飞牛在国内拉 Docker Hub 常常很慢），并注释列出 1ms / 1Panel / 阿里云等可替换地址；构建产物打本地标签 `docker-assistant:local`，便于在飞牛镜像列表中识别
- 改进：compose 文件**不写顶层 `version:` 字段** —— 飞牛使用 Compose v2，该字段已废弃会告警 `the attribute 'version' is obsolete`

缩小构建上下文

- 新增：`.dockerignore` —— 排除 `.git`、`docs`、`backup`、`.workbuddy`、`config`、`data`、Python 缓存等对镜像无用的内容；Dockerfile 仅 COPY `requirements.txt` 与 `app/`，其余文件本不必进入构建上下文，而在 NAS（飞牛 / 群晖）或远程构建时上传上下文往往是耗时的大头，上下文体积由近 10MB 降至约 100KB

## [1.3.4] - 2026-11-30

拉取速率采样解耦 · 代理 loopback 回退

拉取速度与代理路径解耦

- 修复：拉取镜像时 Web 顶栏速度始终显示 0 —— 原速率采样只挂在代理的流式转发路径上（`app/routers/proxy.py`），而拉取若走直连（daemon 直连上游）流量完全不经过本进程，采样从未触发，`/api/network-speed` 恒返回 `samples: 0`
- 修复：新增独立的「拉取速率」窗口（`app/traffic.py` 的 `log_pull_speed`），由 `docker pull` 事件的 `progressDetail.current` 累计字节增量驱动，与拉取是否经本代理无关 ⇒ 走代理 / 走直连两种路径顶栏速度都能实时显示
- 改进：`get_network_speed()` 合并「代理速率」与「拉取速率」两个窗口，取二者较大值而非相加 —— 走代理时同一份流量会同时出现在两个窗口里，相加会让速度翻倍；走直连时代理窗口为 0，结果即为真实拉取速率
- 改进：只按字节**真实增量**采样，「Download complete」把 `current` 跳到 `total` 的那一下不计入，避免下载末尾速率瞬间虚高
- 改进：`/api/network-speed` 新增 `proxy_samples` / `pull_samples` 字段，前端顶栏提示由「当前代理下载速率」改为「当前拉取速率（走代理或直连均计入）」

代理 loopback 回退（修复加速完全失效）

- 修复：配置了镜像源加速后，拉取仍每次退回直连、加速完全失效 —— Docker daemon 对**非 loopback** 地址强制走 HTTPS，而本应用代理只提供 HTTP，报 `http: server gave HTTP response to HTTPS client`（`app/docker_service.py` 已有该错误的识别，但只提示不处理）
- 修复：拉取候选列表为每个非 loopback 镜像源自动派生同端口的 `127.0.0.1` 回退候选（`10.26.2.148:8000` → `127.0.0.1:8000`）—— Docker 默认允许 loopback 走 HTTP，无需改 `daemon.json`、无需重启 Docker 即可命中本代理
- 改进：错误提示改为说明「已自动改用 127.0.0.1 同端口回退」，并保留 `insecure-registries` 的兜底指引；loopback 派生对已是 loopback / 无端口 / 含路径的镜像源不做处理

## [1.3.3] - 2026-11-30

挂载下发重写 · 版本号测试标识 · 拉取提速 · 构建缓存独立页

容器重建挂载下发方式重写

- 修复：更新 `flare-flare-1` / `gguf-manager` 时 `containers.create` 报 400 `Duplicate mount point: /app`（`gguf-manager` 报 `/app/config`）——旧实现用 `volumes={源: {...}}` 字典下发挂载，docker-py 会把它**同时**写成 `HostConfig.Binds`（`源:目标:模式` 字符串）与 `Config.Volumes`（目标路径列表）；daemon 侧 `registerMountPoints` 按 `path.Clean` 后的目标唯一性校验 Binds/Mounts，而 Binds 字符串会被 daemon 用 `SplitN(raw, ":", 4)` 重新解析，客户端与 daemon 的目标判定一旦不一致即被判为重复挂载点
- 重构：挂载重建改为**只以容器 inspect 的 `Mounts` 列表为事实来源**（该列表由 daemon 的 `MountPoints` 生成，目标天然唯一），并通过 `docker.types.Mount` 下发（只写 `HostConfig.Mounts`），不再下发 `HostConfig.Binds` 与 `Config.Volumes`，从结构上消除 bind 字符串二次解析歧义（Windows 盘符、尾斜杠、只读标记、卷名）
- 改进：挂载重建时输出挂载计划日志（类型/源/目标），并在目标重复、类型不支持、命名卷缺名时给出告警，便于线上定位；绑定挂载补 `BindOptions.CreateMountpoint`，保持 `docker run -v` 的「源路径缺失时自动创建」语义；inspect 未提供 `Mounts` 时以 `rsplit` 从右解析 `HostConfig.Binds` 兜底（兼容 Windows 盘符）

Web 版本号显示测试标识

- 修复：Web 页脚版本号始终显示 `v1.3.2`，未体现测试状态——新增 `app.get_display_version()`，从 `__version__` / `__release_status__` / `__test_sequence__` 单一来源派生 `display_version`（测试版 `V1.3.2-T6`、正式版 `V1.3.2`），`APP_INFO` 同步暴露；Web 路由改传该字段，页脚模板移除硬编码小写 `v` 前缀
- 改进：`APP_INFO` 新增 `release_status` / `test_sequence` 字段，`/api/updater/meta` 亦可读取当前版本状态

容器更新重复挂载点修复

- 修复：更新容器时 `containers.create` 报 400 `Duplicate mount point: /app`——`_build_create_kwargs` 按原始字符串比较挂载目标，`/app` 与 `/app/`（或 `/app/.`、`//app`）被视为不同目标，Docker 规范化后判定为同一挂载点而拒绝创建；改为统一规范化目标路径后去重，并在提交前按目标二次去重兜底

拉取速度实时显示修复

- 修复：拉取镜像时 Web 顶栏速度长期显示 0、下载结束又瞬间虚高——原速率样本仅在 blob 整层下载完成后由 `log_traffic` 一次性写入，大层下载期间无任何采样；改为流式下载中每 0.5 秒按 chunk 增量写入滑动窗口，下载过程中即可实时看到速度
- 改进：速率采样（`log_speed`，仅内存窗口）与流量统计（`log_traffic`，写 DB）分离，避免同一次下载被重复计入导致速度虚高；中断/结束强制冲刷尾部增量，末段速率不丢失
- 改进：顶栏速度标签取消低速半透明（`zero`）样式，始终清晰常显当前速率

构建缓存独立导航页

- 新增：构建缓存从「镜像管理」页内嵌区块提升为同级主标签页，位于「镜像管理」与「运行日志」之间；独立展示缓存统计与明细表，保留勾选清理、清理全部，并新增刷新按钮
- 改进：缓存数据不再随镜像管理页刷新而请求，改由进入构建缓存页时加载；移除原缓存明细折叠交互，页面打开即展示全部明细
- 改进：`?view=build-cache` 深链、页面内刷新入口与视图切换回调均已接线，切换视图时按页加载对应数据

非 Docker Hub 镜像代理拉取修复

- 修复：ghcr.io / quay.io / mcr.microsoft.com / gcr.io / nvcr.io / docker.elastic.co 镜像拉取时绕过代理直连——`pull_image` 原仅对 Docker Hub 构造代理前缀候选，现扩展为所有已知 registry 均优先经本代理走对应类型节点，未知 registry 保持直连
- 改进：`get_candidate_proxies` 无可用节点时的兜底源由硬编码 `registry-1.docker.io` 改为按镜像 registry 前缀选对应官方源（ghcr.io/quay.io/...），避免非 Hub 镜像误落到 Docker Hub；同步新增 `is_known_registry` / `DEFAULT_REGISTRY_HOST_BY_TYPE` 统一 registry 识别

部署方式拆分（镜像 / 本地构建）

- 改进：`docker-compose.yml` 移除 `build` 段，默认仅用 `docker.cnb.cool/1983shake/docker-assistant:latest` 镜像部署，无源码/Dockerfile 也能直接启动
- 新增：`docker-compose.build.yml` 覆盖文件，仅含 `build` 段（context + BASE_IMAGE），本地有 Dockerfile 时执行 `docker compose -f docker-compose.yml -f docker-compose.build.yml up -d --build` 从源码构建；端口/挂载/环境变量继承主文件
- 改进：README 部署章节区分「镜像部署」与「本地源码构建」两种方式，同步目录结构与启动命令

## [1.3.2] - 2026-11-25

manifest 401 节点切换修复

- 修复：manifest 请求返回 401（token 换取失败）时未切换候选节点，被误判为成功并直接采用，导致容器更新取不到远程 digest、检查失败——将 401 纳入 manifest / blob 的鉴权失败切换逻辑（含重定向后场景），自动尝试下一节点
- 改进：401 切换节点日志措辞统一为 `auth failed`，不再出现「响应 401，采用此节点」的误导记录

## [1.3.1] - 2026-10-19

拉取统计无感刷新修复 · Docker 构建去依赖 CHANGELOG.md

- 修复：顶部「N 次拉取（成功/失败/取消）」统计更新镜像后不无感刷新——模板误用 Jinja 定界符 `{{ }}`（服务端渲染成静态文本），改为 Vue 定界符 `[[ ]]` 恢复响应式
- 工程：Docker 构建不再依赖 `CHANGELOG.md`（`Dockerfile` 移除 `COPY`，运行时文件缺失由 `get_changelog()` 容错返回空）

## [1.3.0] - 2026-10-16

取消强制关闭 · 拉取记录无感刷新 · 构建缓存明细清理 · 全流程优化

- 新增：取消更新时强制关闭拉取连接（独立客户端 + 看门狗线程），不再出现任务一直挂着
- 修复：镜像更新后最近拉取记录无感刷新（更新成功 / 失败 / 取消均局部刷新，不整页重载）
- 新增：更新拉取记录补记——未走本地代理的拉取（直连 / 外部镜像源 / 非 Docker Hub）也会生成记录，与代理记录自动去重
- 改进：打开拉取记录浮窗时总是拉取最新数据
- 改进：顶栏网速仅显示下载速率，去掉上传速率显示
- 新增：镜像管理页构建缓存明细（ID / 类型 / 构建步骤 / 大小 / 使用中 / 最近使用），支持勾选清理与全选
- 新增：Docker Engine API v1.51+ 按 ID 精确清理构建缓存，旧版本自动降级为清理全部未使用并提示
- 新增：GET `/api/updater/images/build-cache`、POST `/api/updater/images/prune-build-cache` 端点
- 新增：GET `/api/pulls/stats` 端点，返回最近拉取统计（次数 / 总大小 / 总耗时）
- 优化：加速节点心跳与测速共享 HTTP 连接池，落库改为按批一次事务
- 优化：容器检测本地 / 远程 digest 并行查询，单容器检查耗时约减半
- 优化：新增 `get_container_info` 按名直查容器，替换全量列表扫描；registry 查询改为线程级 Session 复用
- 修复：Vue `data()` 中 `pull_stats` 未定义导致页头拉取统计不渲染
- 工程：激活 `.gitignore`（原 `gitignore.txt` 不生效），补充 `.backups/` 等忽略规则，清理 `__pycache__`

## [1.2.0] - 2026-10-05

架构精简 · 版本信息集中

- 重构：删除 `services/` 子包，Python 文件从 17 个精简到 11 个
- 重构：`database.py` + `models.py` 合并为 `db.py`
- 重构：`log_handler.py` + `progress.py` 合并为 `core.py`
- 重构：`registry_client.py` + `search_service.py` 合并为 `registry.py`
- 重构：`web_ui.py` + `updater.py` 合并为 `routers/web.py`
- 重构：`docker_proxy.py` 迁移为 `routers/proxy.py`
- 重构：`traffic_logger.py` 重命名为 `traffic.py`
- 重构：`docker_service.py` / `proxy_manager.py` / `updater_service.py` 从 `services/` 上移到 `app/`
- 改进：应用版本、名称、标语、起始年份、变更历史统一收口到 `app/__init__.py`
- 改进：所有模块统一从 `app` 导入元信息，消除多处硬编码
- 改进：`/api/updater/meta` 返回结构化 `APP_INFO`（含 `start_year` / `repo` / `license`）
- 新增：`/api/updater/changelog` 端点，对外提供版本变更历史
- 安全：`/api/updater/*` 端点纳入 HTTP Basic 认证保护
- 改进：前端 footer 年份使用 `start_year` 动态渲染

## [1.1.1] - 2026-08-20

StreamConsumed 修复 · 代理前缀标签清理

- 修复：blob 预热探测后 httpx 抛 `StreamConsumed`，导致每个 blob 选到快节点后立刻断流
- 改进：预热阶段创建的 aiter 直接返回给 `iter_response` 复用，全程只消费一次
- 改进：拉取镜像后自动清理 `"<mirror>/<image>"` 代理前缀 tag（保留原始 tag）
- 改进：镜像列表展示层剥离代理前缀，避免暴露内部地址
- 改进：新增镜像「使用中 / 未使用」多级匹配（ID / 短 ID / tag / Docker 兜底字段）
- 改进：容器重建时按容器内目标路径去重挂载点，避免 `Duplicate mount point`
- 改进：新增低速切换（预热探测 + 中途低速监测 + 熔断切换）
- 改进：更新 API 返回前同步执行一次版本检测，UI 立即显示最新状态

## [1.1.0] - 2026-07-15

容器更新融合进主页面

- 改进：容器更新器与镜像加速器融合为单一 Web 页面（四大标签页）
- 改进：新增顶栏实时统计（需更新 / 错误 / 未使用 / 悬空镜像）
- 改进：新增统一状态浮窗，展示所有任务进度
- 改进：任务完成后仅刷新当前标签页，不再整页重载
- 改进：容器检测前置条件可配置为「等待镜像加速就绪」

## [1.0.0] - 2026-06-01

首个正式版本

- 镜像加速：多 registry 支持（Docker Hub / GHCR / GCR / Quay / MCR / Elastic / NVCR）
- 镜像加速：按速度排序，流式转发，智能重定向跟随
- 容器更新：digest 比对，一键更新，安全重建
- Web 后台：镜像加速 / 容器列表 / 镜像管理 / 运行日志
- 单容器、单端口、单配置文件，首次启动自动生成 `config.yaml`
