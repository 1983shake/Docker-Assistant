"""Docker Registry v2 代理：流式转发 + 加速源选择 + 认证透传。"""

import asyncio
import base64
import logging
import re
import time
from typing import AsyncIterator, Optional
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

_token_cache: dict[str, tuple[str, float]] = {}
_TOKEN_TTL = 240
_MAX_TOKEN_CACHE = 200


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


async def _warmup_check_blob(
    response: httpx.Response,
    warmup_seconds: float,
    threshold_bps: int,
) -> tuple[bool, bytes, float, "AsyncIterator[bytes]"]:
    chunks: list[bytes] = []
    total = 0
    start = time.time()
    aiter = response.aiter_bytes(chunk_size=config.proxy.stream_chunk_size)

    try:
        while True:
            elapsed = time.time() - start
            remaining = warmup_seconds - elapsed
            if remaining <= 0:
                break
            try:
                chunk = await asyncio.wait_for(
                    aiter.__anext__(),
                    timeout=remaining + 2.0,
                )
            except StopAsyncIteration:
                break
            except asyncio.TimeoutError:
                break
            chunks.append(chunk)
            total += len(chunk)
    except Exception as e:
        logger.debug(f"预热探测异常: {type(e).__name__}: {e}")

    elapsed = time.time() - start
    speed = total / elapsed if elapsed > 0 else 0.0

    if elapsed < warmup_seconds:
        return True, b"".join(chunks), speed, aiter

    ok = speed >= threshold_bps
    return ok, b"".join(chunks), speed, aiter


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
    _is_tag_manifest = bool(_is_manifest_request and image_name and image_tag and not image_tag.startswith("sha256:"))

    # 【新增】只有 GET 才算"拉取"，HEAD 只是探测
    _is_real_pull = _is_tag_manifest and request.method.upper() == "GET"

    _retryable_codes = MANIFEST_RETRYABLE_STATUS_CODES if _is_manifest_request else RETRYABLE_STATUS_CODES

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
            if node.id is not None and r.status_code != 404:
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
        #  blob 预热测速
        # ============================================================
        if _is_blob_request and _warmup_seconds > 0 and _low_threshold > 0:
            warmup_ok, warmup_chunks, warmup_speed, warmup_aiter = await _warmup_check_blob(
                r,
                _warmup_seconds,
                _low_threshold,
            )
            if not warmup_ok:
                speed_kb = warmup_speed / 1024.0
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
                    proxy_manager.mark_blob_failed(node.id, path)
                r = None
                continue
            else:
                speed_kb = warmup_speed / 1024.0
                logger.info(
                    f"节点 {node.name} 预热通过：{speed_kb:.1f} KB/s"
                    + (f"（已缓冲 {len(warmup_chunks)} 字节）" if warmup_chunks else "（数据已下完）")
                )
            warmup_buffer = warmup_chunks or b""

        # ===== 成功采用该节点 =====
        if node.id is not None:
            proxy_manager.mark_node_success(node.id)
            proxy_manager.pin_node_for_path(path, node)

        proxy_node = node
        traffic_logger.log_traffic(bytes_uploaded=len(content), node_id=node.id)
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

        if _is_manifest_request and attempts_log and all(":HTTP 404" in a for a in attempts_log):
            return Response(
                content='{"errors":[{"code":"MANIFEST_UNKNOWN","message":"manifest unknown"}]}',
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
            total_downloaded += len(warmup_buffer)
            _update_speed_samples()
            _sample_download_speed(len(warmup_buffer))
            yield warmup_buffer
            warmup_buffer = b""

        if warmup_aiter is not None:
            aiter = warmup_aiter
            warmup_aiter = None
        else:
            aiter = r.aiter_bytes(chunk_size=config.proxy.stream_chunk_size)

        try:
            while True:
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

        except asyncio.CancelledError:
            _err_status = "cancelled"
            _err_message = "客户端断开连接"
            _record()
            raise
        except httpx.ReadTimeout as e:
            _err_status = "failed"
            _err_message = f"流式读取超时: {e}"
            logger.warning(f"流式读取超时（{_path_type}）：已下载 {total_downloaded} 字节，" f"read_timeout={timeout.read}。原始错误: {e}")
            _record()
            return
        except httpx.RemoteProtocolError as e:
            _err_status = "failed"
            _err_message = f"上游提前断开: {e}"
            logger.warning(f"上游提前断开连接（{_path_type}）：已下载 {total_downloaded} 字节: {e}")
            _record()
            return
        except Exception as e:
            _err_status = "failed"
            _err_message = f"{type(e).__name__}: {e}"
            logger.error(f"流式传输异常（{_path_type}）: {type(e).__name__}: {e}")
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
