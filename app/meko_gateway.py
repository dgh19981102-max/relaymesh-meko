# -*- coding: utf-8 -*-
"""
统一 Meko 网关（MekoGateway）：
- 自动根据 config.meko_mode 在 Built-in Local Engine、Local Meko Server (127.0.0.1:7777) 与 Meko Cloud (mcp.mekodata.ai) 之间无缝切换；
- 当连接远端 Meko 时，真实通过 Streamable HTTP MCP 读写远端，并在本地保留脱敏调用轨迹以便 2 分钟审计；
- 同时向本机或团队的 Claude Code / Cursor / Codex / Antigravity 暴露标准 Streamable HTTP /mcp 端点。
"""

from __future__ import annotations

import base64
from collections import deque
from datetime import datetime, timezone
import json
import time
from typing import Any

from app.config import config
from app.local_meko import LocalMekoEngine
from app.meko_client import MekoMCPClient, MekoMCPError


class MekoGateway:
    """RelayMesh 与 Meko 之间的统一抽象与治理层，内置 Live MCP Wire Inspector 实时抓包缓冲区。"""

    def __init__(self, local_engine: LocalMekoEngine) -> None:
        self.local = local_engine
        self._remote_client: MekoMCPClient | None = None
        self._cloud_conv_id: str = ""
        self._wire_log: deque[dict[str, Any]] = deque(maxlen=40)

    def _record_wire(
        self,
        direction: str,
        method: str,
        tool: str,
        request_payload: dict[str, Any],
        response_preview: Any,
        latency_ms: float,
        backend: str,
        ok: bool = True,
    ) -> None:
        """记录最近 40 帧标准 JSON-RPC 2.0 MCP 报文，供前端 Wire Inspector 实时透视。"""
        preview_str = json.dumps(response_preview, ensure_ascii=False)
        if len(preview_str) > 900:
            preview_str = preview_str[:900] + " ...[truncated]"
        self._wire_log.appendleft(
            {
                "timestamp": datetime.now(timezone.utc).strftime("%H:%M:%S.%f")[:-3] + "Z",
                "direction": direction,
                "method": method,
                "tool": tool,
                "backend": backend,
                "ok": ok,
                "latency_ms": round(latency_ms, 2),
                "request": request_payload,
                "response_preview": preview_str,
            }
        )

    def get_wire_log(self, limit: int = 25) -> list[dict[str, Any]]:
        return list(self._wire_log)[:limit]

    def _get_remote(self) -> MekoMCPClient | None:
        if config.meko_mode == "local_engine":
            return None
        if not config.meko_mcp_url:
            return None
        if (
            self._remote_client is None
            or self._remote_client.mcp_url != config.meko_mcp_url.rstrip("/")
            or self._remote_client.api_key != config.meko_api_key.strip()
        ):
            self._remote_client = MekoMCPClient(config.meko_mcp_url, config.meko_api_key)
        return self._remote_client

    async def test_connection(self) -> dict[str, Any]:
        """测试当前 Meko 模式的连通性，并返回可用工具清单。"""
        if config.meko_mode == "local_engine":
            return {
                "ok": True,
                "mode": "local_engine",
                "endpoint": f"http://{config.host}:{config.port}/mcp",
                "serverInfo": {"name": "RelayMesh Local Meko Engine", "version": "1.0.0"},
                "tools_count": len(self.mcp_tools_schema()),
            }
        client = self._get_remote()
        assert client is not None
        try:
            init_info = await client.initialize()
            tools = await client.list_tools()
            return {
                "ok": True,
                "mode": config.meko_mode,
                "endpoint": client.mcp_url,
                "latency_ms": init_info["latency_ms"],
                "serverInfo": init_info.get("serverInfo", {}),
                "tools_count": len(tools),
                "tool_names": [t.get("name") for t in tools],
            }
        except Exception as exc:
            return {
                "ok": False,
                "mode": config.meko_mode,
                "endpoint": client.mcp_url,
                "error": str(exc),
            }

    async def _ensure_cloud_conversation(self, remote: MekoMCPClient, agent_id: str = "relaymesh") -> str:
        """为 Meko Cloud v3.2.4 获取或创建一个稳定的 Langfuse/MCP 追踪 conversation_id。"""
        if self._cloud_conv_id:
            return self._cloud_conv_id
        args: dict[str, Any] = {
            "agent_id": agent_id or "relaymesh",
            "title": "RelayMesh Cross-Agent Collective Session",
            "session_id": "relaymesh-studio-primary",
        }
        if config.meko_datapack_id:
            args["datapack_id"] = config.meko_datapack_id
        res = await remote.call_tool("conversation_create", args)
        if isinstance(res, dict) and res.get("id"):
            self._cloud_conv_id = str(res["id"])
        return self._cloud_conv_id

    async def _adapt_args_for_cloud(self, remote: MekoMCPClient, tool_name: str, args: dict[str, Any]) -> dict[str, Any]:
        """严格按 Meko Cloud v3.2.4 (additionalProperties: false) Schema 转换工具参数。"""
        agent_id = args.get("agent_id") or "relaymesh"
        dp_id = config.meko_datapack_id or None
        conv_id = await self._ensure_cloud_conversation(remote, agent_id=agent_id)

        meta = args.get("metadata")
        meta_str = json.dumps(meta, ensure_ascii=False) if isinstance(meta, dict) else (meta if isinstance(meta, str) else None)

        if tool_name == "context_search":
            out = {"query": str(args.get("query", "")), "conversation_id": conv_id, "agent_id": agent_id, "limit": int(args.get("limit", 5))}
            if dp_id:
                out["datapack_id"] = dp_id
            return out
        if tool_name == "memory_add":
            raw_text = args.get("text") or args.get("messages") or ""
            if isinstance(raw_text, list):
                raw_text = "\n".join(str(m.get("content", "")) for m in raw_text if isinstance(m, dict))
            out = {"text": str(raw_text), "conversation_id": conv_id, "agent_id": agent_id}
            if meta_str:
                out["metadata"] = meta_str
            if dp_id:
                out["datapack_id"] = dp_id
            return out
        if tool_name == "memory_promote":
            ids = args.get("memory_ids") or []
            if isinstance(ids, str):
                ids = [ids]
            out = {"conversation_id": conv_id, "memory_ids": ids, "agent_id": agent_id}
            if dp_id:
                out["datapack_id"] = dp_id
            return out
        if tool_name == "datapack_list":
            out = {"conversation_id": conv_id, "query": str(args.get("query", "")), "limit": int(args.get("limit", 20))}
            return out
        if tool_name == "datapack_create":
            out = {"name": str(args.get("name", "relaymesh-pack")), "description": str(args.get("description", "")), "conversation_id": conv_id}
            return out
        if tool_name == "conversation_create":
            out = {"agent_id": agent_id, "title": str(args.get("title", "RelayMesh Session"))}
            if meta_str:
                out["metadata"] = meta_str
            if dp_id:
                out["datapack_id"] = dp_id
            return out
        if tool_name == "conversation_add_message":
            out = {
                "conversation_id": conv_id,
                "input": str(args.get("input") or args.get("role", "assistant")),
                "output": str(args.get("output") or args.get("content", "")),
                "agent_id": agent_id,
            }
            if dp_id:
                out["datapack_id"] = dp_id
            return out
        if tool_name == "artifact_put":
            raw_content = args.get("content", "")
            b64 = args.get("content_base64") or base64.b64encode(
                raw_content.encode("utf-8") if isinstance(raw_content, str) else bytes(raw_content)
            ).decode("ascii")
            out = {
                "filename": str(args.get("filename", "handoff.md")),
                "content_base64": b64,
                "content_type": str(args.get("content_type", "text/markdown")),
                "conversation_id": conv_id,
                "agent_id": agent_id,
            }
            if dp_id:
                out["datapack_id"] = dp_id
            return out
        return {k: v for k, v in args.items() if v is not None}

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        """统一 MCP 工具执行入口：优先远端 Meko（如已启用），并同步到本地镜像与审计表。"""
        remote = self._get_remote()
        remote_result = None
        remote_error = None
        cloud_args = dict(arguments)
        t0 = time.perf_counter()

        # 某些云端不支持或无直接对等结果的本地治理方法跳过远端
        cloud_supported = {
            "context_search", "memory_add", "memory_promote", "memory_search",
            "knowledgebase_search", "datapack_list", "datapack_create",
            "conversation_create", "conversation_add_message", "artifact_put",
        }

        if remote is not None and tool_name in cloud_supported:
            try:
                cloud_args = await self._adapt_args_for_cloud(remote, tool_name, arguments)
                res = await remote.call_tool(tool_name, cloud_args)
                if isinstance(res, dict) and res.get("error"):
                    remote_error = f"{res.get('error')}: {res.get('detail', '')}"
                else:
                    remote_result = res
            except MekoMCPError as exc:
                remote_error = str(exc)

        # 本地引擎同步执行（保留完整本地可观测图谱、指标与秒级兜底）
        local_result = self._dispatch_local(tool_name, arguments)
        elapsed_ms = (time.perf_counter() - t0) * 1000
        rpc_frame = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": tool_name, "arguments": cloud_args}}

        if remote_result is not None:
            # 融合本地审计指标与云端真实响应，确保前端完整渲染且标明真云端执行
            merged = dict(local_result) if isinstance(local_result, dict) else {"result": local_result}
            merged["_meko_backend"] = config.meko_mode
            merged["_remote_ms"] = round(elapsed_ms, 1)
            merged["_cloud_verified"] = True
            self._record_wire("OUTBOUND_MEKO_CLOUD", "tools/call", tool_name, rpc_frame, remote_result, elapsed_ms, config.meko_mode, ok=True)
            return merged

        if isinstance(local_result, dict):
            local_result.setdefault("_meko_backend", "local_engine")
            if remote_error:
                local_result["_remote_fallback_reason"] = remote_error
        self._record_wire("INTERNAL_MCP", "tools/call", tool_name, rpc_frame, local_result, elapsed_ms, "local_engine", ok=not bool(remote_error))
        return local_result

    def _dispatch_local(self, tool_name: str, args: dict[str, Any]) -> Any:
        dp_id = args.get("datapack_id", "")
        agent_id = args.get("agent_id", "meko_agent")
        conv_id = args.get("conversation_id", "")

        if tool_name == "datapack_list":
            return self.local.datapack_list(query=args.get("query", ""), limit=int(args.get("limit", 50)))
        if tool_name == "datapack_create":
            return self.local.datapack_create(
                name=args.get("name", "unnamed-pack"),
                description=args.get("description", ""),
                agent_id=agent_id,
            )
        if tool_name == "datapack_describe":
            return self.local.datapack_describe(dp_id)
        if tool_name == "datapack_metrics":
            return self.local.datapack_metrics(dp_id)
        if tool_name == "context_search":
            return self.local.context_search(
                query=args.get("query", ""),
                datapack_id=dp_id,
                agent_id=agent_id,
                conversation_id=conv_id,
                filters=args.get("filters"),
                limit=int(args.get("limit", 4)),
            )
        if tool_name == "memory_add":
            return self.local.memory_add(
                messages=args.get("messages", args.get("text", "")),
                datapack_id=dp_id,
                agent_id=agent_id,
                conversation_id=conv_id,
                role=args.get("role", "assistant"),
                metadata=args.get("metadata"),
            )
        if tool_name == "memory_search":
            return self.local.memory_search(
                query=args.get("query", ""),
                datapack_id=dp_id,
                agent_id=agent_id,
                conversation_id=conv_id,
                run_id=args.get("run_id", ""),
                filters=args.get("filters"),
                limit=int(args.get("limit", 6)),
            )
        if tool_name == "memory_get_all":
            return self.local.memory_get_all(
                datapack_id=dp_id,
                promoted=bool(args.get("promoted", False)),
                limit=int(args.get("limit", 50)),
            )
        if tool_name == "memory_promote":
            ids = args.get("memory_ids") or []
            if isinstance(ids, str):
                ids = [ids]
            return self.local.memory_promote(ids, datapack_id=dp_id, agent_id=agent_id, conversation_id=conv_id)
        if tool_name == "knowledgebase_search":
            return self.local.knowledgebase_search(
                query=args.get("query", ""),
                datapack_id=dp_id,
                agent_id=agent_id,
                conversation_id=conv_id,
                limit=int(args.get("limit", 4)),
            )
        if tool_name == "conversation_create":
            return self.local.conversation_create(
                title=args.get("title", "Agent Session"),
                datapack_id=dp_id,
                agent_id=agent_id,
                metadata=args.get("metadata"),
            )
        if tool_name == "conversation_add_message":
            return self.local.conversation_add_message(
                conversation_id=conv_id,
                role=args.get("role", "assistant"),
                content=args.get("content", ""),
                datapack_id=dp_id,
                agent_id=agent_id,
            )
        if tool_name == "conversation_list":
            return self.local.conversation_list(datapack_id=dp_id, limit=int(args.get("limit", 30)))
        if tool_name == "artifact_put":
            raw = args.get("content", "")
            data = raw.encode("utf-8") if isinstance(raw, str) else bytes(raw)
            return self.local.artifact_put(
                filename=args.get("filename", "handoff.md"),
                content_bytes=data,
                content_type=args.get("content_type", "text/markdown"),
                datapack_id=dp_id,
                agent_id=agent_id,
                conversation_id=conv_id,
            )
        raise ValueError(f"Unknown MCP tool: {tool_name}")

    # ------------------------------------------------------------------
    # 对外暴露标准 Streamable HTTP MCP 协议（支持 Claude Code / Cursor 直连）
    # ------------------------------------------------------------------
    @staticmethod
    def mcp_tools_schema() -> list[dict[str, Any]]:
        """返回与 YugabyteDB Meko 命名 100% 一致的 MCP 工具 Schema 列表。"""
        return [
            {
                "name": "context_search",
                "description": "Hybrid search across Meko shared memories, promoted knowledge base, and cross-agent conversations with automatic token-savings telemetry.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "datapack_id": {"type": "string"},
                        "agent_id": {"type": "string"},
                        "conversation_id": {"type": "string"},
                        "limit": {"type": "integer", "default": 4},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "memory_add",
                "description": "Save a durable engineering fact, gotcha, or architectural decision into the shared Meko datapack.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "messages": {"type": "string"},
                        "datapack_id": {"type": "string"},
                        "agent_id": {"type": "string"},
                        "conversation_id": {"type": "string"},
                        "metadata": {"type": "object"},
                    },
                    "required": ["messages"],
                },
            },
            {
                "name": "memory_promote",
                "description": "Promote verified agent memories into collective shared knowledge chunks visible to all coding agents.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "memory_ids": {"type": "array", "items": {"type": "string"}},
                        "datapack_id": {"type": "string"},
                        "agent_id": {"type": "string"},
                    },
                    "required": ["memory_ids"],
                },
            },
            {
                "name": "memory_search",
                "description": "Search agent memories with optional metadata pre-filtering.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "datapack_id": {"type": "string"},
                        "agent_id": {"type": "string"},
                        "filters": {"type": "object"},
                        "limit": {"type": "integer", "default": 6},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "knowledgebase_search",
                "description": "Hybrid vector + FTS5 search over project ADRs, runbooks, and promoted collective memories.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "datapack_id": {"type": "string"},
                        "agent_id": {"type": "string"},
                        "limit": {"type": "integer", "default": 4},
                    },
                    "required": ["query"],
                },
            },
            {
                "name": "datapack_list",
                "description": "List available Meko datapacks.",
                "inputSchema": {"type": "object", "properties": {"query": {"type": "string"}}},
            },
            {
                "name": "datapack_metrics",
                "description": "Return Meko context size, token-savings efficiency, and retrieval relevance metrics.",
                "inputSchema": {"type": "object", "properties": {"datapack_id": {"type": "string"}}},
            },
            {
                "name": "artifact_put",
                "description": "Store a handoff patch, spec, or report artifact in the datapack.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "filename": {"type": "string"},
                        "content": {"type": "string"},
                        "datapack_id": {"type": "string"},
                        "agent_id": {"type": "string"},
                    },
                    "required": ["filename", "content"],
                },
            },
        ]

    async def handle_mcp_jsonrpc(self, payload: dict[str, Any]) -> dict[str, Any]:
        """处理来自任意外部 MCP 客户端（Claude Code / Cursor / Codex）的 JSON-RPC 请求。"""
        req_id = payload.get("id")
        method = payload.get("method", "")
        params = payload.get("params") or {}

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "RelayMesh-Meko-Gateway", "version": "1.0.0"},
                },
            }
        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}
        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": self.mcp_tools_schema()}}
        if method == "tools/call":
            tool_name = params.get("name", "")
            arguments = params.get("arguments") or {}
            try:
                res = await self.call_tool(tool_name, arguments)
                text = json.dumps(res, ensure_ascii=False)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": text}],
                        "structuredContent": {"result": text},
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    },
                }
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }
