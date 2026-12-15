"""Registry v2 客户端（查询远程 digest）。"""

from __future__ import annotations

import base64
import hashlib
import logging
import re
import threading
import time
from typing import Dict, List, Optional, Tuple

import requests

from app.config import config

logger = logging.getLogger("dockerassistant.registry")

DOCKER_HUB_REGISTRIES = {"registry-1.docker.io", "docker.io", "index.docker.io"}

# 已知 registry host → 类型（非 Docker Hub 也纳入，供拉取阶段决定是否走代理）
# 与 updater_service._KNOWN_REGISTRY_PREFIXES / proxy_manager.DEFAULT_ROUTE_ALIASES 保持一致
KNOWN_REGISTRY_HOSTS: Dict[str, str] = {
    "registry-1.docker.io": "dockerhub",
    "docker.io": "dockerhub",
    "index.docker.io": "dockerhub",
    "ghcr.io": "ghcr",
    "gcr.io": "gcr",
    "k8s.gcr.io": "gcr",
    "registry.k8s.io": "gcr",
    "quay.io": "quay",
    "mcr.microsoft.com": "mcr",
    "nvcr.io": "nvcr",
    "docker.elastic.co": "elastic",
}

# 各类型官方默认源 host（代理无可用节点时的 fallback，避免非 Hub 镜像落到 Docker Hub）
DEFAULT_REGISTRY_HOST_BY_TYPE: Dict[str, str] = {
    "dockerhub": "registry-1.docker.io",
    "ghcr": "ghcr.io",
    "gcr": "gcr.io",
    "quay": "quay.io",
    "mcr": "mcr.microsoft.com",
    "nvcr": "nvcr.io",
    "elastic": "docker.elastic.co",
}

ACCEPT_HEADERS = ", ".join(
    [
        "application/vnd.docker.distribution.manifest.v2+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.v1+json",
    ]
)


# ============================================================
#  解析工具
# ============================================================


def parse_image_reference(ref: str) -> Tuple[str, str, str]:
    """拆解镜像引用为 (registry, repository, tag)。"""
    ref = (ref or "").strip()
    if "@" in ref:
        ref = ref.split("@", 1)[0]

    tag = "latest"
    last = ref.rsplit("/", 1)[-1]
    if ":" in last:
        ref, tag = ref.rsplit(":", 1)

    parts = ref.split("/")
    if len(parts) == 1:
        registry, repository = "registry-1.docker.io", f"library/{ref}"
    elif "." in parts[0] or ":" in parts[0] or parts[0] == "localhost":
        registry, repository = parts[0], "/".join(parts[1:])
    else:
        registry, repository = "registry-1.docker.io", ref
    return registry, repository, tag


def normalize_mirror(mirror: str) -> str:
    m = (mirror or "").strip()
    m = re.sub(r"^https?://", "", m)
    return m.rstrip("/")


def is_dockerhub(image_ref: str) -> bool:
    registry, _, _ = parse_image_reference(image_ref)
    return registry in DOCKER_HUB_REGISTRIES


def is_known_registry(image_ref: str) -> bool:
    """是否为已知 registry（含 Docker Hub / ghcr / quay / mcr / gcr / nvcr / elastic）。

    已知 registry 的镜像拉取应经本代理路由到对应类型节点；未知 registry 保持直连。
    """
    registry, _, _ = parse_image_reference(image_ref)
    return registry.lower() in KNOWN_REGISTRY_HOSTS


# ============================================================
#  熔断器
# ============================================================


