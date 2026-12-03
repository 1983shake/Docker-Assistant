"""Docker Registry v2 代理：流式转发 + 加速源选择 + 认证透传。"""

import asyncio
import base64
import hashlib
import logging
import re
import time
from typing import AsyncIterator, NamedTuple, Optional
from urllib.parse import quote, unquote

import httpx
from fastapi import APIRouter, Request, Response
from fastapi.responses import StreamingResponse

from app import proxy_manager
from app import traffic as traffic_logger
from app.config import config
from app.db import ProxyNode

router = APIRouter()
logger = logging.getLogger("dockerassistant.proxy")

DOCKER_AUTH_URL = "https://auth.docker.io/token"

RETRYABLE_STATUS_CODES = (403, 500, 502, 503, 504)
MANIFEST_RETRYABLE_STATUS_CODES = RETRYABLE_STATUS_CODES + (404,)
REDIRECT_STATUS_CODES = (301, 302, 303, 307, 308)

# blob 请求路径形如 "ns/name/blobs/sha256:<hex>"，其中的摘要即期望的内容摘要
_BLOB_DIGEST_RE = re.compile(r"/blobs/sha256:([0-9a-fA-F]{64})(?:$|[/?])")

_token_cache: dict[str, tuple[str, float]] = {}
_TOKEN_TTL = 240
_MAX_TOKEN_CACHE = 200


def _extract_blob_digest(path: str) -> Optional[str]:
    """从 blob 请求路径中提取期望的 sha256 摘要（小写十六进制，无前缀）。

    Docker daemon 拉 blob 时始终按 digest 请求，路径里的摘要就是该 blob
    内容的 sha256 —— 这是代理端唯一可靠的"内容是否完整"判据。
    """
    if not path:
        return None
    m = _BLOB_DIGEST_RE.search(path)
    return m.group(1).lower() if m else None


def _digest_matches(data: bytes, expect_hex: str) -> bool:
    """校验整块数据的 sha256 是否等于期望摘要。"""
    return hashlib.sha256(data).hexdigest() == expect_hex


def _parse_content_length(headers) -> Optional[int]:
    """读取上游声明的 Content-Length；缺失或非法返回 None。"""
    raw = _get_header_ci(headers, "content-length")
    if not raw:
        return None
    try:
        value = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _verify_blob_bytes(data: bytes, expect_hex: str, declared_len: Optional[int] = None) -> tuple[bool, str]:
    """校验 blob 内容完整性：先比长度（若上游声明），再比 sha256 摘要。

    返回 (是否通过, 失败原因)。
    """
    if declared_len is not None and len(data) != declared_len:
        return False, f"上游声明 {declared_len} 字节，实际收到 {len(data)} 字节"
    actual = hashlib.sha256(data).hexdigest()
    if actual != expect_hex:
        return False, f"sha256 不符（期望 {expect_hex[:12]}…，实际 {actual[:12]}…）"
    return True, ""


async def _drain_blob_stream(
    aiter: Optional["AsyncIterator[bytes]"],
    buf: bytes,
    cap: int,
) -> tuple[bytes, Optional[str]]:
    """把剩余响应流读完并拼到 buf 后面。

    仅用于"整体缓冲 + 摘要校验"模式：必须在把任何字节交给 daemon 之前
    确认内容完整，否则截断的 blob 会被 daemon 记为 short read 失败。
    返回 (数据, 错误信息)；错误信息非空表示读取过程异常中断。
    """
    if aiter is None:
        return buf, None
    try:
        async for chunk in aiter:
            buf += chunk
            if len(buf) > cap:
                # 超出预期体量，交给上层按长度不符判定失败
                return buf, None
    except asyncio.CancelledError:
        raise
    except Exception as e:
        return buf, f"{type(e).__name__}: {e}"
    return buf, None


def _get_timeout(path: str) -> httpx.Timeout:
    tbp = config.proxy.timeout_by_path

    if not path:
        return httpx.Timeout(tbp.probe)

    if "/manifests/" in path:
        return httpx.Timeout(tbp.manifests)

    if "/blobs/" in path:
        blob_read = config.proxy.blob_read_timeout
        read_timeout: Optional[float] = None
        if blob_read is not None and blob_read > 0:
            read_timeout = float(blob_read)
        return httpx.Timeout(
            connect=tbp.blobs,
            read=read_timeout,
            write=tbp.blobs,
            pool=tbp.blobs,
        )

    return httpx.Timeout(config.proxy.timeout)


def _get_header_ci(headers: dict, name: str) -> Optional[str]:
    name_lower = name.lower()
    for k, v in headers.items():
        if k.lower() == name_lower:
            return v
    return None


def _set_header_ci(headers: dict, name: str, value: str) -> None:
    name_lower = name.lower()
    for k in list(headers.keys()):
        if k.lower() == name_lower:
            headers[k] = value
            return
    headers[name] = value


def _pop_header_ci(headers: dict, name: str) -> None:
    name_lower = name.lower()
    for k in list(headers.keys()):
        if k.lower() == name_lower:
            headers.pop(k, None)


async def parse_www_authenticate(header: str) -> dict:
    info = {}
    for key in ("realm", "service", "scope"):
        match = re.search(f'{key}="([^"]+)"', header)
        if match:
            info[key] = match.group(1)
    return info


