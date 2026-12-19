# -*- coding: utf-8 -*-
"""
真实 YugabyteDB Meko MCP 客户端（Streamable HTTP 协议）。
严格遵循 yugabyte/meko/src/meko/docs/api.md 规范：
- 端点: POST /mcp（支持 https://mcp.mekodata.ai/mcp 或本地 http://127.0.0.1:7777/mcp）
- 请求头: Accept: application/json, text/event-stream + Authorization: Bearer <token>
- 支持 initialize 握手、tools/list 探测、tools/call 调用，并自动解析 JSON 与 SSE 响应。
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import httpx


class MekoMCPError(RuntimeError):
    """Meko MCP 协议或远端服务调用异常。"""


class MekoMCPClient:
    """对接真实 Meko Cloud 或本机 Meko Server 的异步 Streamable HTTP MCP 客户端。"""

    def __init__(self, mcp_url: str, api_key: str = "", timeout: float = 30.0) -> None:
        self.mcp_url = mcp_url.rstrip("/")
        self.api_key = api_key.strip()
        self.timeout = timeout
        self._initialized = False

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json, text/event-stream",
            "User-Agent": "RelayMesh-Meko-Client/1.0",
        }
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        if extra:
            headers.update(extra)
        return headers

    def _parse_response(self, resp: httpx.Response) -> dict[str, Any]:
        """兼容解析 Meko 返回的 application/json 或 text/event-stream (SSE) JSON-RPC 帧。"""
        if resp.status_code >= 400:
            raise MekoMCPError(f"HTTP {resp.status_code}: {resp.text[:400]}")

        content_type = resp.headers.get("content-type", "")
        raw_text = resp.text.strip()
        if not raw_text:
            return {}

        if "text/event-stream" in content_type or raw_text.startswith("event:") or raw_text.startswith("data:"):
            # 从 SSE 流中提取最后一条有效 JSON-RPC data 帧
            last_payload: dict[str, Any] = {}
            for line in raw_text.splitlines():
                line = line.strip()
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                    if data_str:
                        try:
                            last_payload = json.loads(data_str)
                        except json.JSONDecodeError:
                            continue
            if not last_payload:
                raise MekoMCPError(f"Unable to parse SSE response from Meko: {raw_text[:240]}")
            return last_payload

        try:
            return resp.json()
        except Exception as exc:
            raise MekoMCPError(f"Invalid JSON from Meko: {exc}") from exc

    async def _rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        payload = {
            "jsonrpc": "2.0",
            "id": str(uuid.uuid4()),
            "method": method,
            "params": params or {},
        }
        async with httpx.AsyncClient(timeout=self.timeout) as client:
            resp = await client.post(self.mcp_url, headers=self._headers(), json=payload)
        data = self._parse_response(resp)
        if "error" in data and data["error"]:
            err = data["error"]
            raise MekoMCPError(f"MCP RPC error {err.get('code')}: {err.get('message')}")
        return data.get("result", {})

    async def initialize(self) -> dict[str, Any]:
        """执行标准 MCP initialize 握手，验证远端 Meko 服务与 Token 可用性。"""
        t0 = time.perf_counter()
        result = await self._rpc(
            "initialize",
            {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "RelayMesh", "version": "1.0.0"},
            },
        )
        self._initialized = True
        return {
            "ok": True,
            "latency_ms": round((time.perf_counter() - t0) * 1000, 1),
            "serverInfo": result.get("serverInfo", {}),
            "protocolVersion": result.get("protocolVersion"),
        }

    async def list_tools(self) -> list[dict[str, Any]]:
        """获取 Meko 暴露的全部 MCP 工具列表。"""
        if not self._initialized:
            await self.initialize()
        result = await self._rpc("tools/list", {})
        return result.get("tools", [])

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        """调用指定 Meko MCP 工具并自动解包 JSON 结果。"""
        if not self._initialized:
            try:
                await self.initialize()
            except Exception:
                # 某些无状态 Meko 端点可直接受理 tools/call，握手失败交由后续报错呈现
                pass

        result = await self._rpc("tools/call", {"name": tool_name, "arguments": arguments})
        if result.get("isError"):
            content = result.get("content", [])
            msg = content[0].get("text", str(result)) if content else str(result)
            raise MekoMCPError(f"Tool {tool_name} failed: {msg}")

        # 优先读取 Meko Cloud 标准 structuredContent.result 或 content[0].text
        text_payload = None
        structured = result.get("structuredContent")
        if isinstance(structured, dict) and "result" in structured:
            text_payload = structured["result"]
        elif isinstance(result.get("content"), list) and result["content"]:
            first = result["content"][0]
            if isinstance(first, dict):
                text_payload = first.get("text")

        if isinstance(text_payload, str):
            try:
                return json.loads(text_payload)
            except json.JSONDecodeError:
                return {"raw": text_payload}
        if text_payload is not None:
            return text_payload
        return result