class CircuitBreaker:
    """按镜像源维护失败计数，连续失败达阈值后进入冷却。"""

    def __init__(self, threshold: int = 3, cooldown: int = 300) -> None:
        self.threshold = max(1, int(threshold))
        self.cooldown = max(10, int(cooldown))
        self._lock = threading.RLock()
        self._failures: Dict[str, int] = {}
        self._opened_at: Dict[str, float] = {}

    def _state_locked(self, key: str) -> str:
        opened = self._opened_at.get(key)
        if opened is None:
            return "closed"
        if time.time() - opened >= self.cooldown:
            return "half-open"
        return "open"

    def state(self, key: str) -> str:
        with self._lock:
            return self._state_locked(key)

    def allow(self, key: str) -> bool:
        return self.state(key) != "open"

    def remaining(self, key: str) -> int:
        with self._lock:
            opened = self._opened_at.get(key)
            if opened is None:
                return 0
            return max(0, int(self.cooldown - (time.time() - opened)))

    def record_success(self, key: str) -> None:
        with self._lock:
            was_open = key in self._opened_at
            self._failures.pop(key, None)
            self._opened_at.pop(key, None)
        if was_open:
            logger.warning("[熔断] 镜像源 [%s] 探测成功，已恢复启用", key)

    def record_failure(self, key: str) -> None:
        with self._lock:
            was_open = key in self._opened_at
            count = self._failures.get(key, 0) + 1
            if was_open or count >= self.threshold:
                self._failures[key] = 0
                self._opened_at[key] = time.time()
                tripped = True
            else:
                self._failures[key] = count
                tripped = False
        if was_open:
            logger.warning("[熔断] 镜像源 [%s] 半开探测失败，继续熔断 %d 秒", key, self.cooldown)
        elif tripped:
            logger.warning("[熔断] 镜像源 [%s] 连续失败 %d 次，冷却 %d 秒", key, count, self.cooldown)


breaker = CircuitBreaker(threshold=3, cooldown=300)


# ============================================================
#  线程级 HTTP Session 复用
#    get_remote_digest 在 executor 线程中被并发调用，
#    按线程各持一个 requests.Session：既保留连接池 / keep-alive，
#    又避免多线程共享 Session 的并发安全问题。
# ============================================================
_thread_local = threading.local()

# ---- Bearer / Basic token 缓存（进程级）----
# 同一次检测中 HEAD 探测与 manifest 查询会连续访问同一 registry/repository，
# 旧逻辑每次都重做 GET /v2/ challenge + token 换取，鉴权往返翻倍。
# token 按 (scheme, registry, repository, 凭据) 缓存，短 TTL 防止过期失效；
# 收到 401/403 时主动失效，下一次调用重新换取。
_AUTH_CACHE_TTL = 240.0  # 4 分钟（Docker Hub token 通常 5 分钟有效）
_NO_AUTH = object()  # 哨兵：registry 公开，无需 Authorization 头
_auth_cache: Dict[Tuple[str, str, str, str, str], Tuple[object, float]] = {}
_auth_cache_lock = threading.Lock()


def _auth_key(scheme, registry, repository, username, password) -> Tuple[str, str, str, str, str]:
    return (scheme, registry, repository, username or "", password or "")


def _auth_cache_get(key) -> Tuple[bool, Optional[str]]:
    with _auth_cache_lock:
        item = _auth_cache.get(key)
    if item is None:
        return False, None
    value, ts = item
    if time.time() - ts > _AUTH_CACHE_TTL:
        with _auth_cache_lock:
            _auth_cache.pop(key, None)
        return False, None
    if value is _NO_AUTH:
        return True, None
    return True, str(value)


def _auth_cache_set(key, value) -> None:
    with _auth_cache_lock:
        _auth_cache[key] = (value, time.time())


def _auth_cache_invalidate(key) -> None:
    with _auth_cache_lock:
        _auth_cache.pop(key, None)


def _get_session() -> requests.Session:
    s = getattr(_thread_local, "session", None)
    if s is None:
        s = requests.Session()
        _thread_local.session = s
    return s


# ============================================================
#  Registry v2 查询
# ============================================================


