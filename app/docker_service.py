"""Docker 交互层：列容器、查本地 digest、拉取、重建容器、镜像管理。"""

from __future__ import annotations

import logging
import posixpath
import socket
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Tuple

import docker
from docker.errors import APIError, ImageNotFound, NotFound
from docker.types import Mount

from app.registry import is_known_registry, normalize_mirror, parse_image_reference
from app.traffic import log_pull_speed

logger = logging.getLogger("dockerassistant.docker")


class PullCancelled(Exception):
    """拉取被用户主动取消。"""

    pass


class DockerUnavailableError(RuntimeError):
    """Docker daemon 不可达或容器查询失败（区别于普通异常，便于路由层返回结构化错误）。"""

    pass


def _is_http_https_mismatch(err_msg: str) -> bool:
    """判断错误是否为「daemon 以 HTTPS 访问 HTTP 端口」。

    Docker daemon 对非 loopback 的镜像源默认强制 HTTPS，而本应用的
    代理只提供 HTTP。命中该错误时可用 127.0.0.1 回退（Docker 默认
    允许 loopback 走 HTTP，无需改 daemon.json）。
    """
    low = (err_msg or "").lower()
    return (
        "server gave http response to https client" in low
        or ("https" in low and "http response" in low)
        or ("tls" in low and "handshake" in low)
    )


def _loopback_variant(mirror: str) -> Optional[str]:
    """把镜像源地址换成同端口的 loopback 形式。

    仅处理 `host:port` 形式且 host 非 loopback 时才转换；返回 None
    表示不可转换。
    """
    nm = normalize_mirror(mirror)
    if not nm or "/" in nm:
        return None
    if ":" not in nm:
        return None
    host, _, port = nm.rpartition(":")
    if not host or not port.isdigit():
        return None
    if host in ("127.0.0.1", "localhost", "::1", "[::1]"):
        return None
    return f"127.0.0.1:{port}"