async def get_upstream_token(
    realm: str,
    service: str = None,
    scope: str = None,
    username: str = None,
    password: str = None,
) -> str | None:
    cache_key = f"{realm}|{service}|{scope}|{username or ''}"
    if cache_key in _token_cache:
        token, expire = _token_cache[cache_key]
        if time.time() < expire:
            return token
        _token_cache.pop(cache_key, None)

    params = {}
    if service:
        params["service"] = service
    if scope:
        params["scope"] = scope

    try:
        auth_kwargs = {}
        if username and password:
            auth_kwargs["auth"] = (username, password)

        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.get(realm, params=params, **auth_kwargs)
            if resp.status_code == 200:
                data = resp.json()
                token = data.get("token") or data.get("access_token")
                if token:
                    _token_cache[cache_key] = (token, time.time() + _TOKEN_TTL)
                    if len(_token_cache) > _MAX_TOKEN_CACHE:
                        now = time.time()
                        for k, (_, e) in list(_token_cache.items()):
                            if e < now:
                                _token_cache.pop(k, None)
                    return token
            logger.error(f"获取 token 失败: {resp.status_code}")
            return None
    except Exception as e:
        logger.error(f"获取 token 异常: {e}")
        return None


def _strip_authorization(headers) -> list:
    return [(k, v) for k, v in headers if (k or "").lower() != "authorization"]


async def _send_with_auth(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    headers_list: list,
    content: bytes,
    node: ProxyNode,
) -> httpx.Response:
    req = client.build_request(method, url, headers=headers_list, content=content)
    r = await client.send(req, stream=True)

    if r.status_code != 401:
        return r

    auth_header_val = r.headers.get("www-authenticate")
    if not auth_header_val:
        return r

    if "Bearer" in auth_header_val:
        await r.aclose()
        auth_info = await parse_www_authenticate(auth_header_val)
        if auth_info.get("realm"):
            token = await get_upstream_token(
                auth_info["realm"],
                auth_info.get("service"),
                auth_info.get("scope"),
                node.username,
                node.password,
            )
            if token:
                retry_headers = _strip_authorization(headers_list)
                retry_headers.append(("Authorization", f"Bearer {token}"))
                req = client.build_request(method, url, headers=retry_headers, content=content)
                return await client.send(req, stream=True)
        req = client.build_request(method, url, headers=headers_list, content=content)
        return await client.send(req, stream=True)

    elif "Basic" in auth_header_val and node.username and node.password:
        await r.aclose()
        b64_auth = base64.b64encode(f"{node.username}:{node.password}".encode()).decode()
        retry_headers = _strip_authorization(headers_list)
        retry_headers.append(("Authorization", f"Basic {b64_auth}"))
        req = client.build_request(method, url, headers=retry_headers, content=content)
        return await client.send(req, stream=True)

    return r


async def _try_follow_redirects(
    client: httpx.AsyncClient,
    r: httpx.Response,
    request: Request,
    content: bytes,
    headers_list: list,
    proxy_node: ProxyNode,
) -> httpx.Response | None:
    max_redirects = config.proxy.follow_redirects_max
    redirect_count = 0

    while r.status_code in REDIRECT_STATUS_CODES and r.headers.get("location") and redirect_count < max_redirects:
        redirect_count += 1
        location = r.headers["location"]
        logger.info(f"[follow-redirect {redirect_count}/{max_redirects}] {r.status_code} -> {location[:160]}")

        current_status = r.status_code
        try:
            await r.aclose()
        except Exception:
            pass

        if current_status in (301, 302, 303):
            new_method = "GET"
            new_content = None
        else:
            new_method = request.method
            new_content = content

        redirect_headers = [(k, v) for k, v in headers_list if k.lower() not in ("host", "authorization", "content-length")]

        try:
            r = await _send_with_auth(client, new_method, location, redirect_headers, new_content, proxy_node)

            if new_content:
                traffic_logger.log_traffic(
                    bytes_uploaded=len(new_content),
                    node_id=proxy_node.id if proxy_node else None,
                )
        except Exception as e:
            logger.error(f"跟随重定向失败 ({location[:80]}): {type(e).__name__}: {e}")
            return None

    return r


def _extract_image_tag(path: str) -> tuple[str | None, str | None]:
    if not path or "/manifests/" not in path:
        return None, None
    parts = path.split("/manifests/")
    if len(parts) != 2:
        return None, None
    return parts[0], parts[1]


def _extract_image_name(path: str) -> str | None:
    if not path:
        return None
    if "/manifests/" in path:
        return path.split("/manifests/")[0]
    if "/blobs/" in path:
        return path.split("/blobs/")[0]
    return None


class _WarmupResult(NamedTuple):
    """blob 预热探测结果。"""

    ok: bool  # 是否通过预热（速率达标且读取过程无异常）
    buffer: bytes  # 预热期间已读到的数据
    speed: float  # 预热阶段平均速度（字节/秒）
    aiter: Optional["AsyncIterator[bytes]"]  # 剩余流迭代器（可能已耗尽）
    completed: bool  # 上游在窗口内正常读完整个响应体
    error: Optional[str]  # 读取过程中的异常信息