def _fetch_auth(session, scheme, registry, repository, username, password) -> Optional[str]:
    key = _auth_key(scheme, registry, repository, username, password)
    hit, cached = _auth_cache_get(key)
    if hit:
        return cached

    base = f"{scheme}://{registry}"
    try:
        r = session.get(f"{base}/v2/", timeout=10)
    except requests.RequestException:
        return None
    if r.status_code != 401:
        # 公开 registry（无 challenge）无需 token，缓存哨兵避免每次重复 GET /v2/
        _auth_cache_set(key, _NO_AUTH)
        return None
    challenge = r.headers.get("WWW-Authenticate", "")
    low = challenge.lower()

    if low.startswith("bearer"):
        params = {}
        for part in re.split(r",\s*", challenge[len("bearer ") :]):
            if "=" in part:
                k, v = part.split("=", 1)
                params[k.strip()] = v.strip().strip('"')
        realm = params.get("realm")
        if not realm:
            return None
        auth = (username, password) if username and password else None
        try:
            tr = session.get(
                realm,
                params={
                    "service": params.get("service", ""),
                    "scope": params.get("scope", f"repository:{repository}:pull"),
                },
                auth=auth,
                timeout=15,
            )
            tr.raise_for_status()
            data = tr.json()
        except Exception as e:
            logger.debug("token 获取失败: %s", e)
            return None
        token = data.get("token") or data.get("access_token")
        auth = f"Bearer {token}" if token else None
        if auth:
            _auth_cache_set(key, auth)
        return auth

    if low.startswith("basic") and username and password:
        creds = base64.b64encode(f"{username}:{password}".encode()).decode()
        auth = f"Basic {creds}"
        _auth_cache_set(key, auth)
        return auth
    return None


def get_remote_digest(image_ref, mirror=None, username=None, password=None, timeout=20) -> Optional[str]:
    digest, _err = get_remote_digest_detailed(
        image_ref, mirror=mirror, username=username, password=password, timeout=timeout
    )
    return digest


def get_remote_digest_detailed(
    image_ref, mirror=None, username=None, password=None, timeout=20
) -> Tuple[Optional[str], Optional[str]]:
    """查询远程 digest，并区分失败原因。

    返回 (digest, error_kind)：
      digest     成功时的 digest，失败为 None
      error_kind None      —— 成功
                 "not_found" —— registry 可达，但该标签不存在（404）
                 "unreachable" —— 网络异常 / registry 不可达 / 5xx
                 "auth"      —— 鉴权失败（401/403）
    """
    target = f"{normalize_mirror(mirror)}/{image_ref}" if mirror else image_ref
    registry, repository, tag = parse_image_reference(target)

    saw_not_found = False
    saw_auth = False

    for scheme in ("https", "http"):
        try:
            session = _get_session()
            headers = {"Accept": ACCEPT_HEADERS}
            auth = _fetch_auth(session, scheme, registry, repository, username, password)
            if auth:
                headers["Authorization"] = auth
            url = f"{scheme}://{registry}/v2/{repository}/manifests/{tag}"
            r = session.head(url, headers=headers, timeout=timeout, allow_redirects=True)
            if r.status_code == 405:
                r = session.get(url, headers=headers, timeout=timeout, allow_redirects=True)
            if r.status_code in (401, 403):
                # 缓存 token 可能已过期：失效后重取并重试一次
                _auth_cache_invalidate(_auth_key(scheme, registry, repository, username, password))
                auth = _fetch_auth(session, scheme, registry, repository, username, password)
                if auth:
                    headers["Authorization"] = auth
                    r = session.head(url, headers=headers, timeout=timeout, allow_redirects=True)
                    if r.status_code == 405:
                        r = session.get(url, headers=headers, timeout=timeout, allow_redirects=True)
            if r.status_code == 200:
                digest = r.headers.get("Docker-Content-Digest")
                if digest:
                    return digest, None
                if r.content:
                    return "sha256:" + hashlib.sha256(r.content).hexdigest(), None
            if r.status_code == 404:
                # registry 明确回答「该标签不存在」——这是确定结论，不是故障
                saw_not_found = True
                continue
            if r.status_code in (401, 403):
                saw_auth = True
                continue
            if r.status_code == 400:
                saw_not_found = True
                continue
        except requests.RequestException as e:
            logger.debug("请求 %s 失败 (%s): %s", target, scheme, e)
            continue

    if saw_not_found:
        return None, "not_found"
    if saw_auth:
        return None, "auth"
    return None, "unreachable"


