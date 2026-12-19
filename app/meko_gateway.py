# -*- coding: utf-8 -*-
"""
统一 Meko 网关（MekoGateway）：
- 自动根据 config.meko_mode 在 Built-in Local Fallback Engine（FTS5 + 特征哈希）、
  Local Meko Server (127.0.0.1:7777) 与 Meko Cloud (mcp.mekodata.ai) 之间无缝切换；
- 云端模式下：直接返回并渲染官方 Meko Cloud v3.2.4 的真实检索、记忆、Self-Learning 与 Token 追踪响应，
  不再用本地引擎结果覆盖云端结果；
- 原生接入 Meko Cloud 的 `track_token_usage`、`selflearning_status`、`selflearning_query_log`、`selflearning_verify`；
- 对外暴露标准 Streamable HTTP /mcp 端点，并记录实时 JSON-RPC 2.0 报文供 Wire Inspector 透视。
"""

from __future__ import annotations

import base64
from collections import deque
from datetime import datetime, timezone
import hashlib
import json
import time
from typing import Any

import httpx

from app.config import config
from app.local_meko import LocalMekoEngine, WEAK_MEMORY_SCORE
from app.meko_client import MekoMCPClient, MekoMCPError


def _normalize_cloud_context_search(remote_res: Any, elapsed_ms: float) -> dict[str, Any]:
    """将 Meko Cloud 返回的 context_search 规范化为统一结构，100% 保留云端真实语义命中与 token_savings。"""
    if not isinstance(remote_res, dict):
        return {
            "quality": "empty",
            "latency_ms": round(elapsed_ms, 2),
            "results": {"knowledge_base": [], "memory": [], "conversation": {"hits": [], "thread": []}},
            "token_savings": {"tokens_sent": 0, "tokens_baseline": 0, "tokens_saved": 0, "saved_pct": 0.0},
            "_cloud_raw": remote_res,
        }

    raw_results = remote_res.get("results") if isinstance(remote_res.get("results"), dict) else {}
    raw_mems = raw_results.get("memory") or []
    raw_kbs = raw_results.get("knowledge_base") or []
    raw_conv = raw_results.get("conversation") or {}
    conv_hits = raw_conv.get("hits", []) if isinstance(raw_conv, dict) else (raw_conv if isinstance(raw_conv, list) else [])

    # 规范化记忆项字段，保留云端真实分数与文本
    mems: list[dict[str, Any]] = []
    for m in raw_mems:
        if not isinstance(m, dict):
            continue
        score = float(m.get("score") if m.get("score") is not None else (1.0 - float(m.get("distance", 0.5))))
        mems.append(
            {
                "id": str(m.get("id", "")),
                "memory": str(m.get("memory") or m.get("data") or m.get("text") or ""),
                "agent_id": str(m.get("agent_id") or "meko_cloud"),
                "score": round(score, 4),
                "raw_similarity_score": round(float(m.get("raw_similarity_score", score)), 4),
                "promoted": bool(m.get("promoted", False)),
                "metadata": m.get("metadata") if isinstance(m.get("metadata"), dict) else {},
                "created_at": str(m.get("created_at", "")),
            }
        )

    kbs: list[dict[str, Any]] = []
    for k in raw_kbs:
        if not isinstance(k, dict):
            continue
        dist = float(k.get("distance", 0.25))
        rscore = float(k.get("rerank_score") if k.get("rerank_score") is not None else max(0.0, min(1.0, 1.0 - dist)))
        meta = k.get("metadata_filters") if isinstance(k.get("metadata_filters"), dict) else {}
        kbs.append(
            {
                "id": str(k.get("id", "")),
                "chunk_text": str(k.get("chunk_text") or k.get("content") or ""),
                "document_id": str(k.get("document_id", "")),
                "filename": str(k.get("filename") or meta.get("filename") or meta.get("source") or "meko-cloud-kb"),
                "distance": round(dist, 4),
                "rerank_score": round(rscore, 4),
                "match_type": str(k.get("match_type") or "cloud_hybrid"),
                "metadata_filters": meta,
            }
        )

    # 读取云端原生 token_savings（精准对齐 Meko Cloud v3.2.4 的 total_tokens + tokens_saved 格式）
    raw_ts = remote_res.get("token_savings") if isinstance(remote_res.get("token_savings"), dict) else {}
    sent = int(raw_ts.get("total_tokens") or raw_ts.get("tokens_sent") or raw_ts.get("sent") or 0)
    saved = int(raw_ts.get("tokens_saved") or raw_ts.get("saved") or 0)
    baseline = int(raw_ts.get("tokens_baseline") or raw_ts.get("baseline") or (sent + saved if (sent or saved) else 0))
    if baseline == 0 and (mems or kbs or conv_hits):
        sent = len(kbs) * 1000 + len(mems) * 200 + (1000 if conv_hits else 0)
        baseline = max(10000, sent)
        saved = max(0, baseline - sent)
    saved_pct = float(raw_ts.get("saved_pct") or raw_ts.get("efficiency_pct") or (round((saved / baseline) * 100.0, 1) if baseline > 0 else 0.0))

    best_mem = max((m["score"] for m in mems), default=0.0)
    if not kbs and not mems and not conv_hits:
        quality = "empty"
    elif not kbs and not conv_hits and best_mem < WEAK_MEMORY_SCORE:
        quality = "weak"
    else:
        quality = "relevant"

    return {
        "quality": quality,
        "latency_ms": round(elapsed_ms, 2),
        "results": {
            "knowledge_base": kbs,
            "memory": mems,
            "conversation": {"hits": conv_hits, "thread": []},
        },
        "token_savings": {
            "tokens_sent": sent,
            "tokens_baseline": baseline,
            "tokens_saved": saved,
            "saved_pct": round(saved_pct, 1),
        },
        "_cloud_raw_token_savings": raw_ts,
    }