async def _warmup_check_blob(
    response: httpx.Response,
    warmup_seconds: float,
    threshold_bps: int,
) -> _WarmupResult:
    """blob 预热测速。

    与旧实现的关键差异：**不再因为"窗口内提前结束"就无条件放行**。
    旧逻辑 `if elapsed < warmup_seconds: return True` 会把"上游提前 EOF /
    响应体被截断"误判成"预热通过"，于是只有 4498 字节的截断响应被当作完整
    blob 转发给 Docker daemon，daemon 最终报
    `short read: expected 15211 bytes but got 4498: unexpected EOF`。

    现在区分三种终态：
      - error     ：读取异常中断（上游断开/超时）→ 失败，换下一个节点
      - completed ：上游正常读完整个响应体 → 速率不再作判定，
                    完整性交由上层用长度 + sha256 摘要校验
      - 窗口到期   ：数据仍在传输 → 按速率阈值判定
    """
    chunks: list[bytes] = []
    total = 0
    start = time.time()
    aiter = response.aiter_bytes(chunk_size=config.proxy.stream_chunk_size)

    completed = False
    error: Optional[str] = None

    try:
        while True:
            elapsed = time.time() - start
            remaining = warmup_seconds - elapsed
            if remaining <= 0:
                # 预热窗口到期，数据仍在传输中
                break
            try:
                chunk = await asyncio.wait_for(
                    aiter.__anext__(),
                    timeout=max(remaining + 2.0, 10.0),
                )
            except StopAsyncIteration:
                # 上游正常结束：整个响应体已读完（可能是被截断的短响应）
                completed = True
                break
            except asyncio.TimeoutError:
                # 读取停滞。注意：wait_for 超时会取消本次 __anext__，
                # 异步生成器随之终止、剩余流已丢失，因此不能放行该节点。
                error = f"预热停滞（窗口 {_warmup_seconds:.1f}s 内无新数据）"
                break
            chunks.append(chunk)
            total += len(chunk)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        error = f"{type(e).__name__}: {e}"

    elapsed = time.time() - start
    speed = total / elapsed if elapsed > 0 else 0.0
    buffer = b"".join(chunks)

    if error:
        logger.warning(f"预热探测异常: {error}")
        return _WarmupResult(False, buffer, speed, aiter, False, error)

    if completed:
        return _WarmupResult(True, buffer, speed, aiter, True, None)

    ok = speed >= threshold_bps
    return _WarmupResult(ok, buffer, speed, aiter, False, None)


async def proxy_v2(path: str, request: Request) -> Response:
    """核心代理逻辑：按速度排序依次尝试所有节点，全失败则停止。"""
    client_ip = request.client.host if request.client else "unknown"

    logger.info(f"[request] {request.method} /v2/{path} from {client_ip}")

    # ===== 访问控制 =====
    whitelist = config.access.ip_whitelist
    if whitelist and client_ip not in whitelist:
        logger.warning(f"IP {client_ip} 被白名单拒绝")
        return Response(
            content='{"errors":[{"code":"UNAUTHORIZED","message":"IP not in whitelist"}]}',
            status_code=403,
            media_type="application/json",
        )

    if path and ("/manifests/" in path or "/blobs/" in path):
        image_name_check = path.split("/manifests/")[0] if "/manifests/" in path else path.split("/blobs/")[0]

        if config.access.image_blacklist_regex and re.search(config.access.image_blacklist_regex, image_name_check):
            logger.warning(f"镜像 {image_name_check} 被黑名单拒绝")
            return Response(
                content='{"errors":[{"code":"UNAUTHORIZED","message":"Image blacklisted"}]}',
                status_code=403,
                media_type="application/json",
            )

        if config.access.image_whitelist_regex and not re.search(config.access.image_whitelist_regex, image_name_check):
            logger.warning(f"镜像 {image_name_check} 被白名单拒绝")
            return Response(
                content='{"errors":[{"code":"UNAUTHORIZED","message":"Image not in whitelist"}]}',
                status_code=403,
                media_type="application/json",
            )

    # ===== 路径分类 =====
    image_name, image_tag = _extract_image_tag(path)
    track_image = _extract_image_name(path)

    _is_manifest_request = bool(path and "/manifests/" in path)
    _is_blob_request = bool(path and "/blobs/" in path)
    _is_referrers_request = bool(path and "/referrers/" in path)
    _is_tag_manifest = bool(_is_manifest_request and image_name and image_tag and not image_tag.startswith("sha256:"))

    # 【新增】只有 GET 才算"拉取"，HEAD 只是探测
    _is_real_pull = _is_tag_manifest and request.method.upper() == "GET"

    # 404 语义按路径类型细分（旧实现对 blob 也按"成功"处理，会把 404 透传给 daemon）：
    #   - manifest：镜像/标签不存在 → 换节点继续找
    #   - blob     ：该节点没有这个 blob → 换下一个候选节点（而不是直接透传 404）
    #   - referrers：镜像无 referrers 属正常语义 → 保留采用并透传给 daemon
    _retryable_codes = RETRYABLE_STATUS_CODES
    if _is_manifest_request or _is_blob_request:
        _retryable_codes = MANIFEST_RETRYABLE_STATUS_CODES

    # blob 请求路径里自带 sha256 摘要 —— 代理端唯一可靠的"内容是否完整"判据
    _blob_expect_digest = _extract_blob_digest(path) if _is_blob_request else None
    _blob_verify_on = bool(getattr(config.proxy, "blob_verify_digest", True))
    _blob_inline_cap = int(getattr(config.proxy, "blob_inline_verify_bytes", 0) or 0)

    # ===== 获取候选节点 =====
    candidates = proxy_manager.get_candidate_proxies(path)

    if candidates:
        cand_desc = ", ".join(f"{n.name}(speed={n.speed:.0f}B/s)" if n.id else f"{n.name}(fallback)" for n, _ in candidates[:5])
        total = len(candidates)
        logger.info(f"[route] path={path!r} -> 候选 {total} 个，前 5: [{cand_desc}]")
    else:
        logger.warning(f"[route] path={path!r} -> 无候选节点")

    # ===== 请求体与请求头 =====
    content = await request.body()

    headers_list = []
    for key, value in request.headers.items():
        if key.lower() not in ("host", "content-length"):
            headers_list.append((key, value))

    timeout = _get_timeout(path)
    _path_type = "blobs" if _is_blob_request else ("manifests" if _is_manifest_request else "probe")

    client = httpx.AsyncClient(
        follow_redirects=False,
        timeout=timeout,
    )

    r: httpx.Response | None = None
    proxy_node: ProxyNode | None = None
    last_error = None
    attempts_log: list[str] = []
    warmup_buffer: bytes = b""
    warmup_aiter: Optional[AsyncIterator[bytes]] = None
    # blob 完整性校验状态（采用节点后仍需在流式阶段做终态核对）
    _blob_declared_len: Optional[int] = None
    _blob_verified_len: Optional[int] = None

    _header_to = config.proxy.blob_header_timeout
    if _header_to is not None and _header_to <= 0:
        _header_to = None

    _warmup_seconds = float(getattr(config.proxy, "warmup_seconds", 0) or 0)
    _low_threshold = int(getattr(config.proxy, "low_speed_threshold", 0) or 0)
    _low_duration = float(getattr(config.proxy, "low_speed_duration", 0) or 0)

    for idx, (node, adjusted_path) in enumerate(candidates, start=1):
        upstream_url = f"{node.url.rstrip('/')}/v2/{adjusted_path}"
        if request.url.query:
            upstream_url += f"?{request.url.query}"

        logger.info(
            f"尝试节点 [{idx}/{len(candidates)}]: {node.name} ({node.url}) "
            f"type={_path_type} connect_timeout={timeout.connect}s read_timeout={timeout.read}"
            + (f" header_timeout={_header_to}s" if _is_blob_request and _header_to else "")
            + (f" warmup={_warmup_seconds}s" if _is_blob_request and _warmup_seconds > 0 else "")
        )

        try:
            if _is_blob_request and _header_to:
                r = await asyncio.wait_for(
                    _send_with_auth(client, request.method, upstream_url, headers_list, content, node),
                    timeout=_header_to,
                )
            else:
                r = await _send_with_auth(client, request.method, upstream_url, headers_list, content, node)
        except asyncio.TimeoutError:
            last_error = f"header timeout ({_header_to}s)"
            logger.warning(f"节点 {node.name} 响应头超时: {last_error}")
            attempts_log.append(f"{node.name}:header-timeout")
            if node.id is not None:
                proxy_manager.mark_node_failed(node.id, last_error)
                proxy_manager.mark_blob_failed(node.id, path)
            r = None
            continue
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout) as e:
            last_error = f"{type(e).__name__}: {e}"
            logger.warning(f"节点 {node.name} 连接失败: {last_error}")
            attempts_log.append(f"{node.name}:{type(e).__name__}")
            if node.id is not None:
                proxy_manager.mark_node_failed(node.id, last_error)
                proxy_manager.mark_blob_failed(node.id, path)
            r = None
            continue
        except Exception as e:
            last_error = str(e)
            logger.error(f"节点 {node.name} 异常: {last_error}")
            attempts_log.append(f"{node.name}:{type(e).__name__}")
            if node.id is not None:
                proxy_manager.mark_node_failed(node.id, last_error)
                proxy_manager.mark_blob_failed(node.id, path)
            r = None
            continue

        if r.status_code == 401 and (_is_blob_request or _is_manifest_request):
            reason = "HTTP 401 (auth failed)"
            logger.warning(f"节点 {node.name} 返回 {reason}，切换下一个候选")
            attempts_log.append(f"{node.name}:HTTP 401")
            try:
                await r.aclose()
            except Exception:
                pass
            if node.id is not None:
                proxy_manager.mark_node_failed(node.id, reason, cooldown=600)
                proxy_manager.mark_blob_failed(node.id, path)
            last_error = reason
            r = None
            continue

        if r.status_code in _retryable_codes:
            reason = f"HTTP {r.status_code}"
            logger.warning(f"节点 {node.name} 返回 {reason}，尝试下一个候选")
            attempts_log.append(f"{node.name}:{reason}")
            try:
                await r.aclose()
            except Exception:
                pass
            if node.id is not None:
                if r.status_code == 404:
                    # 404：节点本身没坏，只是没有这个对象 —— 只做 blob 级冷却，
                    # 不做节点级熔断（否则个别镜像缺失会误伤整个节点）
                    if _is_blob_request:
                        proxy_manager.mark_blob_failed(node.id, path)
                else:
                    proxy_manager.mark_node_failed(node.id, reason)
                    if r.status_code == 403:
                        proxy_manager.mark_blob_failed(node.id, path)
            last_error = reason
            r = None
            continue

        if config.proxy.follow_redirects and r.status_code in REDIRECT_STATUS_CODES:
            new_r = await _try_follow_redirects(client, r, request, content, headers_list, node)
            if new_r is None:
                reason = "follow-redirect failed"
                logger.warning(f"节点 {node.name} 跟随重定向失败，熔断 {config.proxy.follow_redirect_fail_cooldown}s")
                attempts_log.append(f"{node.name}:redirect-fail")
                if node.id is not None:
                    proxy_manager.mark_node_failed(
                        node.id,
                        reason,
                        cooldown=config.proxy.follow_redirect_fail_cooldown,
                    )
                    proxy_manager.mark_blob_failed(node.id, path)
                last_error = reason
                r = None
                continue
            r = new_r

            if r.status_code == 401 and (_is_blob_request or _is_manifest_request):
                reason = "HTTP 401 (auth failed, after redirect)"
                logger.warning(f"节点 {node.name} 重定向后返回 {reason}，切换下一个候选")
                attempts_log.append(f"{node.name}:HTTP 401")
                try:
                    await r.aclose()
                except Exception:
                    pass
                if node.id is not None:
                    proxy_manager.mark_node_failed(node.id, reason, cooldown=600)
                    proxy_manager.mark_blob_failed(node.id, path)
                last_error = reason
                r = None
                continue

        # ============================================================
        #  blob 预热测速 + 完整性校验（长度 + sha256 摘要）
        # ============================================================
        if _is_blob_request:
            _blob_declared_len = _parse_content_length(r.headers)
            # 上游做了 gzip 等编码时，解压后的字节数与 Content-Length 不可比，跳过长度校验
            if _get_header_ci(r.headers, "content-encoding"):
                _blob_declared_len = None

            _body_complete = False

            # ---------- 预热测速 ----------
            if _warmup_seconds > 0 and _low_threshold > 0:
                warmup = await _warmup_check_blob(r, _warmup_seconds, _low_threshold)
                if not warmup.ok:
                    if warmup.error:
                        logger.warning(f"节点 {node.name} 预热失败：{warmup.error}，切换下一个候选")
                        attempts_log.append(f"{node.name}:warmup-error")
                    else:
                        speed_kb = warmup.speed / 1024.0
                        thr_kb = _low_threshold / 1024.0
                        logger.warning(
                            f"节点 {node.name} 预热测速不达标：{speed_kb:.1f} KB/s " f"< {thr_kb:.1f} KB/s（窗口 {_warmup_seconds:.1f}s），切换下一个候选"
                        )
                        attempts_log.append(f"{node.name}:warmup-slow({speed_kb:.0f}KB/s)")
                    warmup_aiter = None
                    warmup_buffer = b""
                    try:
                        await r.aclose()
                    except Exception:
                        pass
                    if node.id is not None:
                        if warmup.error:
                            proxy_manager.mark_node_failed(
                                node.id,
                                warmup.error,
                                cooldown=config.proxy.timeout_fail_cooldown,
                            )
                        else:
                            proxy_manager.mark_node_failed(node.id, "low-speed")
                        proxy_manager.mark_blob_failed(node.id, path)
                    r = None
                    continue

                warmup_buffer = warmup.buffer
                warmup_aiter = warmup.aiter
                _body_complete = warmup.completed
                speed_kb = warmup.speed / 1024.0
                logger.info(
                    f"节点 {node.name} 预热通过：{speed_kb:.1f} KB/s"
                    + (f"（已缓冲 {len(warmup_buffer)} 字节）" if warmup_buffer else "（数据已下完）")
                )

            # ---------- 小 blob 整体缓冲 + sha256 校验 ----------
            # 校验不通过的响应绝不交给 Docker daemon（否则 daemon 只会报
            # "short read: expected N bytes but got M: unexpected EOF"，且无法换源重试）
            if _blob_verify_on and _blob_expect_digest and _blob_inline_cap > 0:
                _want_inline = _body_complete or (
                    _blob_declared_len is not None and _blob_declared_len <= _blob_inline_cap
                )
                if _want_inline:
                    _buf = warmup_buffer
                    _drain_err: Optional[str] = None
                    if not _body_complete:
                        _src = warmup_aiter
                        if _src is None:
                            _src = r.aiter_bytes(chunk_size=config.proxy.stream_chunk_size)
                        _buf, _drain_err = await _drain_blob_stream(_src, _buf, _blob_inline_cap)

                    _verify_ok = False
                    _verify_why = ""
                    if _drain_err:
                        _verify_why = f"读取中断（{_drain_err}）"
                    else:
                        _verify_ok, _verify_why = _verify_blob_bytes(
                            _buf,
                            _blob_expect_digest,
                            _blob_declared_len,
                        )

                    if not _verify_ok:
                        logger.warning(
                            f"节点 {node.name} 返回的 blob 内容不完整（{_verify_why}），"
                            f"丢弃该响应并切换下一个候选"
                        )
                        attempts_log.append(f"{node.name}:blob-integrity")
                        warmup_aiter = None
                        warmup_buffer = b""
                        try:
                            await r.aclose()
                        except Exception:
                            pass
                        if node.id is not None:
                            proxy_manager.mark_node_failed(node.id, "blob-integrity")
                            proxy_manager.mark_blob_failed(node.id, path)
                        r = None
                        continue

                    warmup_buffer = _buf
                    warmup_aiter = None
                    _blob_verified_len = len(_buf)
                    logger.info(f"节点 {node.name} blob 校验通过：{len(_buf)} 字节，sha256 与路径摘要一致")

        # ===== 成功采用该节点 =====
        if node.id is not None:
            proxy_manager.mark_node_success(node.id)
            proxy_manager.pin_node_for_path(path, node)

        proxy_node = node
        traffic_logger.log_traffic(bytes_uploaded=len(content), node_id=node.id)
        if r.status_code == 404 and _is_referrers_request:
            logger.info(f"节点 {node.name} 响应 404（该镜像无 referrers，属正常语义），采用此节点")
        else:
            logger.info(f"节点 {node.name} 响应 {r.status_code}，采用此节点")
        break

    # ===== 全部候选失败 =====
    if r is None or proxy_node is None:
        await client.aclose()
        summary = " | ".join(attempts_log) if attempts_log else (last_error or "unknown")
        logger.error(f"所有候选节点均失败: {summary}")

        # 【修复】只有 GET tag manifest 才算一次真正的拉取；HEAD 只是探测，不记录
        if _is_real_pull and image_name and image_tag:
            real_ip_fail = request.headers.get("x-forwarded-for", client_ip)
            try:
                traffic_logger.log_pull(
                    image=image_name,
                    tag=image_tag,
                    client_ip=real_ip_fail,
                    status="failed",
                    error_message=f"所有候选节点失败: {summary}",
                )
            except Exception as e:
                logger.error(f"记录拉取失败失败: {e}")

        if attempts_log and all(":HTTP 404" in a for a in attempts_log):
            # 所有节点都明确回 404：按 registry 语义返回 404，而不是笼统的 502
            if _is_manifest_request:
                return Response(
                    content='{"errors":[{"code":"MANIFEST_UNKNOWN","message":"manifest unknown"}]}',
                    status_code=404,
                    media_type="application/json",
                )
            if _is_blob_request:
                return Response(
                    content='{"errors":[{"code":"BLOB_UNKNOWN","message":"blob unknown"}]}',
                    status_code=404,
                    media_type="application/json",
                )

        return Response(
            content=('{"errors":[{"code":"UNKNOWN","message":"All upstream nodes failed. ' f'Tried: {summary}"}}]}}'),
            status_code=502,
            media_type="application/json",
        )

    # ===== 登记待定拉取 =====
    if _is_tag_manifest:
        real_ip = request.headers.get("x-forwarded-for", client_ip)
        try:
            traffic_logger.mark_pending_pull(
                image=image_name,
                tag=image_tag,
                client_ip=real_ip,
                node_id=proxy_node.id,
                node_name=proxy_node.name,
            )
        except Exception as e:
            logger.error(f"登记待定拉取失败: {e}")

    # ===== 响应头 =====
    resp_headers = dict(r.headers)

    auth_header = _get_header_ci(resp_headers, "www-authenticate")
    if auth_header:
        my_host = f"{request.url.scheme}://{request.url.netloc}"
        realm_match = re.search(r'realm="([^"]+)"', auth_header)
        if realm_match:
            upstream_realm = realm_match.group(1)
            b64_realm = base64.urlsafe_b64encode(upstream_realm.encode()).decode()
            new_realm = f"{my_host}/token?_upstream_realm={quote(b64_realm)}"
            _set_header_ci(resp_headers, "www-authenticate", auth_header.replace(upstream_realm, new_realm))

    if request.method != "HEAD":
        _pop_header_ci(resp_headers, "content-length")
    _pop_header_ci(resp_headers, "content-encoding")

    # 已通过完整性校验的小 blob：回填真实长度，让 daemon 能自行发现长度异常
    if _blob_verified_len is not None and request.method != "HEAD":
        _set_header_ci(resp_headers, "content-length", str(_blob_verified_len))

    if r.status_code not in REDIRECT_STATUS_CODES:
        _pop_header_ci(resp_headers, "location")

    real_client_ip = request.headers.get("x-forwarded-for", client_ip)
    _node_id = proxy_node.id
    _node_name = proxy_node.name

    _first_byte_to = config.proxy.blob_first_byte_timeout
    if _first_byte_to is not None and _first_byte_to <= 0:
        _first_byte_to = None

    async def iter_response():
        nonlocal warmup_buffer, warmup_aiter

        total_downloaded = 0
        recorded = False
        first_chunk = True

        # 转发内容的滚动 sha256：用于 blob 终态完整性核对
        _hash = hashlib.sha256()

        _err_status: Optional[str] = None
        _err_message: Optional[str] = None

        speed_samples: list[tuple[float, int]] = []

        # 顶栏实时速率：按时间窗口聚合流式 chunk，避免整层结束才采样
        _speed_sample_interval = 0.5
        _speed_last_ts = time.time()
        _speed_pending_bytes = 0

        def _sample_download_speed(n: int = 0, force: bool = False):
            nonlocal _speed_last_ts, _speed_pending_bytes
            if n > 0:
                _speed_pending_bytes += n
            if _speed_pending_bytes <= 0:
                return
            now = time.time()
            if force or now - _speed_last_ts >= _speed_sample_interval:
                try:
                    traffic_logger.log_speed(bytes_downloaded=_speed_pending_bytes)
                except Exception as e:
                    logger.debug(f"记录实时速率失败: {e}")
                _speed_pending_bytes = 0
                _speed_last_ts = now

        def _update_speed_samples():
            now = time.time()
            speed_samples.append((now, total_downloaded))
            cutoff = now - (_low_duration if _low_duration > 0 else 10.0)
            while len(speed_samples) > 2 and speed_samples[0][0] < cutoff:
                speed_samples.pop(0)

        def _is_low_speed() -> bool:
            if _low_duration <= 0 or _low_threshold <= 0:
                return False
            if len(speed_samples) < 2:
                return False
            oldest_t, oldest_b = speed_samples[0]
            newest_t, newest_b = speed_samples[-1]
            window = newest_t - oldest_t
            if window < _low_duration * 0.9:
                return False
            speed = (newest_b - oldest_b) / window if window > 0 else 0.0
            return speed < _low_threshold

        def _record():
            nonlocal recorded
            if recorded:
                return
            recorded = True
            _sample_download_speed(force=True)  # 冲刷尾部增量，避免末段速率丢失
            if total_downloaded <= 0:
                return
            try:
                traffic_logger.log_traffic(bytes_downloaded=total_downloaded, node_id=_node_id)
            except Exception as e:
                logger.error(f"记录流量失败: {e}")

            if _is_blob_request and track_image:
                try:
                    pull_id = traffic_logger.ensure_pull_record(track_image, real_client_ip)
                    if pull_id:
                        traffic_logger.add_bytes_to_pull(pull_id, total_downloaded)
                except Exception as e:
                    logger.error(f"累加拉取字节失败: {e}")

        if warmup_buffer:
            _hash.update(warmup_buffer)
            total_downloaded += len(warmup_buffer)
            _update_speed_samples()
            _sample_download_speed(len(warmup_buffer))
            yield warmup_buffer
            warmup_buffer = b""

        if warmup_aiter is not None:
            aiter = warmup_aiter
            warmup_aiter = None
        elif _blob_verified_len is not None:
            # 整个响应体已在预热阶段缓冲并通过完整性校验，
            # 上游响应已被读完，不能再次读取（否则触发 StreamConsumed）
            aiter = None
        else:
            aiter = r.aiter_bytes(chunk_size=config.proxy.stream_chunk_size)

        try:
            while aiter is not None:
                try:
                    if first_chunk and _is_blob_request and _first_byte_to:
                        chunk = await asyncio.wait_for(aiter.__anext__(), timeout=_first_byte_to)
                    else:
                        chunk = await aiter.__anext__()
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    logger.warning(
                        f"首字节超时（{_path_type}，{_first_byte_to}s）："
                        f"上游节点 {proxy_node.name if proxy_node else '?'} 无响应，标记熔断并中断流"
                    )
                    if _node_id is not None:
                        proxy_manager.mark_node_failed(
                            _node_id,
                            "first-byte-timeout",
                            cooldown=config.proxy.timeout_fail_cooldown,
                        )
                        if _is_blob_request:
                            proxy_manager.mark_blob_failed(_node_id, path)
                    _err_status = "failed"
                    _err_message = f"首字节超时（{_first_byte_to}s）"
                    _record()
                    return

                first_chunk = False
                _hash.update(chunk)
                total_downloaded += len(chunk)
                _update_speed_samples()
                _sample_download_speed(len(chunk))

                if _is_blob_request and _is_low_speed():
                    speed_kb = _low_threshold / 1024.0
                    logger.warning(
                        f"节点 {proxy_node.name if proxy_node else '?'} 持续低速"
                        f"（最近 {_low_duration:.0f}s 平均速度 < {speed_kb:.0f} KB/s），"
                        f"已下载 {total_downloaded/1024/1024:.2f} MB，中断流并熔断"
                    )
                    if _node_id is not None:
                        proxy_manager.mark_node_failed(
                            _node_id,
                            "low-speed",
                            cooldown=config.proxy.fail_cooldown,
                        )
                        proxy_manager.mark_blob_failed(_node_id, path)
                    _err_status = "failed"
                    _err_message = f"持续低速中断（已下载 {total_downloaded/1024/1024:.2f} MB）"
                    _record()
                    return

                yield chunk

            # ============================================================
            #  终态完整性核对：实际转发字节数 + sha256 摘要
            # ============================================================
            if (
                _is_blob_request
                and request.method != "HEAD"
                and _blob_verify_on
                and _blob_expect_digest
            ):
                _actual = _hash.hexdigest()
                if _actual != _blob_expect_digest:
                    _err_status = "failed"
                    _err_message = (
                        f"blob 完整性校验失败：期望 sha256:{_blob_expect_digest[:12]}…，"
                        f"实际 sha256:{_actual[:12]}…（已转发 {total_downloaded} 字节）"
                    )
                    logger.warning(
                        f"上游返回的 blob 内容与路径摘要不一致"
                        f"（期望 {_blob_expect_digest[:12]}…，实际 {_actual[:12]}…，"
                        f"已转发 {total_downloaded} 字节），"
                        f"熔断节点 {proxy_node.name if proxy_node else '?'}"
                    )
                    if _node_id is not None:
                        proxy_manager.mark_node_failed(_node_id, "blob-integrity")
                        proxy_manager.mark_blob_failed(_node_id, path)
                    _record()
                    return

                if _blob_declared_len is not None and total_downloaded != _blob_declared_len:
                    _err_status = "failed"
                    _err_message = (
                        f"blob 长度不符：上游声明 {_blob_declared_len} 字节，"
                        f"实际转发 {total_downloaded} 字节"
                    )
                    logger.warning(
                        f"上游返回的 blob 长度与声明不一致（{_err_message}），"
                        f"熔断节点 {proxy_node.name if proxy_node else '?'}"
                    )
                    if _node_id is not None:
                        proxy_manager.mark_node_failed(_node_id, "blob-truncated")
                        proxy_manager.mark_blob_failed(_node_id, path)
                    _record()
                    return

        except asyncio.CancelledError:
            _err_status = "cancelled"
            _err_message = "客户端断开连接"
            _record()
            raise
        except httpx.ReadTimeout as e:
            _err_status = "failed"
            _err_message = f"流式读取超时: {e}"
            logger.warning(f"流式读取超时（{_path_type}）：已下载 {total_downloaded} 字节，" f"read_timeout={timeout.read}。原始错误: {e}")
            if _node_id is not None:
                proxy_manager.mark_node_failed(
                    _node_id,
                    "readtimeout",
                    cooldown=config.proxy.timeout_fail_cooldown,
                )
                if _is_blob_request:
                    proxy_manager.mark_blob_failed(_node_id, path)
            _record()
            return
        except httpx.RemoteProtocolError as e:
            _err_status = "failed"
            _err_message = f"上游提前断开: {e}"
            logger.warning(f"上游提前断开连接（{_path_type}）：已下载 {total_downloaded} 字节: {e}")
            if _node_id is not None:
                proxy_manager.mark_node_failed(
                    _node_id,
                    "blob-truncated" if _is_blob_request else "remote-protocol-error",
                    cooldown=config.proxy.timeout_fail_cooldown,
                )
                if _is_blob_request:
                    proxy_manager.mark_blob_failed(_node_id, path)
            _record()
            return
        except Exception as e:
            _err_status = "failed"
            _err_message = f"{type(e).__name__}: {e}"
            logger.error(f"流式传输异常（{_path_type}）: {type(e).__name__}: {e}")
            if _node_id is not None:
                proxy_manager.mark_node_failed(_node_id, f"{type(e).__name__}: {e}")
                if _is_blob_request:
                    proxy_manager.mark_blob_failed(_node_id, path)
            _record()
            return
        finally:
            _record()
            if _err_status and _is_blob_request and track_image:
                try:
                    traffic_logger.log_pull(
                        image=track_image,
                        tag="",
                        client_ip=real_client_ip,
                        node_id=_node_id,
                        node_name=_node_name,
                        status=_err_status,
                        error_message=_err_message,
                    )
                except Exception as e:
                    logger.error(f"记录拉取异常状态失败: {e}")
            try:
                await r.aclose()
            except Exception:
                pass
            try:
                await client.aclose()
            except Exception:
                pass

    return StreamingResponse(
        iter_response(),
        status_code=r.status_code,
        headers=resp_headers,
    )