# ============================================================
#  远程 manifest 查询（内容级比对用）
# ============================================================

# manifest list / OCI index 的 mediaType
MANIFEST_LIST_TYPES = {
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.index.v1+json",
}


def _pick_platform_manifest(
    manifests: List[Dict[str, Any]],
    os_type: Optional[str] = None,
    arch: Optional[str] = None,
    variant: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    """从 manifest list 中挑选与本地平台匹配的子 manifest。

    匹配优先级：完整匹配(os+arch+variant) → os+arch → 仅 arch →
    唯一候选。找不到返回 None（由调用方决定是否降级）。
    """
    if not manifests:
        return None

    def _plat(m: Dict[str, Any]) -> Dict[str, Any]:
        p = m.get("platform") or {}
        return {
            "os": (p.get("os") or "").lower(),
            "architecture": (p.get("architecture") or "").lower(),
            "variant": (p.get("variant") or "").lower(),
        }

    want_os = (os_type or "").lower()
    want_arch = (arch or "").lower()
    want_variant = (variant or "").lower()

    # 1) 完整匹配
    for m in manifests:
        p = _plat(m)
        if want_os and p["os"] != want_os:
            continue
        if want_arch and p["architecture"] != want_arch:
            continue
        if want_variant and p["variant"] and p["variant"] != want_variant:
            continue
        if want_os and not p["os"]:
            continue
        return m

    # 2) 仅 arch 匹配（平台信息缺失的条目也算候选）
    if want_arch:
        for m in manifests:
            p = _plat(m)
            if p["architecture"] == want_arch:
                return m

    # 3) 只有一个候选时直接采用
    if len(manifests) == 1:
        return manifests[0]
    return None


def get_remote_manifest_info(
    image_ref,
    mirror=None,
    username=None,
    password=None,
    timeout=20,
    os_type: Optional[str] = None,
    arch: Optional[str] = None,
    variant: Optional[str] = None,
    resolve_config: bool = False,
) -> Optional[Dict[str, Any]]:
    """查询远程 manifest，返回内容级比对所需信息。

    返回结构：
      {
        "digest": "sha256:...",        # manifest（或 manifest list）的 digest
        "is_list": bool,                # 是否为多架构 manifest list
        "platform": str | None,         # 实际选中的平台描述
        "media_type": str | None,
        "config_digest": str | None,    # 匹配平台的 image config digest
        "config_resolved": bool,        # config_digest 是否已真正取到
      }
    任何环节失败均返回 None（调用方按「远程不可达」处理）。

    resolve_config=False 时，多架构镜像只解析 manifest list、定位到平台子
    manifest 的 digest，**不**额外请求子 manifest —— config digest 只在
    需要做内容级比对时才取（懒加载），避免每次检测都多打一次请求。
    """
    target = f"{normalize_mirror(mirror)}/{image_ref}" if mirror else image_ref
    registry, repository, tag = parse_image_reference(target)

    for scheme in ("https", "http"):
        try:
            session = _get_session()
            headers = {"Accept": ACCEPT_HEADERS}
            auth = _fetch_auth(session, scheme, registry, repository, username, password)
            if auth:
                headers["Authorization"] = auth

            url = f"{scheme}://{registry}/v2/{repository}/manifests/{tag}"
            r = session.get(url, headers=headers, timeout=timeout, allow_redirects=True)
            if r.status_code in (401, 403):
                _auth_cache_invalidate(_auth_key(scheme, registry, repository, username, password))
                auth = _fetch_auth(session, scheme, registry, repository, username, password)
                if auth:
                    headers["Authorization"] = auth
                    r = session.get(url, headers=headers, timeout=timeout, allow_redirects=True)
            if r.status_code != 200:
                continue

            digest = r.headers.get("Docker-Content-Digest")
            try:
                body = r.json()
            except Exception:
                body = None
            if not isinstance(body, dict):
                if digest:
                    return {
                        "digest": digest,
                        "is_list": False,
                        "platform": None,
                        "media_type": r.headers.get("Content-Type"),
                        "config_digest": None,
                        "config_resolved": False,
                    }
                continue

            if not digest:
                digest = "sha256:" + hashlib.sha256(r.content).hexdigest()

            media_type = body.get("mediaType") or r.headers.get("Content-Type")
            sub_manifests = body.get("manifests")

            # ---- 单架构 manifest：config digest 直接在 body 里 ----
            if media_type not in MANIFEST_LIST_TYPES and not isinstance(sub_manifests, list):
                cfg = body.get("config") or {}
                cfg_digest = cfg.get("digest")
                return {
                    "digest": digest,
                    "is_list": False,
                    "platform": None,
                    "media_type": media_type,
                    "config_digest": cfg_digest,
                    "config_resolved": bool(cfg_digest),
                }

            # ---- 多架构 manifest list：按平台挑子 manifest ----
            picked = _pick_platform_manifest(sub_manifests or [], os_type, arch, variant)
            if picked is None:
                # 无法确定平台子 manifest：只返回 list digest，内容级比对不可用
                return {
                    "digest": digest,
                    "is_list": True,
                    "platform": None,
                    "media_type": media_type,
                    "config_digest": None,
                    "config_resolved": False,
                }

            sub_digest = picked.get("digest")
            plat = picked.get("platform") or {}
            platform_desc = "/".join(
                x for x in (plat.get("os"), plat.get("architecture"), plat.get("variant")) if x
            )
            base_info = {
                "digest": digest,
                "is_list": True,
                "platform": platform_desc or None,
                "media_type": media_type,
                "config_digest": None,
                "config_resolved": False,
            }
            if not sub_digest or not resolve_config:
                return base_info

            sub_url = f"{scheme}://{registry}/v2/{repository}/manifests/{sub_digest}"
            sub = session.get(sub_url, headers=headers, timeout=timeout, allow_redirects=True)
            if sub.status_code != 200:
                return base_info
            try:
                sub_body = sub.json()
            except Exception:
                return base_info
            if not isinstance(sub_body, dict):
                return base_info
            cfg_digest = (sub_body.get("config") or {}).get("digest")
            base_info["config_digest"] = cfg_digest
            base_info["config_resolved"] = bool(cfg_digest)
            return base_info
        except requests.RequestException as e:
            logger.debug("请求 manifest %s 失败 (%s): %s", target, scheme, e)
            continue
    return None


def get_remote_manifest_infos_multi(
    image_ref: str,
    mirrors: List[str],
    username: Optional[str] = None,
    password: Optional[str] = None,
    use_direct: bool = True,
    os_type: Optional[str] = None,
    arch: Optional[str] = None,
    variant: Optional[str] = None,
    resolve_config: bool = False,
    preferred_source: Optional[str] = None,
) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """依次尝试所有镜像源，再直连。返回 (manifest_info, source)。

    preferred_source：若调用方在 HEAD 探测阶段已确认某源可达，传入该源 key，
    则优先从它取 manifest，避免再次从头遍历（含失败源）造成重复请求。
    """
    # 构造 (mirror, key) 候选；preferred_source 命中的排到最前
    candidates: List[Tuple[Optional[str], str]] = []
    for m in mirrors or []:
        m = (m or "").strip()
        if not m:
            continue
        candidates.append((m, normalize_mirror(m)))
    if use_direct:
        candidates.append((None, parse_image_reference(image_ref)[0]))

    if preferred_source:
        candidates.sort(key=lambda x: 0 if x[1] == preferred_source else 1)

    for m, key in candidates:
        info = get_remote_manifest_info(
            image_ref,
            mirror=m,
            username=username,
            password=password,
            os_type=os_type,
            arch=arch,
            variant=variant,
            resolve_config=resolve_config,
        )
        if info:
            return info, key

    return None, None


def _probe_source(key, image_ref, mirror, username, password) -> Optional[str]:
    digest, _err = _probe_source_detailed(key, image_ref, mirror, username, password)
    return digest


def _probe_source_detailed(key, image_ref, mirror, username, password) -> Tuple[Optional[str], Optional[str]]:
    """探测单个镜像源，返回 (digest, error_kind)。

    error_kind 语义同 get_remote_digest_detailed；404（标签不存在）是确定结论，
    **不计入熔断失败**——镜像源本身是健康的，只是没有这个标签。
    """
    if not breaker.allow(key):
        logger.warning("[跳过] 镜像源 [%s] 熔断中（剩余 %d 秒）", key, breaker.remaining(key))
        return None, "unreachable"
    state = breaker.state(key)
    if state == "half-open":
        logger.info("[熔断] 镜像源 [%s] 冷却结束，半开探测：%s", key, image_ref)
    else:
        logger.info("[检测] 镜像源 [%s] 查询 %s", key, image_ref)

    digest, err = get_remote_digest_detailed(
        image_ref, mirror=mirror, username=username, password=password
    )
    if digest:
        breaker.record_success(key)
        logger.info("[成功] 镜像源 [%s] 返回 digest %s（%s）", key, digest, image_ref)
    elif err == "not_found":
        # 标签不存在是确定答案，不是镜像源故障 —— 记成功，避免误熔断健康节点
        breaker.record_success(key)
        logger.info("[检测] 镜像源 [%s] 返回 404：标签不存在（%s）", key, image_ref)
    else:
        breaker.record_failure(key)
    return digest, err


def get_remote_digests_multi(
    image_ref: str,
    mirrors: List[str],
    username: Optional[str] = None,
    password: Optional[str] = None,
    use_direct: bool = True,
) -> Tuple[Optional[str], Optional[str]]:
    """依次尝试所有镜像源，再直连。返回 (digest, source)。"""
    digest, _source, _err = get_remote_digests_multi_detailed(
        image_ref, mirrors, username, password, use_direct
    )
    return digest, _source


def get_remote_digests_multi_detailed(
    image_ref: str,
    mirrors: List[str],
    username: Optional[str] = None,
    password: Optional[str] = None,
    use_direct: bool = True,
) -> Tuple[Optional[str], Optional[str], Optional[str]]:
    """依次尝试所有镜像源，再直连。返回 (digest, source, error_kind)。

    error_kind：全部源均未命中时的失败原因（not_found / auth / unreachable）。
    任一源返回 404 时记为 not_found（registry 可达、标签确实不存在）。
    """
    saw_not_found = False
    saw_auth = False

    for m in mirrors or []:
        m = (m or "").strip()
        if not m:
            continue
        key = normalize_mirror(m)
        d, err = _probe_source_detailed(key, image_ref, m, username, password)
        if d:
            return d, key, None
        if err == "not_found":
            saw_not_found = True
        elif err == "auth":
            saw_auth = True

    if use_direct:
        key = parse_image_reference(image_ref)[0]
        d, err = _probe_source_detailed(key, image_ref, None, username, password)
        if d:
            return d, key, None
        if err == "not_found":
            saw_not_found = True
        elif err == "auth":
            saw_auth = True

    if saw_not_found:
        return None, None, "not_found"
    if saw_auth:
        return None, None, "auth"
    return None, None, "unreachable"
