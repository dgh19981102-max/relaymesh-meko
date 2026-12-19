# -*- coding: utf-8 -*-
"""
RelayMesh FastAPI 主服务：
- 托管高颜值交互式工程工作台（static/index.html）
- 提供完整治理 REST API（Overview、Multi-Agent Handoff、Context Gaps Teach、2-Min Decision Trace、A/B Benchmark、Datapack Explorer、MCP Config Generator、Meko Cloud/SCNet 热切换）
- 在 /mcp 上对外暴露 100% 标准 Streamable HTTP MCP 服务端，可供 Claude Code / Cursor / Codex 直接连接
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from app.benchmark import run_ab_benchmark
from app.config import BASE_DIR, config
from app.local_meko import LocalMekoEngine
from app.meko_gateway import MekoGateway
from app.orchestrator import SCENARIOS, run_handoff_scenario
from app.pr_guard import SAMPLE_BUGGY_PRS, review_pr_with_meko
from app.seed_data import seed_if_empty

engine = LocalMekoEngine(config.db_path)
DEFAULT_DATAPACK_ID = seed_if_empty(engine)
gateway = MekoGateway(engine)

app = FastAPI(
    title="RelayMesh — Meko Cross-Agent Memory & Governance Studio",
    version="1.0.0",
    description="Universal shared memory, 2-minute decision trace, context-gap self-healing, and token-efficiency benchmark studio built on YugabyteDB Meko.",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
app.mount("/static", StaticFiles(directory=str(BASE_DIR / "static")), name="static")


# ------------------------------------------------------------------
# Pydantic 请求体模型
# ------------------------------------------------------------------
class SettingsUpdate(BaseModel):
    meko_mode: str = Field(default="local_engine", pattern="^(local_engine|meko_local|meko_cloud)$")
    meko_mcp_url: str = "https://mcp.mekodata.ai/mcp"
    meko_api_key: str = ""
    meko_datapack_id: str = ""
    llm_base_url: str = "https://api.scnet.ai/api/llm/v1"
    llm_api_key: str = ""
    llm_model: str = "gemini-4-neon"


class MemoryCreateReq(BaseModel):
    datapack_id: str = ""
    agent_id: str = "claude-code"
    content: str
    category: str = "architecture"
    severity: str = "high"
    promote: bool = False


class SearchReq(BaseModel):
    datapack_id: str = ""
    agent_id: str = "cursor-agent"
    query: str
    limit: int = 4


class PromoteReq(BaseModel):
    datapack_id: str = ""
    memory_ids: list[str]
    agent_id: str = "meko_web_ui"


class TeachGapReq(BaseModel):
    teaching_text: str
    promote: bool = True


class RunScenarioReq(BaseModel):
    scenario_id: str
    datapack_id: str = ""
    use_live_llm: bool = False


class DocUploadReq(BaseModel):
    datapack_id: str = ""
    filename: str
    content: str


class DatapackCreateReq(BaseModel):
    name: str
    description: str = ""
    agent_id: str = "meko_web_ui"


class PRGuardReq(BaseModel):
    datapack_id: str = ""
    filename: str = "services/checkout/ledger.py"
    author_agent: str = "cursor-agent"
    diff: str
    use_live_llm: bool = True


class BenchmarkRunReq(BaseModel):
    datapack_id: str = ""
    run_live_llm_ab: bool = False


class SelfLearningVerifyReq(BaseModel):
    log_id: str = ""
    test_prompt_id: str = ""


class ConflictCheckReq(BaseModel):
    datapack_id: str = ""
    candidate_text: str


class SupersedeReq(BaseModel):
    datapack_id: str = ""
    old_memory_id: str
    new_text: str
    agent_id: str = "gemini-reviewer"
    promote_new: bool = True


# ------------------------------------------------------------------
# 静态前端入口 & 健康检查
# ------------------------------------------------------------------
@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    html_path = BASE_DIR / "static" / "index.html"
    return FileResponse(html_path)


@app.get("/pitch", include_in_schema=False)
async def pitch_deck() -> FileResponse:
    """可直接在浏览器全屏演示或 Ctrl+P 导出为 PDF 的 6 页路演幻灯片。"""
    return FileResponse(BASE_DIR / "static" / "pitch.html")


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    return {"status": "ok", "service": "relaymesh", "meko_mode": config.meko_mode}


# ------------------------------------------------------------------
# 原生 Streamable HTTP MCP 服务端点 (/mcp)
# ------------------------------------------------------------------
@app.post("/mcp")
async def mcp_endpoint(request: Request) -> JSONResponse:
    """标准 Meko-Compatible Streamable HTTP MCP 端点（可直接接入 Claude Code / Cursor / Codex）。"""
    body = await request.json()
    if isinstance(body, list):
        replies = [await gateway.handle_mcp_jsonrpc(item) for item in body if isinstance(item, dict)]
        return JSONResponse(replies)
    reply = await gateway.handle_mcp_jsonrpc(body)
    return JSONResponse(reply)


# ------------------------------------------------------------------
# 概览、配置与连接测试
# ------------------------------------------------------------------
@app.get("/api/overview")
async def api_overview(datapack_id: str = "") -> dict[str, Any]:
    dp_id = datapack_id or engine.get_default_datapack_id()
    return {
        "config": config.public_view(),
        "datapacks": engine.datapack_list(limit=30),
        "active_datapack": engine.datapack_describe(dp_id),
        "metrics": engine.datapack_metrics(dp_id),
        "scenarios": [
            {
                "id": s["id"],
                "title": s["title"],
                "subtitle": s["subtitle"],
                "step_count": len(s["steps"]),
                "agents": [st["agent_id"] for st in s["steps"]],
            }
            for s in SCENARIOS.values()
        ],
    }


@app.post("/api/datapack/create")
async def api_datapack_create(req: DatapackCreateReq) -> dict[str, Any]:
    try:
        res = await gateway.call_tool(
            "datapack_create",
            {"name": req.name.strip(), "description": req.description.strip(), "agent_id": req.agent_id},
        )
        return {"created": res, "datapacks": engine.datapack_list(limit=30)}
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/api/demo/reset")
async def api_demo_reset() -> dict[str, Any]:
    """一键恢复干净的初始种子 Datapack，方便录屏重拍或评委重新体验完整闭环。"""
    engine.reset_all_data()
    gateway._wire_log.clear()
    dp_id = seed_if_empty(engine)
    return {"status": "reset", "datapack_id": dp_id, "datapack": engine.datapack_describe(dp_id)}


@app.post("/api/settings")
async def api_update_settings(req: SettingsUpdate) -> dict[str, Any]:
    config.meko_mode = req.meko_mode
    config.meko_mcp_url = req.meko_mcp_url.strip() or "https://mcp.mekodata.ai/mcp"
    if req.meko_api_key.strip():
        config.meko_api_key = req.meko_api_key.strip()
    if req.meko_datapack_id.strip():
        config.meko_datapack_id = req.meko_datapack_id.strip()
    config.llm_base_url = req.llm_base_url.strip() or "https://api.scnet.ai/api/llm/v1"
    if req.llm_api_key.strip():
        config.llm_api_key = req.llm_api_key.strip()
    config.llm_model = req.llm_model.strip() or "gemini-4-neon"
    conn = await gateway.test_connection()
    return {"config": config.public_view(), "connection": conn}


@app.get("/api/meko/test")
async def api_test_meko() -> dict[str, Any]:
    return await gateway.test_connection()


@app.get("/api/meko/selflearning")
async def api_meko_selflearning() -> dict[str, Any]:
    """原生调用官方 Meko Cloud 的 selflearning_status 与 selflearning_query_log。"""
    return await gateway.fetch_cloud_selflearning()


@app.post("/api/meko/selflearning/verify")
async def api_meko_selflearning_verify(req: SelfLearningVerifyReq) -> dict[str, Any]:
    """原生调用官方 Meko Cloud 的 selflearning_verify 闭环验证知识缺口修复。"""
    if not req.log_id and not req.test_prompt_id:
        raise HTTPException(status_code=400, detail="Either log_id or test_prompt_id is required")
    return await gateway.call_tool(
        "selflearning_verify",
        {"log_id": req.log_id, "test_prompt_id": req.test_prompt_id},
    )


@app.post("/api/meko/sync-to-cloud")
async def api_sync_to_cloud(datapack_id: str = "", include_kb: bool = True) -> dict[str, Any]:
    """将当前本地 Datapack 的活跃记忆与 ADR 知识库切片一键同步并晋升至官方 Meko Cloud。"""
    remote = gateway._get_remote()
    if remote is None:
        raise HTTPException(
            status_code=400,
            detail="Switch Meko Backend Mode to 'Meko Cloud Live' or 'Local Meko Binary' with a valid API key first.",
        )
    dp_id = datapack_id or engine.get_default_datapack_id()
    conv_id = await gateway._ensure_cloud_conversation(remote, agent_id="relaymesh-sync")

    # 如尚未指定云端 datapack_id，自动查找或创建一个专属云端 Datapack
    if not config.meko_datapack_id:
        try:
            dps = await remote.call_tool("datapack_list", {"conversation_id": conv_id, "limit": 20})
            if isinstance(dps, list) and dps:
                chosen = next((d for d in dps if "relaymesh" in str(d.get("datapack_name", "")).lower()), dps[0])
                config.meko_datapack_id = str(chosen.get("datapack_id", ""))
            else:
                created = await remote.call_tool(
                    "datapack_create",
                    {
                        "name": "relaymesh-acme-platform",
                        "description": "Shared memory across Claude Code, Cursor, Gemini Reviewer, and Codex CLI.",
                        "conversation_id": conv_id,
                    },
                )
                if isinstance(created, dict) and created.get("datapack_id"):
                    config.meko_datapack_id = str(created["datapack_id"])
        except Exception:
            pass

    mems = engine.memory_get_all(datapack_id=dp_id, limit=50)["memories"]
    synced = 0
    promoted = 0
    kb_synced = 0
    errors: list[str] = []

    async def _push_and_promote(text: str, agent_id: str, meta: dict[str, Any], do_promote: bool) -> bool:
        nonlocal synced, promoted
        args = await gateway._adapt_args_for_cloud(
            remote,
            "memory_add",
            {"text": text, "agent_id": agent_id, "metadata": meta},
        )
        res = await remote.call_tool("memory_add", args)
        if isinstance(res, dict) and res.get("error"):
            errors.append(f"{res.get('error')}: {res.get('detail', '')}")
            return False
        synced += 1
        if do_promote and isinstance(res, dict):
            mid = (res.get("results") or [{}])[0].get("id")
            if mid:
                p_args = await gateway._adapt_args_for_cloud(
                    remote,
                    "memory_promote",
                    {"memory_ids": [mid], "agent_id": agent_id},
                )
                p_res = await remote.call_tool("memory_promote", p_args)
                if not (isinstance(p_res, dict) and p_res.get("error")):
                    promoted += 1
        return True

    for m in mems:
        if (m.get("metadata") or {}).get("status") == "superseded":
            continue
        try:
            await _push_and_promote(m["data"], m["agent_id"], m.get("metadata") or {}, bool(m.get("promoted")))
        except Exception as exc:
            errors.append(str(exc)[:180])

    if include_kb:
        # 通过 Meko Cloud 官方 knowledgebase_upload_document (S3 Presigned POST) 直接上传完整 ADR 文档到云端共享知识库
        kb_by_file: dict[str, list[str]] = {}
        for ch in engine.list_kb_chunks(dp_id):
            fn = ch.get("filename", "ADR.md")
            if fn.startswith("promoted:"):
                continue
            kb_by_file.setdefault(fn, []).append(ch.get("chunk_text", ""))
        for fn, parts in kb_by_file.items():
            full_bytes = "\n\n".join(parts).encode("utf-8")
            try:
                up_res = await gateway.upload_document_to_cloud_kb(fn, full_bytes)
                if up_res.get("uploaded"):
                    kb_synced += 1
                else:
                    errors.append(f"KB upload {fn}: {up_res.get('reason', 'failed')}")
            except Exception as exc:
                errors.append(str(exc)[:180])

    return {
        "cloud_datapack_id": config.meko_datapack_id,
        "cloud_conversation_id": conv_id,
        "synced_memories": synced,
        "promoted_memories": promoted,
        "kb_docs_synced": kb_synced,
        "errors": errors[:5],
    }


# ------------------------------------------------------------------
# 多 Agent 共享记忆实时演练 (Handoff Studio)
# ------------------------------------------------------------------
@app.post("/api/handoff/run")
async def api_run_handoff(req: RunScenarioReq) -> dict[str, Any]:
    try:
        return await run_handoff_scenario(
            gateway,
            req.scenario_id,
            datapack_id=req.datapack_id,
            use_live_llm=req.use_live_llm,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


# ------------------------------------------------------------------
# Datapack / Memory / Knowledge Base / Artifacts 浏览与操作
# ------------------------------------------------------------------
@app.get("/api/datapack/explore")
async def api_explore(datapack_id: str = "") -> dict[str, Any]:
    dp_id = datapack_id or engine.get_default_datapack_id()
    return {
        "datapack": engine.datapack_describe(dp_id),
        "memories": engine.memory_get_all(datapack_id=dp_id, limit=80)["memories"],
        "kb_chunks": engine.list_kb_chunks(dp_id),
        "conversations": engine.conversation_list(dp_id, limit=30)["conversations"],
        "artifacts": engine.artifact_list(dp_id),
    }


@app.post("/api/memory/add")
async def api_memory_add(req: MemoryCreateReq) -> dict[str, Any]:
    dp_id = req.datapack_id or engine.get_default_datapack_id()
    conflicts = engine.detect_memory_conflicts(req.content, datapack_id=dp_id)
    res = await gateway.call_tool(
        "memory_add",
        {
            "messages": req.content,
            "datapack_id": dp_id,
            "agent_id": req.agent_id,
            "metadata": {"category": req.category, "severity": req.severity, "status": "active"},
        },
    )
    mem_id = (res.get("results") or [{}])[0].get("id")
    promoted = False
    if req.promote and mem_id:
        await gateway.call_tool("memory_promote", {"memory_ids": [mem_id], "datapack_id": dp_id, "agent_id": req.agent_id})
        promoted = True
    return {"added": res, "promoted": promoted, "conflicts_detected": conflicts}


@app.post("/api/memory/conflicts")
async def api_memory_conflicts(req: ConflictCheckReq) -> dict[str, Any]:
    dp_id = req.datapack_id or engine.get_default_datapack_id()
    return {"conflicts": engine.detect_memory_conflicts(req.candidate_text, datapack_id=dp_id)}


@app.post("/api/memory/supersede")
async def api_memory_supersede(req: SupersedeReq) -> dict[str, Any]:
    dp_id = req.datapack_id or engine.get_default_datapack_id()
    res = engine.supersede_memory(
        req.old_memory_id,
        req.new_text,
        datapack_id=dp_id,
        agent_id=req.agent_id,
        promote_new=req.promote_new,
    )
    if "error" in res:
        raise HTTPException(status_code=404, detail=res["detail"])
    return res


@app.get("/api/pr-guard/samples")
async def api_pr_guard_samples() -> dict[str, Any]:
    return {"samples": list(SAMPLE_BUGGY_PRS.values())}


@app.post("/api/pr-guard/review")
async def api_pr_guard_review(req: PRGuardReq) -> dict[str, Any]:
    if not req.diff.strip():
        raise HTTPException(status_code=400, detail="PR diff cannot be empty")
    return await review_pr_with_meko(
        gateway,
        req.diff,
        filename=req.filename,
        author_agent=req.author_agent,
        datapack_id=req.datapack_id,
        use_live_llm=req.use_live_llm,
    )


@app.get("/api/mcp/wire")
async def api_mcp_wire(limit: int = 25) -> dict[str, Any]:
    return {"frames": gateway.get_wire_log(limit=limit)}


@app.post("/api/memory/promote")
async def api_memory_promote(req: PromoteReq) -> dict[str, Any]:
    dp_id = req.datapack_id or engine.get_default_datapack_id()
    return await gateway.call_tool(
        "memory_promote",
        {"memory_ids": req.memory_ids, "datapack_id": dp_id, "agent_id": req.agent_id},
    )


@app.post("/api/kb/upload")
async def api_kb_upload(req: DocUploadReq) -> dict[str, Any]:
    dp_id = req.datapack_id or engine.get_default_datapack_id()
    if not req.filename.strip() or not req.content.strip():
        raise HTTPException(status_code=400, detail="filename and content are required")
    return engine.kb_add_document(req.filename.strip(), req.content.strip(), datapack_id=dp_id, metadata={"source": "ui-upload"})


@app.post("/api/kb/upload-file")
async def api_kb_upload_file(file: UploadFile = File(...), datapack_id: str = Form("")) -> dict[str, Any]:
    """接收真实本地文件（.md/.txt/.py/.sql/.json/.yaml）自动切块写入 Meko Knowledge Base。"""
    dp_id = datapack_id or engine.get_default_datapack_id()
    raw = await file.read()
    if not raw or len(raw) > 2 * 1024 * 1024:
        raise HTTPException(status_code=400, detail="File must be non-empty and under 2 MB")
    text = raw.decode("utf-8", errors="replace")
    local_res = engine.kb_add_document(
        file.filename or "uploaded_doc.md",
        text,
        datapack_id=dp_id,
        metadata={"source": "file-upload", "size_bytes": len(raw)},
    )
    if config.meko_mode != "local_engine":
        try:
            local_res["cloud_kb_upload"] = await gateway.upload_document_to_cloud_kb(file.filename or "uploaded_doc.md", raw)
        except Exception as exc:
            local_res["cloud_kb_upload"] = {"uploaded": False, "error": str(exc)[:160]}
    return local_res


@app.post("/api/context/search")
async def api_context_search(req: SearchReq) -> dict[str, Any]:
    dp_id = req.datapack_id or engine.get_default_datapack_id()
    return await gateway.call_tool(
        "context_search",
        {
            "query": req.query,
            "datapack_id": dp_id,
            "agent_id": req.agent_id,
            "conversation_id": "interactive-search",
            "limit": req.limit,
        },
    )


# ------------------------------------------------------------------
# Context Gaps 自愈闭环 & 2 分钟 Decision Trace 审计
# ------------------------------------------------------------------
@app.get("/api/gaps")
async def api_gaps(datapack_id: str = "") -> dict[str, Any]:
    dp_id = datapack_id or engine.get_default_datapack_id()
    return {"datapack_id": dp_id, "gaps": engine.list_gaps(dp_id)}


@app.post("/api/gaps/{gap_id}/teach")
async def api_teach_gap(gap_id: str, req: TeachGapReq) -> dict[str, Any]:
    if not req.teaching_text.strip():
        raise HTTPException(status_code=400, detail="teaching_text is required")
    res = engine.teach_gap(gap_id, req.teaching_text.strip(), promote=req.promote)
    if "error" in res:
        raise HTTPException(status_code=404, detail=res["detail"])
    return res


@app.get("/api/traces")
async def api_traces(datapack_id: str = "", limit: int = 80) -> dict[str, Any]:
    dp_id = datapack_id or engine.get_default_datapack_id()
    return {"datapack_id": dp_id, "traces": engine.list_call_log(dp_id, limit=limit)}


@app.get("/api/graph")
async def api_graph(datapack_id: str = "") -> dict[str, Any]:
    """返回集体记忆神经网络图谱所需的真实节点（Agents / Memories / Gaps / Artifacts）与连接边。"""
    dp_id = datapack_id or engine.get_default_datapack_id()
    mems = engine.memory_get_all(datapack_id=dp_id, limit=18)["memories"]
    gaps = engine.list_gaps(dp_id)[:8]
    arts = engine.artifact_list(dp_id)[:6]
    traces = engine.list_call_log(dp_id, limit=40)

    # 统计每个 Agent 的读/写/节省指标
    agent_stats: dict[str, dict[str, Any]] = {
        "claude-code": {"id": "claude-code", "label": "Claude Code", "role": "Architect", "color": "#f59e0b", "writes": 0, "reads": 0, "tokens_saved": 0},
        "cursor-agent": {"id": "cursor-agent", "label": "Cursor Agent", "role": "Implementer", "color": "#22d3ee", "writes": 0, "reads": 0, "tokens_saved": 0},
        "gemini-reviewer": {"id": "gemini-reviewer", "label": "Gemini Reviewer", "role": "Security Audit", "color": "#a78bfa", "writes": 0, "reads": 0, "tokens_saved": 0},
        "codex-cli": {"id": "codex-cli", "label": "Codex CLI", "role": "Test Engineer", "color": "#10b981", "writes": 0, "reads": 0, "tokens_saved": 0},
    }
    for m in mems:
        if m["agent_id"] in agent_stats:
            agent_stats[m["agent_id"]]["writes"] += 1
    for t in traces:
        if t["agent_id"] in agent_stats:
            if t["tool"] in ("context_search", "memory_search", "knowledgebase_search"):
                agent_stats[t["agent_id"]]["reads"] += 1
                agent_stats[t["agent_id"]]["tokens_saved"] += int(t.get("tokens_saved") or 0)

    return {
        "datapack": engine.datapack_describe(dp_id),
        "agents": list(agent_stats.values()),
        "memories": mems[:10],
        "gaps": gaps,
        "artifacts": arts,
    }


# ------------------------------------------------------------------
# 12 题 A/B 省 Token 与可选真 LLM 合规基准实验室
# ------------------------------------------------------------------
@app.post("/api/benchmark/run")
async def api_benchmark_run(
    datapack_id: str = "",
    run_live_llm_ab: bool = False,
    req: BenchmarkRunReq | None = None,
) -> dict[str, Any]:
    dp_id = (req.datapack_id if req and req.datapack_id else datapack_id) or engine.get_default_datapack_id()
    live_ab = bool((req.run_live_llm_ab if req else False) or run_live_llm_ab)
    return await run_ab_benchmark(gateway, dp_id, run_live_llm_ab=live_ab)


# ------------------------------------------------------------------
# 一键生成跨 Coding Agent 的 Meko MCP 配置文件
# ------------------------------------------------------------------
@app.get("/api/integrations/snippets")
async def api_integration_snippets() -> dict[str, Any]:
    endpoint = (
        config.meko_mcp_url
        if config.meko_mode != "local_engine"
        else f"http://{config.host}:{config.port}/mcp"
    )
    dp = engine.datapack_describe()
    return {
        "endpoint": endpoint,
        "claude_code_cli": f"claude mcp add --transport http meko {endpoint}",
        "cursor_mcp_json": {
            "mcpServers": {
                "meko": {
                    "url": endpoint,
                    "headers": {
                        "Authorization": "Bearer ${MEKO_API_KEY}",
                        "User-Agent": "RelayMesh-Cursor/1.0",
                    },
                }
            }
        },
        "codex_toml": (
            "[mcp_servers.meko]\n"
            f'url = "{endpoint}"\n'
            'bearer_token_env_var = "MEKO_API_KEY"\n'
        ),
        "meko_md": (
            f"# Meko Datapack — {dp.get('datapack_name', 'acme-distributed-platform')}\n\n"
            "Search this Meko datapack via `context_search` BEFORE reading repository files or editing code.\n"
            "After fixing any production bug or discovering an invariant, save it with `memory_add` and promote verified team rules with `memory_promote`.\n\n"
            "| Datapack | ID | Purpose |\n"
            "|---|---|---|\n"
            f"| `{dp.get('datapack_name')}` | `{dp.get('datapack_id')}` | Shared memory, ADRs, decision traces & handoff artifacts across Claude Code, Cursor, Gemini, and Codex |\n"
        ),
    }