@router.get("/token")
async def proxy_token(request: Request):
    upstream_realm_b64 = request.query_params.get("_upstream_realm")
    url = DOCKER_AUTH_URL

    if upstream_realm_b64:
        try:
            decoded = unquote(upstream_realm_b64)
            missing_padding = len(decoded) % 4
            if missing_padding:
                decoded += "=" * (4 - missing_padding)
            url = base64.urlsafe_b64decode(decoded).decode("utf-8")
            logger.info(f"解析上游 token URL: {url}")
        except Exception as e:
            logger.warning(f"解析 _upstream_realm 失败: {e}")

    params = dict(request.query_params)
    params.pop("_upstream_realm", None)

    headers = dict(request.headers)
    headers.pop("host", None)
    headers.pop("content-length", None)

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(url, params=params, headers=headers)

            resp_headers = dict(resp.headers)
            resp_headers.pop("content-length", None)
            resp_headers.pop("content-encoding", None)

            return Response(
                content=resp.content,
                status_code=resp.status_code,
                headers=resp_headers,
            )
    except Exception as e:
        logger.error(f"Token 代理错误: {e}")
        return Response(content=f"Auth Error: {e}", status_code=500)


@router.api_route("/v2/", methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"])
async def proxy_v2_root(request: Request):
    return await proxy_v2(path="", request=request)


@router.api_route("/v2/{path:path}", methods=["GET", "HEAD", "POST", "PUT", "DELETE", "PATCH"])
async def proxy_v2_path(path: str, request: Request):
    return await proxy_v2(path=path, request=request)
