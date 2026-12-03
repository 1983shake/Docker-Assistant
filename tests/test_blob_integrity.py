#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""blob 截断 / 404 误判 的定向回归自测（无需 pytest，直接 python 运行）。

覆盖 5 个场景：
  1. 摘要提取 / 长度 + sha256 校验函数的单元断言
  2. 上游返回「自洽的截断体」（声明 4498、实到 4498，期望 15211）
     → 代理必须拦截该节点，换下一个候选，且绝不把截断内容转发给 daemon
  3. 上游声明完整长度却提前断流（RemoteProtocolError）
     → 代理必须拦截该节点并换源
  4. 大 blob（超过 inline 校验上限）走流式路径时的终态摘要核对
     → 记录 failed、熔断节点
  5. 所有节点对 blob 均回 404 → 返回 404 BLOB_UNKNOWN（而不是笼统 502）

运行：
    python tests/test_blob_integrity.py
"""

import asyncio
import hashlib
import io
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.routers import proxy as proxy_mod  # noqa: E402
from app import proxy_manager  # noqa: E402
from app import traffic as traffic_logger  # noqa: E402
from app.config import config  # noqa: E402

# ---------------------------------------------------------------- 全局常量

FULL_BLOB = bytes((i * 7 + 13) % 251 for i in range(15211))
TRUE_DIGEST = hashlib.sha256(FULL_BLOB).hexdigest()
TRUNC_LEN = 4498
TRUNC_BLOB = FULL_BLOB[:TRUNC_LEN]
IMAGE = "linuxserver/bookstack"
BLOB_PATH = f"{IMAGE}/blobs/sha256:{TRUE_DIGEST}"

_passed = []
_failed = []


def check(name: str, cond: bool, detail: str = "") -> None:
    if cond:
        _passed.append(name)
        print(f"  [PASS] {name}")
    else:
        _failed.append((name, detail))
        print(f"  [FAIL] {name} :: {detail}")


# ---------------------------------------------------------------- 上游桩服务


class _BlobHandler(BaseHTTPRequestHandler):
    payload = b""
    declared = None
    truncate_stream = False

    def do_GET(self):  # noqa: N802
        body = self.payload
        declared = len(body) if self.declared is None else self.declared
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(declared))
        self.end_headers()
        self.wfile.write(body)
        if self.truncate_stream:
            # 声明了完整长度却提前断流 → httpx 侧应抛 RemoteProtocolError
            self.close_connection = True
            try:
                self.wfile.flush()
                self.connection.close()
            except Exception:
                pass

    def log_message(self, *args):  # 静音
        pass


class _Upstream:
    def __init__(self, payload: bytes, declared=None, truncate=False):
        handler = type(
            "H",
            (_BlobHandler,),
            {"payload": payload, "declared": declared, "truncate_stream": truncate},
        )
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


class _Node:
    def __init__(self, node_id, name, url):
        self.id = node_id
        self.name = name
        self.url = url
        self.speed = 1024 * 1024


# ---------------------------------------------------------------- 请求桩


class _FakeURL:
    query = ""
    scheme = "http"
    netloc = "127.0.0.1:8000"


class _FakeClient:
    host = "127.0.0.1"


class _FakeRequest:
    method = "GET"

    def __init__(self):
        self.headers = {}
        self.client = _FakeClient()
        self.url = _FakeURL()

    async def body(self):
        return b""


# ---------------------------------------------------------------- 环境打桩

_pull_logs = []


def _install_stubs():
    """屏蔽数据库写入，并把候选节点替换成测试用的本地桩上游。"""
    traffic_logger.log_traffic = lambda **kw: None
    traffic_logger.log_pull = lambda **kw: _pull_logs.append(kw)
    traffic_logger.mark_pending_pull = lambda **kw: None
    traffic_logger.ensure_pull_record = lambda *a, **kw: None
    traffic_logger.add_bytes_to_pull = lambda *a, **kw: None


def _set_candidates(nodes):
    proxy_manager.get_candidate_proxies = lambda path="": [(n, path) for n in nodes]


async def _call_proxy(path: str, method: str = "GET"):
    req = _FakeRequest()
    req.method = method
    resp = await proxy_mod.proxy_v2(path, req)
    body = b""
    if hasattr(resp, "body_iterator"):
        async for chunk in resp.body_iterator:
            body += chunk
    return resp, body


# ---------------------------------------------------------------- 场景


async def scenario_1_units():
    print("\n[1] 摘要提取与校验函数")
    d = proxy_mod._extract_blob_digest(BLOB_PATH)
    check("从 blob 路径提取出 sha256", d == TRUE_DIGEST, f"得到 {d}")

    check(
        "非 blob 路径提取为空",
        proxy_mod._extract_blob_digest(f"{IMAGE}/manifests/latest") is None,
    )
    check(
        "完整内容校验通过",
        proxy_mod._verify_blob_bytes(FULL_BLOB, TRUE_DIGEST)[0] is True,
    )
    ok, why = proxy_mod._verify_blob_bytes(TRUNC_BLOB, TRUE_DIGEST)
    check("截断内容校验失败", ok is False, why)
    check("失败原因指向摘要不符", "sha256" in why, why)

    ok2, why2 = proxy_mod._verify_blob_bytes(FULL_BLOB, TRUE_DIGEST, declared_len=999)
    check("声明长度不符时校验失败", ok2 is False, why2)


async def scenario_2_selfconsistent_truncation():
    print("\n[2] 上游返回自洽的截断体（声明 4498 / 实到 4498，期望 15211）")
    bad = _Upstream(TRUNC_BLOB, declared=TRUNC_LEN)
    good = _Upstream(FULL_BLOB)
    try:
        bad_node = _Node(9001, "坏节点(截断)", bad.url)
        good_node = _Node(9002, "好节点(完整)", good.url)
        _set_candidates([bad_node, good_node])

        resp, body = await _call_proxy(BLOB_PATH)

        check("最终响应为 200", resp.status_code == 200, f"实际 {resp.status_code}")
        check(
            "转发给 daemon 的是完整 blob（非 4498 截断体）",
            body == FULL_BLOB,
            f"实际 {len(body)} 字节 / 期望 {len(FULL_BLOB)} 字节",
        )
        check(
            "坏节点已被标记 blob 级失败",
            proxy_manager.is_blob_failed(bad_node.id, BLOB_PATH) is True,
        )
        check(
            "坏节点已被标记节点级失败（熔断）",
            proxy_manager._failed_until.get(bad_node.id, 0) > 0,
        )
        check(
            "好节点未被误伤",
            proxy_manager._failed_until.get(good_node.id, 0) == 0,
        )
        cl = resp.headers.get("content-length")
        check(
            "已校验的 blob 回填了正确 content-length",
            cl == str(len(FULL_BLOB)),
            f"实际 {cl}",
        )
    finally:
        bad.close()
        good.close()


async def scenario_3_early_close():
    print("\n[3] 上游声明完整长度却提前断流（RemoteProtocolError）")
    bad = _Upstream(TRUNC_BLOB, declared=len(FULL_BLOB), truncate=True)
    good = _Upstream(FULL_BLOB)
    try:
        bad_node = _Node(9003, "坏节点(断流)", bad.url)
        good_node = _Node(9004, "好节点(完整)", good.url)
        _set_candidates([bad_node, good_node])

        resp, body = await _call_proxy(BLOB_PATH)

        check("最终响应为 200", resp.status_code == 200, f"实际 {resp.status_code}")
        check(
            "转发给 daemon 的是完整 blob",
            body == FULL_BLOB,
            f"实际 {len(body)} 字节",
        )
        check(
            "断流节点被熔断",
            proxy_manager._failed_until.get(bad_node.id, 0) > 0,
        )
    finally:
        bad.close()
        good.close()


async def scenario_4_streaming_final_check():
    print("\n[4] 大 blob 走流式路径的终态摘要核对（inline 上限调小）")
    old_cap = config.proxy.blob_inline_verify_bytes
    old_warmup = config.proxy.warmup_seconds
    config.proxy.blob_inline_verify_bytes = 1024  # 强制走流式路径
    config.proxy.warmup_seconds = 0.0  # 关闭预热，直接流式
    _pull_logs.clear()
    try:
        bad = _Upstream(TRUNC_BLOB, declared=TRUNC_LEN)
        bad_node = _Node(9005, "坏节点(流式截断)", bad.url)
        _set_candidates([bad_node])

        resp, body = await _call_proxy(BLOB_PATH)

        # 流式路径下响应头早已发出，状态码无法回退为错误码；
        # 但代理必须识别出内容被截断、记录 failed 并熔断节点
        check("已转发的字节数等于上游给的截断长度", len(body) == TRUNC_LEN, f"实际 {len(body)}")
        check(
            "坏节点被熔断",
            proxy_manager._failed_until.get(bad_node.id, 0) > 0,
        )
        failed_logs = [x for x in _pull_logs if x.get("status") == "failed"]
        check(
            "拉取记录标记为 failed",
            len(failed_logs) >= 1,
            f"_pull_logs={_pull_logs}",
        )
        if failed_logs:
            msg = failed_logs[-1].get("error_message") or ""
            check("失败原因指向完整性校验", "完整性" in msg or "sha256" in msg, msg)
    finally:
        config.proxy.blob_inline_verify_bytes = old_cap
        config.proxy.warmup_seconds = old_warmup
        bad.close()


async def scenario_5_blob_404():
    print("\n[5] 所有节点对 blob 均回 404 → 应返回 404 BLOB_UNKNOWN")
    missing = _Upstream(b"", declared=0)

    original_send = proxy_mod._send_with_auth

    async def _send_404(client, method, url, headers, content, node):
        resp = await original_send(client, method, url, headers, content, node)
        await resp.aclose()
        from httpx import Response as _R

        return _R(404, headers={"content-type": "application/json"}, content=b'{"errors":[]}')

    proxy_mod._send_with_auth = _send_404
    try:
        node = _Node(9006, "404节点", missing.url)
        _set_candidates([node])
        resp, _body = await _call_proxy(BLOB_PATH)
        check("返回 404", resp.status_code == 404, f"实际 {resp.status_code}")
        check(
            "返回码语义为 BLOB_UNKNOWN",
            "BLOB_UNKNOWN" in resp.body.decode("utf-8", "ignore"),
            resp.body.decode("utf-8", "ignore"),
        )
    finally:
        proxy_mod._send_with_auth = original_send
        missing.close()


async def main():
    print("=" * 72)
    print("blob 截断 / 404 误判 回归自测")
    print(f"目标 blob: {IMAGE} sha256:{TRUE_DIGEST[:16]}… ({len(FULL_BLOB)} 字节)")
    print(f"模拟截断: {TRUNC_LEN} 字节")
    print("=" * 72)

    print(f"\n配置: blob_verify_digest={config.proxy.blob_verify_digest} "
          f"blob_inline_verify_bytes={config.proxy.blob_inline_verify_bytes} "
          f"warmup_seconds={config.proxy.warmup_seconds}")

    _install_stubs()
    await scenario_1_units()
    await scenario_2_selfconsistent_truncation()
    await scenario_3_early_close()
    await scenario_4_streaming_final_check()
    await scenario_5_blob_404()

    print("\n" + "=" * 72)
    print(f"通过 {len(_passed)} 项，失败 {len(_failed)} 项")
    for name, detail in _failed:
        print(f"  FAILED: {name} :: {detail}")
    print("=" * 72)
    return 1 if _failed else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
