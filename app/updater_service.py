"""容器更新核心逻辑。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

from fastapi import HTTPException
from sqlmodel import Session, select

from app.config import DATA_DIR, config, save_config
from app.core import progress, log_handler
from app.db import engine, ProxyNode, get_shanghai_time
from app.docker_service import docker_service, PullCancelled
from app.registry import (
    DOCKER_HUB_REGISTRIES,
    get_remote_digests_multi_detailed,
    get_remote_manifest_infos_multi,
    parse_image_reference,
)
from app import traffic as traffic_logger

logger = logging.getLogger("dockerassistant.updater")

STATE_FILE = DATA_DIR / "updater_results.json"

# 全局状态
state_lock = asyncio.Lock()
check_results: Dict[str, Dict[str, Any]] = {}
last_check_time: Optional[str] = None
running_updates: Dict[str, str] = {}
check_in_progress: bool = False
container_checking: Dict[str, bool] = {}

# 更新取消标志：{容器名: True}
cancel_requested: Dict[str, bool] = {}


# ============================================================
#  registry 类型判断
# ============================================================

_KNOWN_REGISTRY_PREFIXES: Dict[str, str] = {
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


def _detect_registry_type(image_ref: str) -> Optional[str]:
    try:
        registry, _, _ = parse_image_reference(image_ref)
    except Exception:
        return None

    if not registry:
        return None

    return _KNOWN_REGISTRY_PREFIXES.get(registry.lower())


def _resolve_check_source(image_ref: str) -> Tuple[List[str], bool, str]:
    registry_type = _detect_registry_type(image_ref)
    raw_mirrors = [m.strip() for m in (config.updater.mirrors or []) if (m or "").strip()]

    if registry_type is not None:
        prioritized: List[str] = []
        if "local" in raw_mirrors:
            prioritized.append("local")
        for m in raw_mirrors:
            if m != "local":
                prioritized.append(m)
        if not prioritized:
            prioritized = ["local"]

        use_direct = bool(config.updater.use_direct)
        reason = f"已知 registry [{registry_type}]，走节点路由"
        logger.info("[检测策略] %s → %s（mirrors=%s, use_direct=%s）", image_ref, reason, prioritized, use_direct)
        return prioritized, use_direct, reason

    reason = "未知 registry，直接使用直连"
    logger.info("[检测策略] %s → %s", image_ref, reason)
    return [], True, reason


def _expand_mirrors_for_check(mirrors: List[str]) -> List[str]:
    """检查阶段：把 'local' 展开为内置代理地址。"""
    local_url = f"http://127.0.0.1:{config.server.port}"
    out: List[str] = []
    for m in mirrors or []:
        m = (m or "").strip()
        if not m:
            continue
        if m == "local":
            out.append(local_url)
        else:
            out.append(m)
    return out


# ============================================================
#  拉取阶段：本代理在 daemon 视角下的可达地址
# ============================================================
def _resolve_local_mirror_for_daemon() -> str:
    """计算 daemon 视角下本代理的可达 host:port（不含协议）。"""
    explicit = (getattr(config.updater, "local_mirror_url", "") or "").strip()
    if explicit:
        return re.sub(r"^https?://", "", explicit).rstrip("/")

    host = (config.server.host or "").strip()
    port = int(config.server.port or 8000)

    if not host or host in ("0.0.0.0", "::", "[::]"):
        host = "127.0.0.1"

    host = re.sub(r"^https?://", "", host).rstrip("/")

    if ":" in host and not host.startswith("["):
        return host

    return f"{host}:{port}"


def _expand_mirrors_for_pull(mirrors: List[str]) -> List[str]:
    """拉取阶段：把 'local' 展开为 daemon 视角下本代理的 host:port。"""
    out: List[str] = []
    for m in mirrors or []:
        m = (m or "").strip()
        if not m:
            continue
        if m == "local":
            local = _resolve_local_mirror_for_daemon()
            if local:
                out.append(local)
        else:
            out.append(m)
    return out


# ============================================================
#  拉取记录（更新器补记）
# ============================================================
def _pull_record_image_tag(target: str) -> Tuple[str, str]:
    """把镜像引用拆成拉取记录用的 (image, tag)。

    与代理侧记录的命名保持一致：Docker Hub 镜像去掉 registry 与
    library/ 前缀（如 nginx），其他镜像保留 registry/repository
    （如 ghcr.io/user/app）。
    """
    try:
        registry, repository, tag = parse_image_reference(target or "")
    except Exception:
        return (target or "").strip(), "latest"
    if registry in DOCKER_HUB_REGISTRIES:
        if repository.startswith("library/"):
            repository = repository[len("library/") :]
        return repository, tag
    return f"{registry}/{repository}", tag


# ============================================================
#  代理前缀标签：收集 + 清理
# ============================================================
def get_local_mirror_prefixes() -> List[str]:
    """返回所有可能作为本代理前缀的 host:port 列表。"""
    prefixes: List[str] = []

    local = _resolve_local_mirror_for_daemon()
    if local:
        prefixes.append(local)

    port = int(config.server.port or 8000)
    for h in ("127.0.0.1", "localhost"):
        p = f"{h}:{port}"
        if p not in prefixes:
            prefixes.append(p)

    explicit = (getattr(config.updater, "local_mirror_url", "") or "").strip()
    if explicit:
        p = re.sub(r"^https?://", "", explicit).rstrip("/")
        if p and p not in prefixes:
            prefixes.append(p)

    seen: set = set()
    out: List[str] = []
    for p in prefixes:
        p = p.strip().rstrip("/")
        if p and p.lower() not in seen:
            seen.add(p.lower())
            out.append(p)
    return out


def cleanup_mirror_tags() -> Dict[str, Any]:
    """清理所有镜像上以本地代理地址为前缀的 tag。"""
    prefixes = get_local_mirror_prefixes()
    logger.info("开始清理代理前缀标签，前缀列表：%s", prefixes)
    return docker_service.cleanup_mirror_prefix_tags(prefixes)


# ============================================================
#  镜像加速就绪判断
# ============================================================
def _has_available_proxy() -> bool:
    try:
        with Session(engine) as session:
            node = session.exec(
                select(ProxyNode)
                .where(ProxyNode.enabled == True)  # noqa: E712
                .where(ProxyNode.manually_disabled == False)  # noqa: E712
                .where(ProxyNode.latency < config.health_check.disable_threshold)
            ).first()
            return node is not None
    except Exception:
        return False


# ============================================================
#  容器状态统计
# ============================================================
def get_container_summary() -> Dict[str, int]:
    total = len(check_results)
    updatable = 0
    error = 0
    for r in check_results.values():
        if r.get("error"):
            error += 1
        elif r.get("update_available"):
            updatable += 1
    return {
        "total": total,
        "updatable": updatable,
        "error": error,
        "checking": sum(1 for v in container_checking.values() if v),
    }


# ============================================================
#  启动时判断
# ============================================================
def should_run_check() -> bool:
    interval_minutes = max(5, int(config.updater.check_interval_minutes or 60))

    if not last_check_time:
        logger.info("[startup] 未找到容器检测记录，触发首次容器检测")
        return True

    try:
        last_dt = datetime.fromisoformat(last_check_time)
    except Exception as e:
        logger.warning(f"[startup] last_check_time 解析失败（{last_check_time}）：{e}，触发容器检测")
        return True

    if last_dt.tzinfo is None:
        last_dt = last_dt.replace(tzinfo=timezone(timedelta(hours=8)))

    now = datetime.now(timezone(timedelta(hours=8)))
    try:
        elapsed_minutes = (now - last_dt).total_seconds() / 60
    except Exception:
        return True

    logger.info(f"[startup] 上次容器检测：{last_check_time}，" f"距现在 {elapsed_minutes:.1f} 分钟，周期 {interval_minutes} 分钟")
    return elapsed_minutes >= interval_minutes


# ============================================================
#  状态持久化
# ============================================================
def _load_state() -> None:
    global last_check_time
    if not STATE_FILE.exists():
        logger.info("[startup] 未发现容器检测状态文件，视作首次检测")
        return
    try:
        with STATE_FILE.open("r", encoding="utf-8") as f:
            data = json.load(f) or {}
        lt = data.get("last_check_time")
        if isinstance(lt, str) and lt:
            last_check_time = lt
        res = data.get("results")
        if isinstance(res, dict):
            check_results.clear()
            for k, v in res.items():
                if isinstance(v, dict):
                    check_results[k] = v
        logger.info(f"[startup] 已恢复容器检测状态（last_check={last_check_time}，" f"{len(check_results)} 条记录）")
    except Exception as e:
        logger.warning(f"[startup] 读取容器检测状态失败: {e}")


def _save_state() -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = STATE_FILE.with_suffix(".json.tmp")
        with tmp.open("w", encoding="utf-8") as f:
            json.dump(
                {"last_check_time": last_check_time, "results": check_results},
                f,
                ensure_ascii=False,
            )
        tmp.replace(STATE_FILE)
    except Exception:
        pass


# ============================================================
#  更新状态判定（分级）
# ============================================================
#  说明：
#    「本地镜像缺少 RepoDigest」不是一个笼统的「状态未知」，而是四类不同情形：
#      1. local_only       —— 本地构建 / docker load 导入，压根没有上游 provenance；
#                            与远端无可比对象，属于「不适用」，不是「未知」。
#      2. proxied          —— 经镜像站/代理拉取，RepoDigests 记录的是代理地址；
#                            代理通常原样透传上游 manifest，故 digest 仍可比。
#      3. tagged_upstream  —— V1.3.9：compose 拉取后 RepoDigest 丢失，但
#                            RepoTag 仍指向源仓库。有 provenance、无 RepoDigest，
#                            应走内容级比对，绝不能落入 local_only 死锁显示「本地镜像」。
#      4. content_mismatch —— 内容级比对（config digest）发现本地与远端确实不同。
#
#  状态取值：
#    latest          已是最新
#    update_available 有更新
#    local_only      本地构建/导入镜像，无上游可比对象（不参与自动更新）
#    no_upstream     远端无此标签（本地为唯一来源）
#    unknown_remote  远程不可达
#    unknown_local   本地镜像信息不可读
#    pinned          引用已固定 digest，无需更新

STATUS_LATEST = "latest"
STATUS_UPDATE_AVAILABLE = "update_available"
STATUS_LOCAL_ONLY = "local_only"
STATUS_NO_UPSTREAM = "no_upstream"
STATUS_UNKNOWN_REMOTE = "unknown_remote"
STATUS_UNKNOWN_LOCAL = "unknown_local"


def is_upstream_image_by_content(
    local_info: Optional[Dict[str, Any]],
    remote_config_digest: Optional[str],
) -> bool:
    """判断「无可用 RepoDigest 的镜像」是否其实来自上游。

    背景（V1.3.8 修复）：旧版在代理拉取后删除代理前缀 tag，连带清空
    RepoDigests，使正常拉取的镜像被误判为 local_built。对于这类存量镜像，
    若本地 image config digest 与远程 manifest 的 config.digest 一致，即可
    证明内容来自上游 —— 不应再当作本地构建镜像而停止更新。

    仅当双方摘要都非空且完全相等时返回 True；其余情况一律 False（保守，
    保持本地构建保护）。
    """
    if not local_info or not remote_config_digest:
        return False
    local_id = local_info.get("image_id")
    if not local_id:
        return False
    return str(local_id).strip().lower() == str(remote_config_digest).strip().lower()


def _decide_update_state(
    local_info: Optional[Dict[str, Any]],
    local_digest: Optional[str],
    remote_digest: Optional[str],
    remote_config_digest: Optional[str],
    remote_error: Optional[str],
) -> Dict[str, Any]:
    """根据本地/远程信息判定更新状态。

    参数：
      local_info           本地镜像信息（docker_service.get_local_image_info）
      local_digest         本地可用于比对的 repo digest（可能为 None）
      remote_digest        远程 manifest digest（可能为 None）
      remote_config_digest 远程平台 config digest（可能为 None）
      remote_error         远程失败原因：not_found / auth / unreachable / None

    返回 {"status", "update_available", "note", "method"}：
      - status           状态取值（见上方常量）
      - update_available 是否可更新
      - note             面向用户的说明（可为 None）
      - method           判定依据（repo_digest / config_digest / tagged_repo / none）
    """
    # ---- 本地镜像不可读 ----
    if local_info is None:
        return {
            "status": STATUS_UNKNOWN_LOCAL,
            "update_available": False,
            "note": "本地镜像信息不可读，无法判定",
            "method": "none",
        }

    origin = local_info.get("origin") or "local_built"

    # ---- 本地构建 / 导入镜像：没有上游 provenance ----
    #  内容兜底：旧版删除代理前缀 tag 时会清空 RepoDigests，使正常拉取的
    #  镜像被误判为 local_built。若 image config digest 与上游一致，证明
    #  内容来自上游，按「已是最新」处理，不再落入本地镜像死锁。
    if origin == "local_built":
        if is_upstream_image_by_content(local_info, remote_config_digest):
            return {
                "status": STATUS_LATEST,
                "update_available": False,
                "note": "RepoDigest 已丢失，但镜像内容与上游一致（按内容复核）",
                "method": "config_digest",
            }
        return {
            "status": STATUS_LOCAL_ONLY,
            "update_available": False,
            "note": "本地构建/导入镜像，无上游 digest 可比对（不参与自动更新）",
            "method": "none",
        }

    # ---- 远程不可达：与「远端无此标签」严格区分 ----
    if remote_error in ("unreachable", "auth"):
        return {
            "status": STATUS_UNKNOWN_REMOTE,
            "update_available": False,
            "note": "无法获取远程 digest（网络或 registry 不可达）",
            "method": "none",
        }

    # ---- 远端无此标签：本地是唯一来源 ----
    if remote_error == "not_found":
        return {
            "status": STATUS_NO_UPSTREAM,
            "update_available": False,
            "note": "远端仓库无此标签，本地为唯一来源",
            "method": "none",
        }

    # ---- 已有可比 digest：先按 repo digest 比对 ----
    if local_digest and remote_digest:
        if local_digest == remote_digest:
            return {
                "status": STATUS_LATEST,
                "update_available": False,
                "note": None,
                "method": "repo_digest",
            }
        # digest 不同：可能是 manifest 重建（如加 attestation）导致 list digest 变化，
        # 而平台镜像内容未变 —— 用 config digest 复核，避免误报「有更新」。
        if remote_config_digest and local_info.get("image_id"):
            if local_info["image_id"] == remote_config_digest:
                return {
                    "status": STATUS_LATEST,
                    "update_available": False,
                    "note": "上游 manifest 摘要已变，但本地镜像内容一致",
                    "method": "config_digest",
                }
            return {
                "status": STATUS_UPDATE_AVAILABLE,
                "update_available": True,
                "note": None,
                "method": "config_digest",
            }
        # 无法做内容级复核：digest 不同即视为有更新（保守策略）
        return {
            "status": STATUS_UPDATE_AVAILABLE,
            "update_available": True,
            "note": None,
            "method": "repo_digest",
        }

    # ---- 本地 digest 缺失但远端可达：走内容级比对 ----
    if remote_config_digest and local_info.get("image_id"):
        if local_info["image_id"] == remote_config_digest:
            return {
                "status": STATUS_LATEST,
                "update_available": False,
                "note": "本地无 RepoDigest，但镜像内容与上游一致",
                "method": "config_digest",
            }
        return {
            "status": STATUS_UPDATE_AVAILABLE,
            "update_available": True,
            "note": None,
            "method": "config_digest",
        }

    # ---- V1.3.9：有源仓库 RepoTag 证明来自上游，仅 RepoDigest 丢失 ----
    #  compose 拉取后镜像被重新打 tag，RepoDigest 丢失、origin=tagged_upstream。
    #  远端可达但内容摘要也取不到时，绝不能退回「本地镜像」或「错误」——
    #  它明确有上游 provenance。保守判为「有更新」并提示重新拉取，
    #  让用户可以恢复正常检测链路。
    if origin == "tagged_upstream" and remote_digest:
        return {
            "status": STATUS_UPDATE_AVAILABLE,
            "update_available": True,
            "note": "镜像来自上游（RepoTag 可证），但缺少可比对 digest，建议重新拉取以恢复版本检测",
            "method": "tagged_repo",
        }

    # ---- 远端可达但拿不到任何可比摘要 ----
    return {
        "status": STATUS_UNKNOWN_REMOTE,
        "update_available": False,
        "note": "无法获取远程 digest（网络或 registry 不可达）",
        "method": "none",
    }


# ============================================================
#  辅助
# ============================================================
def _short_digest(d: Optional[str]) -> str:
    if not d:
        return "-"
    return d[7:19] if d.startswith("sha256:") else d[:12]


def _target_reference(current_image: str, entry: Dict[str, Any]) -> str:
    entry = entry or {}
    strategy = (entry.get("strategy") or "track").lower()
    registry, repo, current_tag = parse_image_reference(current_image)

    if registry in ("registry-1.docker.io", "docker.io", "index.docker.io"):
        short = repo[len("library/") :] if repo.startswith("library/") else repo
        base = short
    else:
        base = f"{registry}/{repo}"

    if strategy == "pin":
        tag = (entry.get("target_tag") or "").strip()
        return f"{base}:{tag}" if tag else f"{base}:{current_tag}"
    if strategy == "latest":
        return f"{base}:latest"
    return f"{base}:{current_tag}"


# ============================================================
#  取消控制
# ============================================================
def request_cancel(container_name: str) -> bool:
    if container_name not in running_updates:
        return False
    cancel_requested[container_name] = True
    logger.info("[%s] 收到取消请求（当前阶段：%s）", container_name, running_updates.get(container_name))
    return True


def _is_cancelled(container_name: str) -> bool:
    return bool(cancel_requested.get(container_name))


# ============================================================
#  单容器检测
# ============================================================
async def check_one(
    container: Dict[str, Any],
    cfg,
    slot: Optional[int] = None,
    manual: bool = False,
) -> Dict[str, Any]:
    name = container["name"]
    prefix = "[手动]" if manual else (f"[C{slot}]" if slot else "")
    task_key = f"upd_check_one:{name}"

    current_image = container.get("image") or ""
    entry = (cfg.updater.containers or {}).get(name) or {}
    strategy = (entry.get("strategy") or "track").lower()
    target_ref = _target_reference(current_image, entry)

    result: Dict[str, Any] = {
        "name": name,
        "id": container["id"],
        "short_id": container["short_id"],
        "current_image": current_image,
        "target_image": target_ref,
        "strategy": strategy,
        "target_tag": entry.get("target_tag") or "",
        "status": container["status"],
        "running": container["running"],
        "local_digest": None,
        "remote_digest": None,
        "source": None,
        "update_available": False,
        "note": None,
        "error": None,
        "check_state": None,
        "check_method": None,
        "origin": None,
        "origin_note": None,
        "slot": slot,
    }

    if container.get("is_self"):
        result["note"] = "自身容器，跳过检查"
        logger.info("%s[%s] 自身容器，跳过检查", prefix, name)
        return result

    if manual:
        progress.start(task_key, f"检测 {name}", total=100, message="查询本地镜像…")

    try:
        loop = asyncio.get_running_loop()

        raw_mirrors, use_direct, reason = _resolve_check_source(target_ref)
        mirrors_for_check = _expand_mirrors_for_check(raw_mirrors)

        if manual:
            progress.update(task_key, done=30, message="查询本地 / 远程 digest…")

        # 本地镜像信息与远程 digest 相互独立，并行查询（耗时取二者较大值）
        local_task = loop.run_in_executor(None, docker_service.get_local_image_info, target_ref)
        remote_task = loop.run_in_executor(
            None,
            lambda: get_remote_digests_multi_detailed(
                target_ref,
                mirrors_for_check,
                (cfg.updater.registry_username or "").strip() or None,
                (cfg.updater.registry_password or "").strip() or None,
                use_direct,
            ),
        )
        local_info, (remote_digest, source, remote_error) = await asyncio.gather(local_task, remote_task)

        local_digest = (local_info or {}).get("digest")
        result["local_digest"] = local_digest
        result["remote_digest"] = remote_digest
        result["source"] = source
        result["origin"] = (local_info or {}).get("origin")
        result["origin_note"] = (local_info or {}).get("origin_note")

        if manual:
            progress.update(task_key, done=80, message="比较 digest…")

        # 本地镜像不存在 → 目标镜像需拉取
        if local_info is None:
            exists = await loop.run_in_executor(None, docker_service.image_exists, target_ref)
            if not exists:
                result["update_available"] = True
                result["check_state"] = STATUS_UPDATE_AVAILABLE
                result["check_method"] = "none"
                result["note"] = "本地不存在目标镜像，可拉取"
            else:
                # 目标 tag 存在但取不到 attrs（极少见的 daemon 异常）
                result["check_state"] = STATUS_UNKNOWN_LOCAL
                result["check_method"] = "none"
                result["note"] = "本地镜像信息不可读，无法判定"
        else:
            # 需要内容级比对时再取远程 manifest 的 config digest（懒加载）
            # 触发条件：
            #   a) 本地没有可比 digest          → 只能靠内容比对
            #   b) 远程 digest 缺失              → 补齐远程摘要
            #   c) 两者都有但不相等              → 需复核，排除「上游仅重建 manifest」
            #      （加 attestation / 重签导致 list digest 变化，而平台镜像内容未变）
            # a) 同时覆盖 local_built：旧版清空 RepoDigest 后的存量镜像需靠
            # 内容比对证实来自上游（is_upstream_image_by_content），避免死锁。
            remote_config_digest = None
            need_content_check = (
                local_digest is None
                or remote_digest is None
                or local_digest != remote_digest
            )
            if need_content_check and remote_error != "unreachable" and remote_error != "auth":
                if manual:
                    progress.update(task_key, done=88, message="查询远程 manifest 内容摘要…")
                os_type = (local_info.get("os") or "").strip() or None
                arch = (local_info.get("architecture") or "").strip() or None
                variant = (local_info.get("variant") or "").strip() or None
                # resolve_config=True：仅多架构 list 需要再取一次子 manifest，
                # 单架构 manifest 的 config digest 就在同一个响应里。
                manifest_info, _msource = await loop.run_in_executor(
                    None,
                    lambda: get_remote_manifest_infos_multi(
                        target_ref,
                        mirrors_for_check,
                        (cfg.updater.registry_username or "").strip() or None,
                        (cfg.updater.registry_password or "").strip() or None,
                        use_direct,
                        os_type,
                        arch,
                        variant,
                        True,
                        source,  # 复用 HEAD 阶段已命中的镜像源，避免重复遍历失败源
                    ),
                )
                if manifest_info:
                    remote_config_digest = manifest_info.get("config_digest")
                    # 远程 manifest 的 digest 比 HEAD 更权威，补齐缺失值
                    if not remote_digest and manifest_info.get("digest"):
                        remote_digest = manifest_info["digest"]
                        result["remote_digest"] = remote_digest
                        source = source or _msource
                        result["source"] = source

            decision = _decide_update_state(
                local_info,
                local_digest,
                remote_digest,
                remote_config_digest,
                remote_error,
            )
            result["check_state"] = decision["status"]
            result["check_method"] = decision["method"]
            result["update_available"] = decision["update_available"]
            if decision["note"]:
                result["note"] = decision["note"]

            # 远端完全不可达 → 保留原有错误语义
            if decision["status"] == STATUS_UNKNOWN_REMOTE:
                result["error"] = "无法获取远程 digest（网络或 registry 不可达）"
                result["note"] = None

        if result.get("error"):
            logger.warning("%s[%s] 检查失败：%s", prefix, name, result["error"])
        elif result.get("update_available"):
            logger.info(
                "%s[%s] 发现新版本 %s -> %s (%s) [%s]",
                prefix,
                name,
                _short_digest(local_digest),
                _short_digest(remote_digest),
                source or "direct",
                reason,
            )
        elif result.get("note"):
            logger.info("%s[%s] %s", prefix, name, result["note"])
        else:
            logger.info("%s[%s] 已是最新 (%s)", prefix, name, _short_digest(remote_digest))
    except Exception as e:
        logger.exception("%s[%s] 检查异常", prefix, name)
        result["error"] = str(e)
    finally:
        if manual:
            if result.get("error"):
                progress.finish(task_key, "检测失败")
            elif result.get("update_available"):
                progress.finish(task_key, "发现新版本")
            elif result.get("note"):
                progress.finish(task_key, result["note"])
            else:
                progress.finish(task_key, "已是最新")

    return result


# ============================================================
#  全容器检测
# ============================================================
async def run_check_all() -> List[Dict[str, Any]]:
    global last_check_time, check_in_progress

    async with state_lock:
        check_in_progress = True
        try:
            if config.updater.wait_for_proxy_ready:
                if not _has_available_proxy():
                    wait_total = max(1, int(config.updater.proxy_ready_timeout_minutes or 15))
                    logger.info("[容器检测] 镜像加速尚未就绪，最多等待 %d 分钟…", wait_total)
                    progress.start("updater_wait", "等待镜像加速", total=wait_total * 60, message="等待节点检测完成…")
                    deadline = time.time() + wait_total * 60
                    ok = False
                    start_ts = time.time()
                    while time.time() < deadline:
                        if _has_available_proxy():
                            ok = True
                            break
                        elapsed = int(time.time() - start_ts)
                        progress.update("updater_wait", done=min(elapsed, wait_total * 60), message=f"已等待 {elapsed}s / {wait_total * 60}s")
                        await asyncio.sleep(5)

                    if ok:
                        elapsed = int(time.time() - start_ts)
                        logger.info("[容器检测] 镜像加速已就绪（等待 %ds），开始容器检测", elapsed)
                        progress.finish("updater_wait", f"就绪（等待 {elapsed}s）")
                    else:
                        logger.warning("[容器检测] 等待镜像加速超时（%d 分钟），仍继续执行容器检测", wait_total)
                        progress.finish("updater_wait", "超时，继续执行")
                else:
                    logger.info("[容器检测] 镜像加速已就绪，开始容器检测")

            cfg = config
            concurrency = max(1, min(int(cfg.updater.check_concurrency or 2), 20))
            loop = asyncio.get_running_loop()
            containers = await loop.run_in_executor(None, docker_service.list_containers)
            logger.info("开始检查容器，共 %d 个（并发 %d）", len(containers), concurrency)

            progress.start("updater_check", "容器检测", total=len(containers), message=f"共 {len(containers)} 个容器")

            slots: "asyncio.Queue[int]" = asyncio.Queue()
            for i in range(1, concurrency + 1):
                slots.put_nowait(i)

            done_count = 0
            progress_lock = asyncio.Lock()

            async def _do(c: Dict[str, Any]) -> Dict[str, Any]:
                nonlocal done_count
                slot = await slots.get()
                try:
                    r = await check_one(c, cfg, slot=slot)
                finally:
                    slots.put_nowait(slot)
                    async with progress_lock:
                        done_count += 1
                        progress.update("updater_check", done=done_count)
                return r

            results = list(await asyncio.gather(*[_do(c) for c in containers]))

            check_results.clear()
            for r in results:
                check_results[r["name"]] = r
            last_check_time = datetime.now().isoformat(timespec="seconds")
            _save_state()

            updatable = sum(1 for r in results if r.get("update_available") and not r.get("error"))
            err_count = sum(1 for r in results if r.get("error"))
            logger.info("检查完成：%d 个容器，%d 个可更新，%d 个出错", len(results), updatable, err_count)
            progress.finish("updater_check", f"完成，{updatable} 个可更新")

            if cfg.updater.auto_update:
                for r in results:
                    if r.get("update_available") and not r.get("error") and r["name"] not in running_updates:
                        logger.info("[%s] 触发自动更新", r["name"])
                        try:
                            await perform_update(r["name"], cfg)
                        except Exception:
                            logger.exception("自动更新 %s 失败", r["name"])

            return results
        finally:
            check_in_progress = False


# ============================================================
#  容器更新
# ============================================================
async def perform_update(container_name: str, cfg=None, allow_local_override: bool = False) -> Dict[str, Any]:
    if container_name in running_updates:
        raise HTTPException(status_code=409, detail=f"{container_name} 正在更新中")

    cfg = cfg or config
    entry = (cfg.updater.containers or {}).get(container_name) or {}

    task_key = f"upd_pull:{container_name}"
    cancel_requested.pop(container_name, None)
    running_updates[container_name] = "pulling"
    progress.start(task_key, f"更新 {container_name}", total=100, message="读取容器信息…")
    logger.info("[%s] 开始更新流程", container_name)
    try:
        loop = asyncio.get_running_loop()

        def _prepare():
            container = docker_service.client.containers.get(container_name)
            current_image = container.attrs["Config"]["Image"]
            target = _target_reference(current_image, entry)

            raw_mirrors, _use_direct, reason = _resolve_check_source(target)
            pull_use_mirror = bool(cfg.updater.pull_use_mirror)

            if pull_use_mirror:
                mirrors = _expand_mirrors_for_pull(raw_mirrors)
            else:
                mirrors = []

            return container, target, mirrors, reason, pull_use_mirror

        container, target, mirrors, reason, pull_use_mirror = await loop.run_in_executor(None, _prepare)

        # ============================================================
        #  本地构建镜像保护
        #    本地构建 / docker load 导入的镜像没有上游 provenance，
        #    拉取同名镜像会用上游内容覆盖用户自己的构建产物。
        #    默认拒绝更新，除非调用方显式 allow_local_override。
        # ============================================================
        if not allow_local_override:
            local_info = await loop.run_in_executor(
                None, docker_service.get_local_image_info, target
            )
            if local_info and local_info.get("origin") == "local_built":
                # 远端确实有同名标签 → 拉取会覆盖本地构建；远端没有 → 拉取必然失败
                remote_info, _rs = await loop.run_in_executor(
                    None,
                    lambda: get_remote_manifest_infos_multi(
                        target,
                        mirrors,
                        (cfg.updater.registry_username or "").strip() or None,
                        (cfg.updater.registry_password or "").strip() or None,
                        bool(cfg.updater.use_direct),
                    ),
                )
                if remote_info:
                    raise HTTPException(
                        status_code=409,
                        detail=(
                            f"{container_name} 使用的是本地构建镜像（{target}），"
                            "更新会用上游镜像覆盖本地构建产物，已阻止。"
                            "如需确认覆盖，请在镜像管理页手动拉取后重建容器。"
                        ),
                    )
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"{container_name} 使用的是本地构建镜像（{target}），"
                        f"远端仓库无此标签，无法更新。"
                    ),
                )

        if _is_cancelled(container_name):
            raise PullCancelled()

        progress.update(task_key, done=15, message="连接镜像源，准备拉取…")
        logger.info(
            "[%s] 拉取镜像 %s（策略：%s；加速源：%s）",
            container_name,
            target,
            reason,
            ", ".join(mirrors) if (pull_use_mirror and mirrors) else "未使用（仅 direct）",
        )

        running_updates[container_name] = "pulling"

        # ============================================================
        #  拉取阶段进度区间（百分比）
        #    15 → 25：速度预热 / 连接
        #    25 → 60：下载（按字节比例）
        #    60 → 78：解压（按层比例）
        #    78 → 80：拉取完成
        # ============================================================
        _PREP_DONE_MIN = 15
        _PREP_DONE_MAX = 25
        _DOWNLOAD_DONE_MIN = 25
        _DOWNLOAD_DONE_MAX = 60
        _EXTRACT_DONE_MIN = 60
        _EXTRACT_DONE_MAX = 78
        _PULL_DONE_MAX = 80

        _EMIT_INTERVAL = 0.4
        _PREP_PSEUDO_DURATION = 8.0  # 预热阶段按 8 秒走满 15 → 25

        _pull_state: Dict[str, float] = {
            "max_current": 0,
            "max_total": 0,
            "max_layers_total": 0,
            "max_layers_downloaded": 0,
            "max_layers_extracted": 0,
            "last_done": _PREP_DONE_MIN,
            "last_emit": 0.0,
            "started_at": time.time(),
        }

        def _fmt_bytes(n: int) -> str:
            if not n or n <= 0:
                return "0 B"
            units = ("B", "KB", "MB", "GB", "TB")
            v = float(n)
            i = 0
            while v >= 1024 and i < len(units) - 1:
                v /= 1024.0
                i += 1
            if i == 0:
                return f"{int(v)} {units[i]}"
            return f"{v:.1f} {units[i]}"

        def _on_pull_progress(ev: Dict[str, Any]) -> None:
            """拉取进度回调（分阶段）。

            事件来自 docker_service.pull_image，包含：
              - phase: preparing / downloading / extracting / ready
              - status: 原始 Docker 状态字符串
              - current / total: 已下载 / 总下载字节（仅 downloading 阶段有意义）
              - layers_total / layers_downloaded / layers_extracted: 层计数

            进度值 done 按四阶段分段计算：
              ① 准备（预热）：15 → 25
              ② 下载：       25 → 60
              ③ 解压：       60 → 78
              ④ 完成：       78 → 80（由外部显式设置）
            """
            if not isinstance(ev, dict):
                return

            phase = (ev.get("phase") or "").strip()
            status = (ev.get("status") or "").strip()
            cur = int(ev.get("current") or 0)
            tot = int(ev.get("total") or 0)
            layers_total = int(ev.get("layers_total") or 0)
            layers_downloaded = int(ev.get("layers_downloaded") or 0)
            layers_extracted = int(ev.get("layers_extracted") or 0)

            # 累积最大值，防止事件乱序导致进度回退
            if tot > _pull_state["max_total"]:
                _pull_state["max_total"] = tot
            if cur > _pull_state["max_current"]:
                _pull_state["max_current"] = cur
            if layers_total > _pull_state["max_layers_total"]:
                _pull_state["max_layers_total"] = layers_total
            if layers_downloaded > _pull_state["max_layers_downloaded"]:
                _pull_state["max_layers_downloaded"] = layers_downloaded
            if layers_extracted > _pull_state["max_layers_extracted"]:
                _pull_state["max_layers_extracted"] = layers_extracted

            now = time.time()
            if now - _pull_state["last_emit"] < _EMIT_INTERVAL:
                return
            _pull_state["last_emit"] = now

            total_b = int(_pull_state["max_total"])
            cur_b = int(_pull_state["max_current"])
            lt = int(_pull_state["max_layers_total"])
            ld = int(_pull_state["max_layers_downloaded"])
            le = int(_pull_state["max_layers_extracted"])

            done = int(_pull_state["last_done"])
            msg = "连接镜像源，准备拉取…"

            # ========================================================
            #  按阶段计算 done / message
            # ========================================================
            if phase == "ready":
                done = _PULL_DONE_MAX
                msg = "拉取完成，准备重建…"

            elif phase == "extracting":
                # ③ 解压阶段：60 → 78
                if lt > 0:
                    ratio = min(1.0, le / lt)
                    done = _EXTRACT_DONE_MIN + int(ratio * (_EXTRACT_DONE_MAX - _EXTRACT_DONE_MIN))
                    msg = f"解压镜像 {le}/{lt} 层"
                else:
                    done = _EXTRACT_DONE_MIN
                    msg = f"解压镜像：{status or '进行中'}"

            elif phase == "downloading":
                # ② 下载阶段：25 → 60
                if total_b > 0:
                    ratio = min(1.0, cur_b / total_b)
                    done = _DOWNLOAD_DONE_MIN + int(ratio * (_DOWNLOAD_DONE_MAX - _DOWNLOAD_DONE_MIN))
                    msg = f"下载镜像 {_fmt_bytes(cur_b)} / {_fmt_bytes(total_b)}"
                    if lt > 0:
                        msg += f"（{ld}/{lt} 层）"
                elif lt > 0 and ld > 0:
                    ratio = min(1.0, ld / lt)
                    done = _DOWNLOAD_DONE_MIN + int(ratio * (_DOWNLOAD_DONE_MAX - _DOWNLOAD_DONE_MIN))
                    msg = f"下载镜像（{ld}/{lt} 层）"
                else:
                    done = _DOWNLOAD_DONE_MIN
                    msg = "下载镜像（准备中…）"

            else:
                # ① 准备 / 速度预热阶段：15 → 25
                elapsed = now - _pull_state["started_at"]
                prep_ratio = min(0.95, elapsed / _PREP_PSEUDO_DURATION)
                done = _PREP_DONE_MIN + int(prep_ratio * (_PREP_DONE_MAX - _PREP_DONE_MIN))
                if status:
                    msg = f"准备拉取：{status}"
                else:
                    msg = "连接镜像源，准备拉取…"

            # 单调递增
            if done < _pull_state["last_done"]:
                done = int(_pull_state["last_done"])
            else:
                _pull_state["last_done"] = done

            progress.update(task_key, done=int(done), message=msg)

        def _pull():
            return docker_service.pull_image(
                target,
                mirrors,
                bool(cfg.updater.use_direct),
                should_cancel=lambda: _is_cancelled(container_name),
                on_progress=_on_pull_progress,
            )

        # ============================================================
        #  拉取记录补记：更新拉取可能不经过本地代理（直连 / 外部镜像源 /
        #  非 Docker Hub 镜像），代理侧不会生成记录；此处按结果补记，
        #  与代理记录按「since 之后同 image+tag」去重，避免重复。
        # ============================================================
        pull_started_at = get_shanghai_time()
        record_image, record_tag = _pull_record_image_tag(target)
        source = None

        def _record_pull(status: str, error_message: str = None):
            try:
                traffic_logger.log_updater_pull(
                    image=record_image,
                    tag=record_tag,
                    status=status,
                    error_message=error_message,
                    source=source,
                    since=pull_started_at,
                )
            except Exception as e:
                logger.warning("[%s] 补记拉取历史失败: %s", container_name, e)

        try:
            image_ref, source = await loop.run_in_executor(None, _pull)
        except PullCancelled:
            _record_pull("cancelled")
            raise
        except Exception as e:
            _record_pull("failed", error_message=str(e))
            raise
        _record_pull("success")

        progress.update(task_key, done=_PULL_DONE_MAX, message="拉取完成，准备重建…")

        if _is_cancelled(container_name):
            logger.info("[%s] 拉取完成，但已在重建前收到取消请求", container_name)
            raise PullCancelled()

        # ============================================================
        #  ④ 重建容器阶段：80 → 95
        # ============================================================
        running_updates[container_name] = "recreating"
        progress.update(task_key, done=85, message="重建容器…")
        logger.info("[%s] 重建容器（镜像 %s，来源 %s）", container_name, image_ref, source)

        info = await loop.run_in_executor(
            None,
            lambda: docker_service.recreate_container(container, image_ref),
        )
        info["source"] = source
        info["target_image"] = target

        logger.info("[%s] 容器已重建", container_name)

        try:
            _maybe_clear_pin_policy(container_name, target)
        except Exception as e:
            logger.warning("[%s] 自动清理 pin 策略失败: %s", container_name, e)

        # ============================================================
        #  校验阶段：95 → 100
        # ============================================================
        progress.update(task_key, done=95, message="校验更新结果（查询远程 digest）…")
        logger.info("[%s] 开始更新后版本校验", container_name)

        verify_result: Optional[Dict[str, Any]] = None
        try:
            verify_result = await _refresh_one(container_name, task_key=task_key)
        except Exception as e:
            logger.warning("[%s] 更新后校验异常: %s", container_name, e)

        if verify_result is None:
            logger.warning("[%s] 更新后校验：容器列表中未找到该容器", container_name)
            info["verified"] = None
            progress.finish(task_key, "更新完成（校验跳过）")
        elif verify_result.get("error"):
            logger.warning("[%s] 更新后校验失败：%s", container_name, verify_result.get("error"))
            info["verified"] = False
            info["verify_error"] = verify_result.get("error")
            progress.finish(task_key, f"更新完成（校验失败：{verify_result.get('error')}）")
        elif verify_result.get("check_state") in (STATUS_LOCAL_ONLY, STATUS_UNKNOWN_LOCAL):
            # V1.3.8：更新后镜像若被判为本地镜像，说明 RepoDigest 可能
            # 在拉取/重建过程中丢失。此时绝不能报「校验通过」——旧版正是
            # 这样掩盖了 digest 丢失，用户误以为更新成功、实际已失去更新能力。
            note = (
                "更新后镜像缺少可比对 digest（可能被判为本地镜像），"
                "无法确认与上游一致；请检查镜像来源"
            )
            logger.warning("[%s] 更新后校验：%s", container_name, note)
            info["verified"] = False
            info["verify_note"] = note
            progress.finish(task_key, "更新完成（⚠️ 无法确认版本一致性）")
        elif verify_result.get("update_available"):
            logger.warning(
                "[%s] 更新后校验：仍检测到新版本（本地=%s 远程=%s，上游可能刚发布）",
                container_name,
                _short_digest(verify_result.get("local_digest")),
                _short_digest(verify_result.get("remote_digest")),
            )
            info["verified"] = False
            info["verify_note"] = "上游在更新期间发布了新版本"
            progress.finish(task_key, "更新完成（⚠️ 远程又有新版本）")
        else:
            logger.info(
                "[%s] 更新后校验通过：本地与远程 digest 一致（%s）",
                container_name,
                _short_digest(verify_result.get("remote_digest")),
            )
            info["verified"] = True
            progress.finish(task_key, "更新完成，已是最新")

        return info
    except PullCancelled:
        logger.info("[%s] 更新已取消", container_name)
        progress.finish(task_key, "已取消")
        return {
            "ok": True,
            "cancelled": True,
            "name": container_name,
            "target_image": entry.get("target_tag") or "",
        }
    except Exception:
        logger.exception("[%s] 更新失败", container_name)
        progress.finish(task_key, "更新失败")
        raise
    finally:
        running_updates.pop(container_name, None)
        cancel_requested.pop(container_name, None)


def _maybe_clear_pin_policy(container_name: str, new_image_ref: str) -> None:
    try:
        entry = (config.updater.containers or {}).get(container_name) or {}
        if (entry.get("strategy") or "track").lower() != "pin":
            return
        pin_tag = (entry.get("target_tag") or "").strip()
        if not pin_tag:
            return
        _, _, new_tag = parse_image_reference(new_image_ref or "")
        if pin_tag != new_tag:
            return

        containers = dict(config.updater.containers or {})
        containers.pop(container_name, None)
        config.updater.containers = containers
        save_config()
        logger.info(
            "[%s] pin 策略已自动清理（target_tag=%s 与更新后的实际 tag 一致），恢复为跟随当前 tag",
            container_name,
            pin_tag,
        )
    except Exception as e:
        logger.warning("[%s] 自动清理 pin 策略异常: %s", container_name, e)


async def _refresh_one(
    name: str,
    task_key: Optional[str] = None,
) -> Optional[Dict[str, Any]]:
    try:
        cfg = config
        loop = asyncio.get_running_loop()
        # 按名称直查容器，避免全量 list_containers 枚举
        container = await loop.run_in_executor(None, docker_service.get_container_info, name)
        if container is not None:
            if task_key:
                progress.update(
                    task_key,
                    done=96,
                    message="校验更新结果（比对本地 / 远程 digest）…",
                )
            r = await check_one(container, cfg)
            check_results[name] = r
            _save_state()
            return r
    except Exception:
        logger.exception("刷新 %s 状态失败", name)
    return None


async def run_log_cleanup() -> None:
    try:
        retention = int(config.updater.log_retention_days or 7)
        max_entries = int(config.updater.log_max_entries or 5000)
        stat = log_handler.cleanup_file(retention_days=retention, max_entries=max_entries)
        if stat.get("removed_expired") or stat.get("removed_overflow"):
            logger.info(
                "日志清理：读取 %d 条，保留 %d 条，按时间清理 %d 条，按上限清理 %d 条",
                stat["read"],
                stat["kept"],
                stat["removed_expired"],
                stat["removed_overflow"],
            )
    except Exception:
        logger.exception("日志清理失败")