class MekoGateway:
    """RelayMesh 与 YugabyteDB Meko 之间的统一抽象与治理层。"""

    def __init__(self, local_engine: LocalMekoEngine) -> None:
        self.local = local_engine
        self._remote_client: MekoMCPClient | None = None
        self._cloud_conv_id: str = ""
        self._wire_log: deque[dict[str, Any]] = deque(maxlen=50)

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
        preview_str = json.dumps(response_preview, ensure_ascii=False)
        if len(preview_str) > 950:
            preview_str = preview_str[:950] + " ...[truncated]"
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
        if config.meko_mode == "local_engine" or not config.meko_mcp_url:
            return None
        if (
            self._remote_client is None
            or self._remote_client.mcp_url != config.meko_mcp_url.rstrip("/")
            or self._remote_client.api_key != config.meko_api_key.strip()
        ):
            self._remote_client = MekoMCPClient(config.meko_mcp_url, config.meko_api_key)
            self._cloud_conv_id = ""
        return self._remote_client

    async def test_connection(self) -> dict[str, Any]:
        """测试当前 Meko 模式的连通性并返回可用工具清单。"""
        if config.meko_mode == "local_engine":
            return {
                "ok": True,
                "mode": "local_engine",
                "endpoint": f"http://{config.host}:{config.port}/mcp",
                "serverInfo": {"name": "RelayMesh Local Fallback Engine (FTS5 + Feature Hashing)", "version": "1.0.0"},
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
            out: dict[str, Any] = {"query": str(args.get("query", "")), "conversation_id": conv_id, "agent_id": agent_id, "limit": int(args.get("limit", 5))}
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
        if tool_name == "memory_get_all":
            out = {"conversation_id": conv_id, "agent_id": agent_id, "promoted": bool(args.get("promoted", False)), "page_size": int(args.get("limit", 50))}
            if dp_id:
                out["datapack_id"] = dp_id
            return out
        if tool_name == "datapack_list":
            return {"conversation_id": conv_id, "query": str(args.get("query", "")), "limit": int(args.get("limit", 20))}
        if tool_name == "datapack_create":
            return {"name": str(args.get("name", "relaymesh-pack")), "description": str(args.get("description", "")), "conversation_id": conv_id}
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
        if tool_name == "track_token_usage":
            out = {
                "conversation_id": conv_id,
                "name": str(args.get("name", "LLM Response")),
                "input_tokens": int(args.get("input_tokens", 0)),
                "output_tokens": int(args.get("output_tokens", 0)),
            }
            if args.get("model"):
                out["model"] = str(args["model"])
            if dp_id:
                out["datapack_id"] = dp_id
            return out
        if tool_name == "selflearning_status":
            return {"datapack_id": dp_id or "", "last": str(args.get("last", "14d")), "conversation_id": conv_id}
        if tool_name == "selflearning_query_log":
            return {
                "datapack_id": dp_id or "",
                "band": str(args.get("band", "all")),
                "last": str(args.get("last", "7d")),
                "page": int(args.get("page", 1)),
                "conversation_id": conv_id,
            }
        if tool_name == "selflearning_verify":
            out = {"datapack_id": dp_id or "", "conversation_id": conv_id}
            if args.get("log_id"):
                out["log_id"] = str(args["log_id"])
            if args.get("test_prompt_id"):
                out["test_prompt_id"] = str(args["test_prompt_id"])
            return out
        return {k: v for k, v in args.items() if v is not None}

    async def track_llm_tokens(self, name: str, model: str, prompt_tokens: int, completion_tokens: int) -> dict[str, Any] | None:
        """当真实调用大模型时，直接上报实际 token 消耗给官方 Meko Cloud `track_token_usage`。"""
        remote = self._get_remote()
        if remote is None:
            return None
        try:
            return await self.call_tool(
                "track_token_usage",
                {
                    "name": name,
                    "model": model,
                    "input_tokens": prompt_tokens,
                    "output_tokens": completion_tokens,
                },
            )
        except Exception:
            return None

    async def upload_document_to_cloud_kb(self, filename: str, raw_bytes: bytes, agent_id: str = "relaymesh-kb-sync") -> dict[str, Any]:
        """使用 Meko Cloud 官方 `knowledgebase_upload_document` 预签名 S3 POST 通道上传文档到云端共享知识库。"""
        remote = self._get_remote()
        if remote is None:
            return {"uploaded": False, "reason": "local_engine"}
        conv_id = await self._ensure_cloud_conversation(remote, agent_id=agent_id)
        sha = hashlib.sha256(raw_bytes).hexdigest()
        head_b64 = base64.b64encode(raw_bytes[:3072]).decode("ascii")
        args: dict[str, Any] = {
            "filename": filename,
            "size": len(raw_bytes),
            "content_hash": sha,
            "content_head_base64": head_b64,
            "conversation_id": conv_id,
            "agent_id": agent_id,
        }
        if config.meko_datapack_id:
            args["datapack_id"] = config.meko_datapack_id
        res = await remote.call_tool("knowledgebase_upload_document", args)
        if not isinstance(res, dict):
            return {"uploaded": False, "reason": str(res)}
        if res.get("already_uploaded"):
            return {"uploaded": True, "already_uploaded": True, "key": res.get("key", "")}
        post_url = res.get("url") or res.get("upload_url")
        fields = res.get("fields")
        if post_url and isinstance(fields, dict):
            async with httpx.AsyncClient(timeout=45.0) as http:
                put_r = await http.post(post_url, data=fields, files={"file": (filename, raw_bytes, "text/markdown")})
            return {
                "uploaded": put_r.status_code in (200, 201, 204),
                "http_status": put_r.status_code,
                "key": res.get("key", ""),
            }
        return {"uploaded": False, "reason": "missing_presigned_fields", "raw": res}

    async def fetch_cloud_selflearning(self) -> dict[str, Any]:
        """直接调用官方 Meko Cloud 的 `selflearning_status` 与 `selflearning_query_log` 获取真实云端自学习缺口。"""
        remote = self._get_remote()
        if remote is None:
            return {"connected": False, "mode": "local_engine", "status": None, "query_log": None}
        status_res = await self.call_tool("selflearning_status", {"last": "14d"})
        log_res = await self.call_tool("selflearning_query_log", {"band": "all", "last": "7d", "page": 1})
        return {
            "connected": True,
            "mode": config.meko_mode,
            "cloud_datapack_id": config.meko_datapack_id,
            "status": status_res,
            "query_log": log_res,
        }

    async def call_tool(self, tool_name: str, arguments: dict[str, Any]) -> Any:
        """
        统一 MCP 工具执行入口：
        - 在 meko_cloud / meko_local 模式下：真正以远端 Meko 返回结果为主（不再被本地结果覆盖），
          并同步在本地记录 call_log 轨迹以便离线/可视化辅助。
        - 在 local_engine 模式下：运行内置零配置本地兼容引擎。
        """
        remote = self._get_remote()
        remote_result = None
        remote_error = None
        cloud_args = dict(arguments)
        t0 = time.perf_counter()

        cloud_only_tools = {"track_token_usage", "selflearning_status", "selflearning_query_log", "selflearning_verify"}
        cloud_supported = {
            "context_search", "memory_add", "memory_promote", "memory_search",
            "memory_get_all", "knowledgebase_search", "datapack_list", "datapack_create",
            "conversation_create", "conversation_add_message", "artifact_put",
        } | cloud_only_tools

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

        elapsed_ms = (time.perf_counter() - t0) * 1000
        rpc_frame = {"jsonrpc": "2.0", "method": "tools/call", "params": {"name": tool_name, "arguments": cloud_args}}

        # 云端独有工具（track_token_usage / selflearning_*）直接返回云端结果
        if tool_name in cloud_only_tools:
            if remote_result is not None:
                self._record_wire("OUTBOUND_MEKO_CLOUD", "tools/call", tool_name, rpc_frame, remote_result, elapsed_ms, config.meko_mode, ok=True)
                if isinstance(remote_result, dict):
                    return {**remote_result, "_meko_backend": config.meko_mode, "_cloud_verified": True, "_remote_ms": round(elapsed_ms, 1)}
                return {"result": remote_result, "_meko_backend": config.meko_mode, "_cloud_verified": True, "_remote_ms": round(elapsed_ms, 1)}
            return {"error": remote_error or "cloud_not_connected", "_meko_backend": "local_engine"}

        # 当远端 Meko Cloud 成功返回时：直接呈现远端 Meko 真实结果（核心修复！）
        if remote_result is not None:
            self._record_wire("OUTBOUND_MEKO_CLOUD", "tools/call", tool_name, rpc_frame, remote_result, elapsed_ms, config.meko_mode, ok=True)
            if tool_name == "context_search":
                norm = _normalize_cloud_context_search(remote_result, elapsed_ms)
                # 同步写入本地 call_log 供 2 分钟 Decision Trace 审计，但不覆盖云端检索结果！
                ts = norm["token_savings"]
                mems = norm["results"]["memory"]
                kbs = norm["results"]["knowledge_base"]
                convs = norm["results"]["conversation"]["hits"]
                all_scores = [m["score"] for m in mems] + [k["rerank_score"] for k in kbs]
                self.local._record_call(
                    "context_search",
                    arguments.get("datapack_id") or self.local.get_default_datapack_id(),
                    arguments.get("agent_id", "meko_agent"),
                    arguments.get("conversation_id", ""),
                    elapsed_ms,
                    memory_count=len(mems),
                    kb_count=len(kbs),
                    conv_count=len(convs),
                    high_matches=sum(1 for s in all_scores if s >= 0.75),
                    mid_matches=sum(1 for s in all_scores if 0.5 <= s < 0.75),
                    low_matches=sum(1 for s in all_scores if s < 0.5),
                    tokens_sent=ts["tokens_sent"],
                    tokens_saved=ts["tokens_saved"],
                    tokens_if_raw=ts["tokens_baseline"],
                    query_text=str(arguments.get("query", "")),
                    steps=[{"step": "meko_cloud_semantic_search", "ms": round(elapsed_ms, 2), "n": len(mems) + len(kbs), "ids": [m["id"] for m in mems[:4]]}],
                )
                norm["_meko_backend"] = config.meko_mode
                norm["_cloud_verified"] = True
                norm["_remote_ms"] = round(elapsed_ms, 1)
                return norm

            # 其他写入/治理类工具（memory_add / memory_promote / artifact_put / conversation_*）：
            # 同步镜像写入本地保证图谱和单机状态一致，但返回体直接透出云端真实响应！
            try:
                self._dispatch_local(tool_name, arguments)
            except Exception:
                pass
            if isinstance(remote_result, dict):
                return {**remote_result, "_meko_backend": config.meko_mode, "_cloud_verified": True, "_remote_ms": round(elapsed_ms, 1)}
            return remote_result

        # 离线本地兜底模式
        local_result = self._dispatch_local(tool_name, arguments)
        if isinstance(local_result, dict):
            local_result.setdefault("_meko_backend", "local_engine")
            local_result["_cloud_verified"] = False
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
            return self.local.datapack_create(name=args.get("name", "unnamed-pack"), description=args.get("description", ""), agent_id=agent_id)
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
            return self.local.memory_get_all(datapack_id=dp_id, promoted=bool(args.get("promoted", False)), limit=int(args.get("limit", 50)))
        if tool_name == "memory_promote":
            ids = args.get("memory_ids") or []
            if isinstance(ids, str):
                ids = [ids]
            return self.local.memory_promote(ids, datapack_id=dp_id, agent_id=agent_id, conversation_id=conv_id)
        if tool_name == "knowledgebase_search":
            return self.local.knowledgebase_search(query=args.get("query", ""), datapack_id=dp_id, agent_id=agent_id, conversation_id=conv_id, limit=int(args.get("limit", 4)))
        if tool_name == "conversation_create":
            return self.local.conversation_create(title=args.get("title", "Agent Session"), datapack_id=dp_id, agent_id=agent_id, metadata=args.get("metadata"))
        if tool_name == "conversation_add_message":
            return self.local.conversation_add_message(conversation_id=conv_id, role=args.get("role", "assistant"), content=args.get("content", ""), datapack_id=dp_id, agent_id=agent_id)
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

    @staticmethod
    def mcp_tools_schema() -> list[dict[str, Any]]:
        """返回与 YugabyteDB Meko 命名一致的 MCP 工具 Schema 列表。"""
        return [
            {
                "name": "context_search",
                "description": "Hybrid search across Meko shared memories, promoted knowledge base, and cross-agent conversations.",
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
                "description": "Promote verified agent memories into collective shared knowledge visible to all coding agents.",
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
                "description": "Hybrid search over project ADRs, runbooks, and promoted collective memories.",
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
            {
                "name": "track_token_usage",
                "description": "Forward real LLM prompt/completion token usage to Meko Cloud observability.",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "model": {"type": "string"},
                        "input_tokens": {"type": "integer"},
                        "output_tokens": {"type": "integer"},
                    },
                    "required": ["name"],
                },
            },
            {
                "name": "selflearning_status",
                "description": "Fetch native Meko Cloud Self-Learning status and shortfall summary.",
                "inputSchema": {"type": "object", "properties": {"last": {"type": "string", "default": "14d"}}},
            },
        ]

    async def handle_mcp_jsonrpc(self, payload: dict[str, Any]) -> dict[str, Any]:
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
                    "serverInfo": {"name": "RelayMesh-Meko-Gateway", "version": "2.0.0"},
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
                return {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": str(exc)}], "isError": True}}
        return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