class DockerService:
    # list_images 会同时遍历镜像与全部容器（统计引用数），是镜像管理页最重的操作。
    # 前端多个入口（refreshImages / refreshSummary / 15s 轮询）短期内重复调用，
    # 用短 TTL 缓存合并；任何镜像变更操作后立即失效，保证数据新鲜。
    _IMAGES_CACHE_TTL = 3.0

    def __init__(self) -> None:
        self._client: Optional[docker.DockerClient] = None
        self.self_id = socket.gethostname()
        self._images_cache: Optional[List[Dict[str, Any]]] = None
        self._images_cache_at: float = 0.0
        self._images_cache_key: Tuple[str, ...] = ()
        self._images_cache_lock = threading.Lock()

    def _invalidate_images_cache(self) -> None:
        with self._images_cache_lock:
            self._images_cache = None
            self._images_cache_at = 0.0
            self._images_cache_key = ()

    # ------------------------------------------------------------------ #
    @property
    def client(self) -> docker.DockerClient:
        if self._client is None:
            self._client = docker.from_env()
        return self._client

    def ping(self) -> bool:
        try:
            self.client.ping()
            return True
        except Exception:
            self._client = None
            return False

    def is_self(self, container_id: str) -> bool:
        return container_id.startswith(self.self_id[:12])

    # ------------------------------------------------------------------ #
    def _container_to_dict(self, c) -> Dict[str, Any]:
        """把 docker 容器对象转换为统一的结构（list_containers / get_container_info 共用）。"""
        attrs = c.attrs
        cfg = attrs.get("Config") or {}
        labels = cfg.get("Labels") or {}
        return {
            "id": c.id,
            "short_id": c.id[:12],
            "name": c.name,
            "image": cfg.get("Image"),
            "image_id": attrs.get("Image"),
            "status": c.status,
            "running": c.status == "running",
            "created": attrs.get("Created"),
            "labels": labels,
            "compose_project": labels.get("com.docker.compose.project"),
            "compose_service": labels.get("com.docker.compose.service"),
            "is_self": self.is_self(c.id),
        }

    def list_containers(self) -> List[Dict[str, Any]]:
        try:
            return [self._container_to_dict(c) for c in self.client.containers.list(all=True)]
        except DockerUnavailableError:
            raise
        except Exception as e:
            logger.warning("读取容器列表失败: %s", e)
            # daemon 可能已重启 / 连接已断，下次调用重建客户端
            self._client = None
            raise DockerUnavailableError(f"无法读取容器列表：{e}") from e

    def get_container_info(self, name: str) -> Optional[Dict[str, Any]]:
        """按名称直查单个容器（不存在返回 None）。

        替代「list_containers 全量列表再逐个比对」的写法，
        单容器检测 / 更新后校验场景下少一次全量枚举。
        """
        try:
            c = self.client.containers.get(name)
        except NotFound:
            return None
        return self._container_to_dict(c)

    # ------------------------------------------------------------------ #
    def image_exists(self, image_ref: str) -> bool:
        try:
            self.client.images.get(image_ref)
            return True
        except ImageNotFound:
            return False

    # ------------------------------------------------------------------ #
    #  本地镜像来源识别 + 内容级 digest
    # ------------------------------------------------------------------ #

    @staticmethod
    def _split_repo_digest(entry: str) -> Tuple[Optional[str], Optional[str]]:
        """拆分 RepoDigests 条目 'repo@sha256:xxx' → (repo, digest)。"""
        if not entry or "@" not in entry:
            return None, None
        repo, _, digest = entry.partition("@")
        if not digest.startswith("sha256:"):
            return repo or None, None
        return repo or None, digest

    def get_local_image_info(self, image_ref: str) -> Optional[Dict[str, Any]]:
        """获取本地镜像的完整信息（来源识别 + 内容级 digest）。

        返回结构：
          {
            "found": bool,
            "image_id": "sha256:...",       # image config digest（内容寻址 id）
            "repo_digests": [...],          # 原始 RepoDigests
            "repo_tags": [...],             # 原始 RepoTags
            "os": str, "architecture": str, "variant": str | None,
            "origin": "pulled" | "proxied" | "tagged_upstream" | "local_built",
            "origin_note": str,             # 来源说明（面向用户）
            "digest": str | None,           # 可用于与远程比对的 repo digest
            "digest_repo": str | None,      # 该 digest 对应的 repo 名
            "tagged_repo": str | None,      # RepoDigest 缺失时的仓库标签来源
          }
        镜像不存在时返回 None。
        """
        try:
            img = self.client.images.get(image_ref)
        except ImageNotFound:
            return None
        except Exception as e:
            logger.debug("获取本地镜像 %s 失败: %s", image_ref, e)
            return None

        attrs = img.attrs or {}
        repo_digests = [d for d in (attrs.get("RepoDigests") or []) if d]
        repo_tags = [t for t in (attrs.get("RepoTags") or []) if t]

        # 期望的源仓库（用于判断 RepoDigests 是否指向本仓库）
        try:
            registry, repository, _tag = parse_image_reference(image_ref)
        except Exception:
            registry, repository = "", ""

        # 源仓库的候选写法（docker.io 的 library/ 前缀在不同来源里写法不一）
        def _repo_variants(reg: str, repo: str) -> List[str]:
            out = []
            if reg and repo:
                out.append(f"{reg}/{repo}")
                if reg in ("registry-1.docker.io", "docker.io", "index.docker.io"):
                    out.append(repo)
                    if repo.startswith("library/"):
                        out.append(repo[len("library/") :])
            out.append(repo)
            return [x for x in out if x]

        expected = _repo_variants(registry, repository)
        expected_set = {x.lower() for x in expected}

        digest: Optional[str] = None
        digest_repo: Optional[str] = None
        proxied_repo: Optional[str] = None
        proxied_digest: Optional[str] = None

        for entry in repo_digests:
            repo_part, dg = self._split_repo_digest(entry)
            if not dg:
                continue
            if repo_part and repo_part.lower() in expected_set:
                digest = dg
                digest_repo = repo_part
                break
            # 记录一个「指向其它 host」的 digest（典型：经本应用代理拉取）
            if proxied_repo is None and repo_part:
                proxied_repo = repo_part
                proxied_digest = dg

        # V1.3.8 修复：代理拉取镜像的 RepoDigests 指向代理地址（如
        # 127.0.0.1:8000/repo@sha256:xxx），旧逻辑因 repo 名不与源仓库匹配
        # 而把 digest 置空 —— 镜像物理上有 RepoDigest，程序却当作「无 digest」，
        # 只能退回内容级比对，用户看到「本地: -」且难以判断更新。
        # 本代理是纯透传 registry mirror，manifest digest 与上游逐字节一致，
        # 故代理 digest 同样可与远程 digest 直接比对。这里将其作为 fallback
        # 采纳为可比对 digest；来源仍判 proxied（见下），不冒充 pulled。
        if not digest and proxied_digest:
            digest = proxied_digest
            digest_repo = proxied_repo

        # V1.3.9 修复：docker-compose.yml 拉取镜像后仍显示「本地镜像」。
        # 场景：compose 拉取的镜像在 daemon 内被重新打 tag（如部署脚本
        # 把 `<registry>/<repo>:<tag>` 又 alias 成另一个名字），或更换
        # registry 前缀后，RepoDigests 会丢失，但 RepoTags 仍保留指向
        # 上游仓库的标签。旧逻辑仅以 RepoDigest 判来源，无 digest 即
        # local_built，导致正常拉取的镜像被误判为本地构建、显示「本地镜像」
        # 且拒绝更新。这里把「指向源仓库的 RepoTag」作为独立来源证据，
        # 标记为 tagged_upstream：它无 RepoDigest 可比，但与 local_built
        # 不同，应继续走远程内容级比对，而不是直接判为本地镜像。
        #
        # 采信条件（两条同时成立，避免把本地构建镜像误判为上游）：
        #   ① RepoTag 是「含 / 的仓库限定引用」——既包括显式 registry
        #      前缀（host/repo:tag、host:port/repo:tag、localhost/repo:tag），
        #      也包括 Docker Hub 的 namespace/repo:tag（如 daitcl/mihomo:latest、
        #      linuxserver/qbittorrent:latest）。这类镜像来自 pull，本地 build
        #      默认产物是裸名 tag（my-build:latest）不带 /。
        #      V1.3.9-T2：上一版只认带 . 或 : 的 host 前缀，把 Docker Hub
        #      标准 namespace/repo 写法误判为本地构建（NAS 实测 mihomo：
        #      daitcl/mihomo:latest RepoDigest 丢失后被判 local_built→本地镜像）。
        #   ② 解析出的 (registry, repository) 与本次期望的源仓库严格一致。
        #      裸名 tag 无 /，parse_image_reference 会归到 library/ 下，
        #      若恰与期望的 library/<name> 一致仍可能被 ② 命中，故 ① 必须先挡住。
        def _is_repo_qualified(tag: str) -> bool:
            # 去掉 tag 部分后仍含 /，即 <namespace>/<repo> 或 <host>/<namespace>/<repo>
            repo_part = tag.rsplit(":", 1)[0] if ":" in tag.rsplit("/", 1)[-1] else tag
            return "/" in repo_part

        tagged_repo: Optional[str] = None
        if registry and repository:
            for t in repo_tags:
                if not _is_repo_qualified(t):
                    continue
                try:
                    t_registry, t_repository, _t_tag = parse_image_reference(t)
                except Exception:
                    continue
                if (
                    t_registry.lower() == registry.lower()
                    and t_repository.lower() == repository.lower()
                ):
                    tagged_repo = t
                    break

        # 来源判定始终以 RepoDigest 指向的 repo 为准，不因采纳代理 digest
        # 而误判为 pulled（digest_repo 若指向源仓库才是 pulled）。
        if digest_repo and digest_repo.lower() in expected_set:
            origin = "pulled"
            origin_note = "正常拉取的镜像（RepoDigests 指向源仓库）"
        elif proxied_repo:
            origin = "proxied"
            origin_note = f"经镜像站/代理拉取的镜像（RepoDigests 指向 {proxied_repo}）"
        elif tagged_repo:
            origin = "tagged_upstream"
            origin_note = f"拉取的镜像（RepoDigest 已丢失，但 RepoTag 仍指向源仓库 {tagged_repo}）"
        else:
            origin = "local_built"
            origin_note = "本地构建或导入的镜像（无 RepoDigests，无上游 digest 可比对）"

        return {
            "found": True,
            "image_id": img.id or attrs.get("Id") or "",
            "repo_digests": repo_digests,
            "repo_tags": repo_tags,
            "os": attrs.get("Os") or "",
            "architecture": attrs.get("Architecture") or "",
            "variant": attrs.get("Variant") or None,
            "origin": origin,
            "origin_note": origin_note,
            "digest": digest,
            "digest_repo": digest_repo,
            "tagged_repo": tagged_repo,
        }

    # ------------------------------------------------------------------ #
    def pull_image(
        self,
        image_ref: str,
        mirrors: List[str],
        use_direct: bool = True,
        should_cancel: Optional[Callable[[], bool]] = None,
        on_progress: Optional[Callable[[Dict[str, Any]], None]] = None,
    ) -> Tuple[str, str]:
        """拉取镜像，返回 (最终使用的镜像引用, 源标签)。

        取消语义（强制关闭）：
          - should_cancel 由调用方提供（如 updater_service._is_cancelled）；
          - 每次拉取使用独立的 DockerClient，并由看门狗线程每 0.2s 轮询取消标志；
          - 一旦取消，看门狗直接 close() 该客户端：拉取连接被强制关闭，
            阻塞中的流式读取立即返回/抛错，Docker daemon 侧拉取随之中断，
            不会出现取消后任务一直挂着的情况；
          - 共享客户端仅在看门狗客户端创建失败时兜底，此时退化为协作式取消。

        通过 on_progress 上报的事件结构：
          {
            "phase": "preparing" | "downloading" | "extracting" | "ready",
            "status": <原始 Docker 状态字符串>,
            "layer_id": <当前事件关联的层 id，或 None>,
            "current": <已下载字节（累计，仅 downloading 阶段有意义）>,
            "total":   <总下载字节（累计）>,
            "layers_total": <当前已知的层总数>,
            "layers_downloaded": <已下载完成的层数>,
            "layers_extracted":  <已解压完成的层数>,
          }

        阶段判定：
          - preparing  : 还没有任何层被识别（manifest 阶段）
          - downloading: 有层还没下载完成（Download complete / Pull complete / Already exists）
          - extracting : 所有层都下载完成，但还有层未解压完成（Pull complete / Already exists）
          - ready      : 全部层已完成
        """
        candidates: List[Tuple[str, str]] = []
        # 所有已知 registry（docker.io/ghcr.io/quay.io/mcr.microsoft.com/gcr.io/
        # nvcr.io/docker.elastic.co）均优先经本代理走对应类型节点；未知 registry 直连。
        if is_known_registry(image_ref):
            for m in mirrors or []:
                m = m.strip()
                if not m:
                    continue
                nm = normalize_mirror(m)
                candidates.append((f"{nm}/{image_ref}", nm))
                # ---------- loopback 回退候选 ----------
                # daemon 对非 loopback 镜像源强制 HTTPS，而本代理只提供
                # HTTP，直接用局域网地址会报 "http: server gave HTTP
                # response to HTTPS client" 并退回直连（加速完全失效）。
                # Docker 默认允许 loopback 走 HTTP，故同端口的
                # 127.0.0.1 变体可在不改 daemon.json 的前提下命中代理。
                lb = _loopback_variant(nm)
                if lb:
                    candidates.append((f"{lb}/{image_ref}", lb))
        if use_direct or not candidates:
            candidates.append((image_ref, "direct"))

        if candidates:
            logger.info(
                "拉取源候选（顺序尝试）：%s",
                " | ".join(f"{lbl} -> {src}" for src, lbl in candidates),
            )

        # ============================================================
        #  独立拉取客户端 + 取消强杀看门狗
        # ============================================================
        pull_client = self.client
        can_force_close = False
        try:
            pull_client = docker.DockerClient.from_env()
            can_force_close = True
        except Exception as e:
            logger.warning("创建独立拉取客户端失败，回退共享客户端（取消退化为协作式）: %s", e)

        stop_watch = threading.Event()

        def _watch_cancel() -> None:
            while not stop_watch.wait(0.2):
                try:
                    if should_cancel and should_cancel():
                        logger.info("收到取消请求，强制关闭拉取连接（%s）", image_ref)
                        if can_force_close:
                            try:
                                pull_client.close()
                            except Exception:
                                pass
                        return
                except Exception:
                    return

        watcher: Optional[threading.Thread] = None
        if should_cancel is not None:
            watcher = threading.Thread(target=_watch_cancel, name="pull-cancel-watchdog", daemon=True)
            watcher.start()

        errors: List[str] = []
        try:
            for src, label in candidates:
                if should_cancel and should_cancel():
                    raise PullCancelled()

                # 按 layer 聚合：{layer_id: {"current", "total", "downloaded", "extracted"}}
                layers: Dict[str, Dict[str, Any]] = {}

                try:
                    logger.info("从 %s 拉取 %s", label, src)

                    for event in pull_client.api.pull(src, stream=True, decode=True):
                        if should_cancel and should_cancel():
                            logger.info("拉取 %s 被取消", src)
                            raise PullCancelled()

                        if not isinstance(event, dict):
                            continue

                        err = event.get("error") or (event.get("errorDetail") or {}).get("message")
                        if err:
                            raise RuntimeError(err)

                        status = (event.get("status") or "").strip()
                        lid = event.get("id")
                        detail = event.get("progressDetail") or {}
                        cur = detail.get("current")
                        tot = detail.get("total")

                        # ---------- 更新层状态 ----------
                        if lid:
                            entry = layers.setdefault(
                                lid,
                                {"current": 0, "total": 0, "downloaded": False, "extracted": False},
                            )

                            if isinstance(cur, int) and isinstance(tot, int) and tot > 0:
                                entry["total"] = tot
                                if cur > entry["current"]:
                                    delta = cur - entry["current"]
                                    entry["current"] = cur
                                    # ---------- 拉取速率采样 ----------
                                    # 按层累计字节的增量计速：与拉取是否经本
                                    # 代理无关（直连时 daemon 同样上报进度），
                                    # 因此顶栏速度在两条路径下都能实时显示。
                                    # 只认真实增量，"Download complete" 把
                                    # current 跳到 total 的那一下不计入，
                                    # 避免速度瞬间虚高。
                                    if delta > 0:
                                        log_pull_speed(delta)

                            if status == "Download complete":
                                entry["downloaded"] = True
                                if entry["total"] > 0:
                                    entry["current"] = entry["total"]
                            elif status == "Pull complete":
                                entry["downloaded"] = True
                                entry["extracted"] = True
                                if entry["total"] > 0:
                                    entry["current"] = entry["total"]
                            elif status == "Already exists":
                                entry["downloaded"] = True
                                entry["extracted"] = True

                        if on_progress is None:
                            continue

                        # ---------- 汇总 ----------
                        total_b = 0
                        cur_b = 0
                        layers_total = len(layers)
                        downloaded_cnt = 0
                        extracted_cnt = 0
                        for v in layers.values():
                            t = int(v.get("total") or 0)
                            c = int(v.get("current") or 0)
                            if t > 0:
                                total_b += t
                                cur_b += min(c, t)
                            if v.get("downloaded"):
                                downloaded_cnt += 1
                            if v.get("extracted"):
                                extracted_cnt += 1

                        # ---------- 判断阶段 ----------
                        if layers_total == 0:
                            phase = "preparing"
                        elif downloaded_cnt < layers_total:
                            phase = "downloading"
                        elif extracted_cnt < layers_total:
                            phase = "extracting"
                        else:
                            phase = "ready"

                        try:
                            on_progress(
                                {
                                    "phase": phase,
                                    "status": status,
                                    "layer_id": lid,
                                    "current": cur_b,
                                    "total": total_b,
                                    "layers_total": layers_total,
                                    "layers_downloaded": downloaded_cnt,
                                    "layers_extracted": extracted_cnt,
                                }
                            )
                        except Exception:
                            pass

                    # 强制关闭可能导致流静默结束（EOF 而非异常），取消时立即中断
                    if should_cancel and should_cancel():
                        logger.info("拉取 %s 连接已被强制关闭", src)
                        raise PullCancelled()

                    # ---------- 拉取收尾上报 ----------
                    if on_progress:
                        total_b = 0
                        cur_b = 0
                        for v in layers.values():
                            t = int(v.get("total") or 0)
                            c = int(v.get("current") or 0)
                            if t > 0:
                                total_b += t
                                cur_b += min(c, t)
                        try:
                            on_progress(
                                {
                                    "phase": "ready",
                                    "status": "Pull complete",
                                    "layer_id": None,
                                    "current": cur_b,
                                    "total": total_b,
                                    "layers_total": len(layers),
                                    "layers_downloaded": len(layers),
                                    "layers_extracted": len(layers),
                                }
                            )
                        except Exception:
                            pass

                    # ========================================================
                    #  代理前缀 tag 处理（V1.3.8 修复 RepoDigest 丢失）
                    # --------------------------------------------------------
                    #  历史行为：拉取后打上原始 tag，随即删除代理前缀 tag。
                    #  缺陷：RepoDigest 由 daemon 在 pull 时绑定在代理
                    #  repository 上（127.0.0.1:8000/repo@sha256:xxx）。删除
                    #  代理前缀 tag 会连带清空该镜像的全部 RepoDigests，而
                    #  img.tag() 只添加 RepoTags、不会重建 RepoDigest。结果
                    #  镜像变成「无 digest 的本地镜像」，被来源判定误判为
                    #  local_built，进而停止检测更新、拒绝后续更新（死锁）。
                    #  修复：保留代理前缀 tag 以保住 RepoDigest（指向代理），
                    #  来源判定据此归为 proxied，走内容级比对。镜像管理页的
                    #  「清理代理前缀标签」功能仍可供用户主动整理 tag。
                    # ========================================================
                    if src != image_ref:
                        try:
                            img = self.client.images.get(src)
                        except ImageNotFound:
                            img = None

                        if img is None:
                            logger.warning("拉取完成但未找到镜像 %s（src），跳过 tag 修正", src)
                        else:
                            try:
                                img.tag(image_ref)
                            except Exception as e:
                                logger.error("添加原始标签 %s 失败: %s", image_ref, e)
                                raise

                            # 保留代理前缀 tag：其 RepoDigest 是更新后继续
                            # 识别来源、做内容级比对的唯一凭据，不可删除。
                            kept_digests = [
                                d for d in (img.attrs.get("RepoDigests") or []) if d
                            ] if hasattr(img, "attrs") else []
                            logger.info(
                                "保留代理前缀标签 %s（同时保留原始标签 %s，RepoDigest %d 条用于后续比对）",
                                src,
                                image_ref,
                                len(kept_digests),
                            )

                    self._invalidate_images_cache()
                    return image_ref, label

                except PullCancelled:
                    raise
                except Exception as e:
                    err_msg = str(e)
                    logger.warning("从 %s 拉取 %s 失败: %s", label, src, err_msg)

                    if _is_http_https_mismatch(err_msg):
                        err_msg += (
                            "（提示：目标为 HTTP 镜像源，Docker daemon 对非 loopback "
                            "地址强制 HTTPS。已自动改用 127.0.0.1 同端口回退；"
                            "若回退也失败，需在 daemon.json 的 insecure-registries "
                            "中加入该地址并重启 Docker。）"
                        )
                    errors.append(f"{label}: {err_msg}")

            raise RuntimeError("所有拉取源均失败 -> " + "; ".join(errors))
        finally:
            stop_watch.set()
            if can_force_close:
                try:
                    pull_client.close()
                except Exception:
                    pass

    # ================================================================== #
    #  代理前缀标签工具
    # ================================================================== #
    @staticmethod
    def _strip_mirror_prefix(tag: str, prefixes: List[str]) -> Optional[str]:
        """从 tag 剥离已知前缀，返回原始 tag；无匹配返回 None。"""
        if not tag or not prefixes:
            return None
        t = tag
        t_lower = t.lower()
        for p in prefixes:
            if not p:
                continue
            p_lower = p.lower().rstrip("/")
            if t_lower.startswith(p_lower + "/"):
                return t[len(p_lower) + 1 :]
        return None

    @staticmethod
    def _is_mirror_prefix_tag(tag: str, prefixes: List[str]) -> bool:
        """判断 tag 是否以某个代理地址前缀开头。"""
        return DockerService._strip_mirror_prefix(tag, prefixes) is not None

    def cleanup_mirror_prefix_tags(self, mirror_prefixes: List[str]) -> Dict[str, Any]:
        """扫描所有镜像，删除以指定代理前缀开头的 tag。"""
        prefixes = [p.strip().rstrip("/") for p in (mirror_prefixes or []) if p and p.strip()]
        if not prefixes:
            return {"ok": True, "removed": [], "failed": [], "skipped": []}

        removed: List[str] = []
        failed: List[Dict[str, str]] = []
        skipped: List[str] = []

        try:
            images = list(self.client.images.list())
        except Exception as e:
            return {"ok": False, "error": str(e), "removed": [], "failed": [], "skipped": []}

        for img in images:
            tags = [t for t in (img.tags or []) if t]
            if not tags:
                continue

            prefix_tags = [t for t in tags if self._is_mirror_prefix_tag(t, prefixes)]
            if not prefix_tags:
                continue

            non_prefix_tags = [t for t in tags if t not in prefix_tags]
            if not non_prefix_tags:
                skipped.extend(prefix_tags)
                continue

            for t in prefix_tags:
                try:
                    self.client.images.remove(image=t, force=False, noprune=False)
                    removed.append(t)
                except Exception as e:
                    failed.append({"tag": t, "error": str(e)})

        self._invalidate_images_cache()
        logger.info(
            "代理前缀标签清理完成：删除 %d 个，跳过 %d 个（仅剩前缀），失败 %d 个",
            len(removed),
            len(skipped),
            len(failed),
        )
        return {"ok": True, "removed": removed, "failed": failed, "skipped": skipped}

    # ------------------------------------------------------------------ #
    @staticmethod
    def _build_create_kwargs(attrs: Dict[str, Any], image: str) -> Dict[str, Any]:
        cfg = attrs.get("Config") or {}
        hc = attrs.get("HostConfig") or {}
        ns = attrs.get("NetworkSettings") or {}

        kwargs: Dict[str, Any] = {"detach": True}

        if cfg.get("Env"):
            kwargs["environment"] = cfg["Env"]
        if cfg.get("Cmd"):
            kwargs["command"] = cfg["Cmd"]
        if cfg.get("Entrypoint"):
            kwargs["entrypoint"] = cfg["Entrypoint"]
        if cfg.get("WorkingDir"):
            kwargs["working_dir"] = cfg["WorkingDir"]
        if cfg.get("User"):
            kwargs["user"] = cfg["User"]
        if cfg.get("Hostname"):
            kwargs["hostname"] = cfg["Hostname"]
        if cfg.get("Labels"):
            kwargs["labels"] = cfg["Labels"]
        kwargs["tty"] = bool(cfg.get("Tty"))
        kwargs["stdin_open"] = bool(cfg.get("OpenStdin"))
        if cfg.get("StopSignal"):
            kwargs["stop_signal"] = cfg["StopSignal"]

        rp = hc.get("RestartPolicy") or {}
        if rp.get("Name"):
            kwargs["restart_policy"] = {
                "Name": rp["Name"],
                "MaximumRetryCount": int(rp.get("MaximumRetryCount") or 0),
            }
        if hc.get("Privileged"):
            kwargs["privileged"] = True
        if hc.get("CapAdd"):
            kwargs["cap_add"] = hc["CapAdd"]
        if hc.get("CapDrop"):
            kwargs["cap_drop"] = hc["CapDrop"]
        if hc.get("Dns"):
            kwargs["dns"] = hc["Dns"]
        if hc.get("Sysctls"):
            kwargs["sysctls"] = hc["Sysctls"]
        if hc.get("ReadonlyRootfs"):
            kwargs["read_only"] = True
        if hc.get("ExtraHosts"):
            kwargs["extra_hosts"] = list(hc["ExtraHosts"])
        if hc.get("Devices"):
            kwargs["devices"] = [f"{d['PathOnHost']}:{d['PathInContainer']}:{d['CgroupPermissions']}" for d in hc["Devices"]]

        net_mode = hc.get("NetworkMode")
        custom_nets = [n for n in (ns.get("Networks") or {}).keys() if n not in ("bridge", "host", "none")]
        if net_mode in ("host", "none"):
            kwargs["network_mode"] = net_mode
        elif custom_nets:
            kwargs["network"] = custom_nets[0]

        _net_mode_str = (net_mode or "").strip().lower()
        _ports_compatible = not (_net_mode_str == "host" or _net_mode_str.startswith("container:"))

        if _ports_compatible:
            port_bindings = hc.get("PortBindings") or {}
            ports: Dict[str, Any] = {}
            for cport, binds in port_bindings.items():
                if not binds:
                    continue
                if len(binds) == 1:
                    b = binds[0]
                    hp = b.get("HostPort")
                    hi = b.get("HostIp") or ""
                    if hp:
                        ports[cport] = (hi, int(hp)) if hi else int(hp)
                    else:
                        ports[cport] = None
                else:
                    entries = []
                    for b in binds:
                        hp = b.get("HostPort")
                        hi = b.get("HostIp") or ""
                        if hp:
                            entries.append((hi, int(hp)) if hi else int(hp))
                    if entries:
                        ports[cport] = entries
            if ports:
                kwargs["ports"] = ports
        else:
            if hc.get("PortBindings"):
                logger.info(
                    "network_mode=%s 与端口映射不兼容，已跳过 PortBindings（共 %d 条）",
                    net_mode,
                    len(hc.get("PortBindings") or {}),
                )

        # ==========================================================
        #  挂载重建（v1.3.3 重写）
        #
        #  历史问题：用 volumes={源: {"bind": 目标, "mode": 模式}} 字典下发时，
        #  docker-py 会把它**同时**写成两处：
        #    ① HostConfig.Binds  —— "源:目标:模式" 字符串列表；
        #    ② Config.Volumes    —— 目标路径列表。
        #  daemon 侧 registerMountPoints 会按目标路径唯一性校验 Binds/Mounts，
        #  而 Binds 字符串会被 daemon 重新解析（SplitN(raw, ":", 4) + path.Clean），
        #  与我们本地算出的目标可能不一致；Config.Volumes 又会让 daemon 走一遍
        #  匿名卷流程。两处叠加即出现 `400 Duplicate mount point: /app`。
        #
        #  新策略（三条同时成立才彻底断开该报错）：
        #  1. 只以容器 inspect 的 Mounts 列表为事实来源 —— 它由 daemon 的
        #     MountPoints（以规范化目标为键的 map）生成，**目标天然唯一**；
        #  2. 用 docker.types.Mount 下发（只写 HostConfig.Mounts），
        #     不再下发 HostConfig.Binds，杜绝 "源:目标:模式" 的二次解析歧义
        #     （Windows 盘符、尾斜杠、只读标记、卷名等）；
        #  3. 客户端不再下发 Config.Volumes，daemon 只会处理镜像声明的卷。
        # ==========================================================
        mounts: List[Mount] = []
        seen_targets: set = set()

        def _norm_mount_target(dest: Any) -> Optional[str]:
            """规范化容器内挂载目标路径。

            与 daemon 的 path.Clean 语义对齐：/app、/app/、/app/.、//app
            都会被折叠成同一个挂载点，若按原始字符串去重会漏判。
            """
            if not dest:
                return None
            normalized = posixpath.normpath(str(dest))
            segments = [p for p in normalized.split("/") if p]
            return "/" + "/".join(segments) if segments else "/"

        def _add_mount(target: str, source: str, mtype: str, read_only: bool) -> None:
            """登记一个挂载；目标重复时保留先出现的一条并告警。"""
            if target in seen_targets:
                logger.warning(
                    "挂载目标 %s 重复（已规范化），跳过：type=%s source=%s",
                    target, mtype, source,
                )
                return
            seen_targets.add(target)
            mount = Mount(target=target, source=source, type=mtype, read_only=read_only)
            if mtype == "bind":
                # 对齐 `docker run -v` 语义：源路径不存在时由 daemon 创建目录，
                # 而不是像 `--mount` 那样直接报 "bind source does not exist"。
                mount["BindOptions"] = {"CreateMountpoint": True}
            mounts.append(mount)

        skipped_tmpfs: List[str] = []
        for m in attrs.get("Mounts") or []:
            mtype = (m.get("Type") or "bind").lower()
            dest = _norm_mount_target(m.get("Destination"))
            if not dest:
                continue
            if mtype == "tmpfs":
                # tmpfs 走 HostConfig.Tmpfs，当前重建流程不还原（保持历史行为）
                skipped_tmpfs.append(dest)
                continue
            read_only = not bool(m.get("RW", True))
            if mtype == "volume":
                src = m.get("Name") or ""
                if not src:
                    logger.warning("命名卷挂载 %s 缺少卷名，已跳过", dest)
                    continue
                _add_mount(dest, src, "volume", read_only)
            elif mtype == "bind":
                src = m.get("Source") or ""
                if not src:
                    logger.warning("绑定挂载 %s 缺少源路径，已跳过", dest)
                    continue
                _add_mount(dest, src, "bind", read_only)
            else:
                logger.warning("暂不支持的挂载类型 %s（目标 %s），已跳过", mtype, dest)

        if not mounts:
            # 兜底：inspect 未给出 Mounts 时，退回解析 HostConfig.Binds。
            # 用 rsplit 从右切，兼容 Windows 盘符（C:\data:/app:rw）。
            for b in hc.get("Binds") or []:
                parts = str(b).rsplit(":", 2)
                if len(parts) < 2:
                    continue
                if len(parts) == 3:
                    src, dest, mode = parts
                else:
                    src, dest = parts
                    mode = "rw"
                dest = _norm_mount_target(dest)
                if not dest or not src:
                    continue
                is_abs = src.startswith("/") or (len(src) > 1 and src[1] == ":")
                _add_mount(dest, src, "bind" if is_abs else "volume", "ro" in mode.split(","))

        if skipped_tmpfs:
            logger.info("以下 tmpfs 挂载未重建（保持历史行为）：%s", ", ".join(skipped_tmpfs))

        if mounts:
            kwargs["mounts"] = mounts
            logger.info(
                "重建挂载 %d 个：%s",
                len(mounts),
                "; ".join(f"{m['Type']}:{m['Source']}->{m['Target']}" for m in mounts),
            )

        return kwargs

    # ------------------------------------------------------------------ #
    def recreate_container(self, container, new_image: str) -> Dict[str, Any]:
        attrs = container.attrs
        name = container.name
        was_running = container.status == "running"
        ns = attrs.get("NetworkSettings") or {}

        kwargs = self._build_create_kwargs(attrs, new_image)

        tmp_name = f"{name}-updater-tmp"
        try:
            stale = self.client.containers.get(tmp_name)
            logger.warning("清理残留临时容器 %s", tmp_name)
            stale.remove(force=True)
        except NotFound:
            pass

        logger.info(
            "用新镜像 %s 创建临时容器 %s（挂载 %d 个）",
            new_image, tmp_name, len(kwargs.get("mounts") or []),
        )
        new_container = self.client.containers.create(image=new_image, name=tmp_name, **kwargs)

        custom_nets = [n for n in (ns.get("Networks") or {}).keys() if n not in ("bridge", "host", "none")]
        first = kwargs.get("network")
        for n in custom_nets:
            if n == first:
                continue
            try:
                self.client.networks.get(n).connect(new_container)
            except Exception as e:
                logger.warning("连接网络 %s 失败: %s", n, e)

        if was_running:
            logger.info("停止容器 %s", name)
            try:
                container.stop(timeout=30)
            except Exception as e:
                logger.warning("停止容器失败: %s", e)

        logger.info("删除旧容器 %s", name)
        try:
            container.remove(force=True)
        except Exception as e:
            logger.error("删除旧容器失败，回滚临时容器: %s", e)
            try:
                new_container.remove(force=True)
            except Exception as e2:
                logger.error("回滚临时容器也失败: %s", e2)
            raise

        new_container.rename(name)
        if was_running:
            logger.info("启动新容器 %s", name)
            new_container.start()

        return {
            "id": new_container.id,
            "name": name,
            "image": new_image,
            "started": was_running,
        }

    # ================================================================== #
    #  镜像管理
    # ================================================================== #
    def _image_reference_counts(self) -> Dict[str, int]:
        counts: Dict[str, int] = {}
        try:
            for c in self.client.containers.list(all=True):
                attrs = c.attrs or {}
                img_id = attrs.get("Image") or ""
                if img_id:
                    counts[img_id] = counts.get(img_id, 0) + 1
        except Exception as e:
            logger.warning("统计镜像引用容器数量失败: %s", e)
        return counts

    @staticmethod
    def _resolve_container_count(img, counts: Dict[str, int]) -> int:
        if img.id and img.id in counts:
            return counts[img.id]

        if img.id:
            target_short = img.id.replace("sha256:", "")[:12]
            for k, v in counts.items():
                if k.startswith("sha256:"):
                    k_short = k[7:19]
                elif len(k) >= 12 and all(ch in "0123456789abcdef" for ch in k[:12].lower()):
                    k_short = k[:12]
                else:
                    continue
                if k_short == target_short:
                    return v

        try:
            n = int((img.attrs or {}).get("Containers") or 0)
            return max(0, n)
        except (TypeError, ValueError):
            return 0

    def list_images(
        self,
        mirror_prefixes: Optional[List[str]] = None,
    ) -> List[Dict[str, Any]]:
        """列出本地镜像，每个镜像一条记录。短时间内的重复调用复用缓存。"""
        prefixes = [p.strip().rstrip("/") for p in (mirror_prefixes or []) if p and p.strip()]
        cache_key = tuple(prefixes)

        now = time.monotonic()
        with self._images_cache_lock:
            if (
                self._images_cache is not None
                and self._images_cache_key == cache_key
                and now - self._images_cache_at < self._IMAGES_CACHE_TTL
            ):
                return self._images_cache

        counts = self._image_reference_counts()
        out: List[Dict[str, Any]] = []
        for img in self.client.images.list():
            attrs = img.attrs or {}
            raw_tags = list(img.tags or [])

            display_tags: List[str] = []
            seen: set = set()
            for t in raw_tags:
                stripped = self._strip_mirror_prefix(t, prefixes) if prefixes else None
                effective = stripped or t
                if effective and effective not in seen:
                    seen.add(effective)
                    display_tags.append(effective)

            try:
                size = int(attrs.get("Size") or 0)
            except (TypeError, ValueError):
                size = 0

            containers = self._resolve_container_count(img, counts)

            out.append(
                {
                    "id": img.id,
                    "short_id": (img.short_id or "").replace("sha256:", "")[:12],
                    "tags": display_tags,
                    "raw_tags": raw_tags,
                    "repo_digests": list(attrs.get("RepoDigests") or []),
                    "size": size,
                    "created": attrs.get("Created") or "",
                    "containers": containers,
                    "dangling": len(raw_tags) == 0,
                }
            )

        with self._images_cache_lock:
            self._images_cache = out
            self._images_cache_at = time.monotonic()
            self._images_cache_key = cache_key
        return out

    def _containers_using_image(self, image_ref: str) -> List[Dict[str, str]]:
        out: List[Dict[str, str]] = []
        if not image_ref:
            return out
        try:
            ref_short = image_ref.replace("sha256:", "")[:12]
            for c in self.client.containers.list(all=True):
                attrs = c.attrs or {}
                img_id = attrs.get("Image") or ""
                if not img_id:
                    continue
                match = False
                if img_id == image_ref:
                    match = True
                elif image_ref.startswith("sha256:") and img_id.startswith(image_ref):
                    match = True
                elif img_id.startswith(image_ref):
                    match = True
                elif img_id.replace("sha256:", "")[:12] == ref_short:
                    match = True
                if match:
                    out.append({"name": c.name, "id": c.id[:12], "status": c.status})
        except Exception as e:
            logger.debug("枚举镜像引用容器失败: %s", e)
        return out

    def remove_image(self, image_ref: str, force: bool = False, noprune: bool = False) -> Dict[str, Any]:
        using = self._containers_using_image(image_ref)

        try:
            self.client.images.remove(image=image_ref, force=force, noprune=noprune)
        except APIError as e:
            msg = str(e)
            low = msg.lower()
            if "conflict" in low or "image is being used" in low:
                if using:
                    detail = "、".join(f"{c['name']}（{c['status']}）" for c in using)
                    raise RuntimeError(f"镜像正在被以下容器引用，无法删除：{detail}。请先删除对应容器。") from e
                raise RuntimeError("镜像正在被容器引用，无法删除。请先删除对应容器。") from e
            raise RuntimeError(f"删除镜像失败：{msg}") from e
        except Exception as e:
            raise RuntimeError(f"删除镜像失败：{e}") from e

        self._invalidate_images_cache()
        logger.info("已删除镜像 %s (force=%s, noprune=%s)", image_ref, force, noprune)
        return {"ok": True, "image": image_ref, "force": force}

    def prune_images(self) -> Dict[str, Any]:
        result = self.client.images.prune(filters={"dangling": True}) or {}
        deleted = result.get("ImagesDeleted") or []
        untagged = [d.get("Untagged") for d in deleted if d.get("Untagged")]
        removed = [d.get("Deleted") for d in deleted if d.get("Deleted")]
        reclaimed = int(result.get("SpaceReclaimed") or 0)
        self._invalidate_images_cache()
        logger.info(
            "镜像清理完成：删除 %d 个，取消标签 %d 个，释放 %.2f MB",
            len(removed),
            len(untagged),
            reclaimed / 1024 / 1024,
        )
        return {
            "ok": True,
            "deleted": removed,
            "untagged": untagged,
            "deleted_count": len(removed),
            "space_reclaimed": reclaimed,
        }

    def prune_unused_images(self) -> Dict[str, Any]:
        counts = self._image_reference_counts()

        deleted_tags: List[str] = []
        failed: List[Dict[str, str]] = []
        freed = 0
        image_count = 0

        try:
            images = list(self.client.images.list())
        except Exception as e:
            raise RuntimeError(f"获取镜像列表失败：{e}") from e

        for img in images:
            tags = [t for t in (img.tags or []) if t]
            if not tags:
                continue
            if self._resolve_container_count(img, counts) > 0:
                continue

            try:
                size = int((img.attrs or {}).get("Size") or 0)
            except Exception:
                size = 0

            img_failed = False
            for tag in tags:
                try:
                    self.client.images.remove(image=tag, force=False, noprune=False)
                    deleted_tags.append(tag)
                except Exception as e:
                    failed.append({"image": tag, "error": str(e)})
                    img_failed = True

            if not img_failed:
                image_count += 1
                freed += size

        self._invalidate_images_cache()
        logger.info(
            "未使用镜像清理完成：删除 %d 个镜像（%d 个 tag），失败 %d 个，约释放 %.2f MB",
            image_count,
            len(deleted_tags),
            len(failed),
            freed / 1024 / 1024,
        )
        return {
            "ok": True,
            "deleted": deleted_tags,
            "failed": failed,
            "deleted_count": image_count,
            "deleted_tag_count": len(deleted_tags),
            "failed_count": len(failed),
            "space_reclaimed": freed,
        }


    # ================================================================== #
    #  构建缓存（已下载未清理的缓存）
    # ================================================================== #
    @staticmethod
    def _normalize_cache_entry(c: Dict[str, Any]) -> Dict[str, Any]:
        """把 daemon 返回的 BuildCache 原始条目归一化。"""

        def _int(v) -> int:
            try:
                return max(0, int(v or 0))
            except (TypeError, ValueError):
                return 0

        return {
            "id": str(c.get("ID") or ""),
            "parent": str(c.get("Parent") or ""),
            "type": str(c.get("Type") or ""),
            "description": str(c.get("Description") or ""),
            "in_use": bool(c.get("InUse")),
            "shared": bool(c.get("Shared")),
            "size": _int(c.get("Size")),
            "usage_count": _int(c.get("UsageCount")),
            "created_at": str(c.get("CreatedAt") or ""),
            "last_used_at": str(c.get("LastUsedAt") or ""),
        }

    def get_build_cache_info(self) -> Dict[str, Any]:
        """读取 Docker 构建缓存占用（docker system df 的 BuildCache）。

        返回：
          {
            "ok": bool,
            "count": 缓存条数,
            "in_use": 正在使用的缓存条数,
            "total_size": 缓存总字节,
            "reclaimable": 可清理字节（未被使用的缓存）,
            "entries": 缓存明细列表（verbose 模式可用时）,
            "error": 失败原因（ok=False 时）,
          }

        优先走 GET /system/df?verbose=1 取明细；旧 daemon 不支持时
        回退到 api.df() 汇总（此时 entries 为空列表）。
        """
        api = self.client.api
        entries: List[Dict[str, Any]] = []
        try:
            response = api._get(api._url("/system/df"), params={"verbose": 1})
            df = api._result(response, True) or {}
            raw_entries = [c for c in (df.get("BuildCache") or []) if isinstance(c, dict)]
            entries = [self._normalize_cache_entry(c) for c in raw_entries]
        except Exception as e:
            logger.warning("读取构建缓存明细失败，回退汇总模式: %s", e)
            try:
                df = api.df() or {}
                raw_entries = [c for c in (df.get("BuildCache") or []) if isinstance(c, dict)]
                entries = [self._normalize_cache_entry(c) for c in raw_entries]
            except Exception as e2:
                logger.warning("读取构建缓存信息失败: %s", e2)
                return {
                    "ok": False,
                    "error": str(e2),
                    "count": 0,
                    "in_use": 0,
                    "total_size": 0,
                    "reclaimable": 0,
                    "entries": [],
                }

        total = 0
        reclaimable = 0
        in_use = 0
        for c in entries:
            total += c["size"]
            if c["in_use"]:
                in_use += 1
            else:
                reclaimable += c["size"]

        return {
            "ok": True,
            "count": len(entries),
            "in_use": in_use,
            "total_size": total,
            "reclaimable": reclaimable,
            "entries": entries,
        }

    def prune_build_cache(self, ids: Optional[List[str]] = None) -> Dict[str, Any]:
        """清理 Docker 构建缓存（已下载未清理的缓存）。

        ids 为空：等价于 `docker builder prune`，清理全部未使用缓存。
        ids 非空：按 ID 精确清理（需 Docker Engine API v1.51+ 的 id 过滤器）；
                  旧版本 daemon 不支持 id 过滤时，回退为清理全部未使用缓存，
                  并在返回值的 note 字段说明。

        返回：
          {
            "ok": bool,
            "deleted_count": 实际删除条数,
            "space_reclaimed": 释放字节,
            "deleted_ids": 实际删除的缓存 ID 列表,
            "requested_count": 请求清理的条数（0 表示清理全部）,
            "note": 降级/偏差说明（可选）,
          }
        """
        api = self.client.api
        selected = [str(i).strip() for i in (ids or []) if str(i or "").strip()]

        note: Optional[str] = None
        try:
            if selected:
                if hasattr(api, "prune_builds"):
                    try:
                        result = api.prune_builds(filters={"id": selected}) or {}
                    except APIError as e:
                        logger.warning("按 ID 清理构建缓存失败，回退清理全部未使用缓存: %s", e)
                        note = "当前 Docker 版本不支持按条目精确清理，已改为清理全部未使用缓存"
                        result = api.prune_builds() or {}
                else:
                    raise RuntimeError(
                        "当前 docker-py 版本不支持按 ID 清理构建缓存，请升级 docker-py 或使用「清理全部」"
                    )
            else:
                if hasattr(api, "prune_builds"):
                    result = api.prune_builds() or {}
                else:
                    # docker-py 未提供该高层方法时，直接调用 Engine API
                    response = api._post_json(api._url("/build/prune"), None)
                    result = api._result(response, True) or {}
        except RuntimeError:
            raise
        except Exception as e:
            raise RuntimeError(f"清理构建缓存失败：{e}") from e

        deleted = result.get("CachesDeleted") or []
        deleted_ids = [str(d) for d in deleted if d]
        try:
            reclaimed = max(0, int(result.get("SpaceReclaimed") or 0))
        except (TypeError, ValueError):
            reclaimed = 0

        # daemon 忽略 id 过滤时实际删除可能超出选择范围，如实提示
        if selected and not note:
            sel = set(selected)
            extra = [d for d in deleted_ids if d not in sel]
            if extra:
                note = f"Docker 未按 ID 精确清理，实际额外删除 {len(extra)} 条未使用缓存"

        logger.info(
            "构建缓存清理完成：删除 %d 条，释放 %.2f MB%s",
            len(deleted_ids),
            reclaimed / 1024 / 1024,
            f"（{note}）" if note else "",
        )
        return {
            "ok": True,
            "deleted_count": len(deleted_ids),
            "space_reclaimed": reclaimed,
            "deleted_ids": deleted_ids,
            "requested_count": len(selected),
            "note": note,
        }


docker_service = DockerService()
