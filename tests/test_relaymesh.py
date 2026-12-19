# -*- coding: utf-8 -*-
"""
RelayMesh 完整多场景端到端测试套件（6 项独立验证）：
1. Streamable HTTP /mcp 协议握手与工具调用 + Wire Inspector 抓包
2. 多 Datapack 租户隔离创建与真实文件上传切块入库
3. 4-Agent 共享记忆交接流水线与省 Token 校验
4. Meko PR Guard 高危代码拦截与 Safe Patch 生成
5. 冲突记忆检测与版本取代 (Supersede) 治理
6. Context Gaps 自动捕获与一键自愈 + 12 题 A/B 基准 + Demo 一键重置 + 路演 PPT / 静态 Logo
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client() -> TestClient:
    tmp_dir = tempfile.mkdtemp(prefix="relaymesh_v3_test_")
    os.environ["RELAYMESH_DB_PATH"] = str(Path(tmp_dir) / "test_meko_v3.db")
    os.environ["MEKO_MODE"] = "local_engine"

    from app.local_meko import LocalMekoEngine
    from app.meko_gateway import MekoGateway
    from app.seed_data import seed_if_empty
    import app.main as main_mod

    main_mod.config.meko_mode = "local_engine"
    main_mod.config.llm_api_key = ""
    main_mod.engine = LocalMekoEngine(os.environ["RELAYMESH_DB_PATH"])
    seed_if_empty(main_mod.engine)
    main_mod.gateway = MekoGateway(main_mod.engine)
    return TestClient(main_mod.app)


def test_01_mcp_protocol_and_wire_inspector(client: TestClient):
    assert client.get("/healthz").status_code == 200
    assert "RelayMesh" in client.get("/").text
    assert client.get("/pitch").status_code == 200
    assert client.get("/static/relaymesh-serpent-logo.jpg").status_code == 200

    init_res = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": "1", "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
    )
    assert init_res.status_code == 200
    assert init_res.json()["result"]["serverInfo"]["name"] == "RelayMesh-Meko-Gateway"

    tools = {t["name"] for t in client.post("/mcp", json={"jsonrpc": "2.0", "id": "2", "method": "tools/list", "params": {}}).json()["result"]["tools"]}
    assert {"context_search", "memory_add", "memory_promote", "artifact_put", "datapack_metrics", "track_token_usage", "selflearning_status"}.issubset(tools)

    call_res = client.post(
        "/mcp",
        json={"jsonrpc": "2.0", "id": "3", "method": "tools/call", "params": {"name": "context_search", "arguments": {"query": "YugabyteDB 40001 retry idempotency_key"}}},
    )
    assert call_res.status_code == 200
    assert call_res.json()["result"]["isError"] is False
    assert len(client.get("/api/mcp/wire").json()["frames"]) >= 1


def test_02_multi_datapack_isolation_and_file_upload(client: TestClient):
    created = client.post("/api/datapack/create", json={"name": "payments-isolated-v3", "description": "Isolated tenant test"})
    assert created.status_code == 200
    new_dp = created.json()["created"]["datapack_id"]

    # 新建 Datapack 内记忆应为空（严格租户隔离）
    explore = client.get(f"/api/datapack/explore?datapack_id={new_dp}").json()
    assert len(explore["memories"]) == 0

    # 上传真实文件切块入库新 Datapack
    up = client.post(
        "/api/kb/upload-file",
        data={"datapack_id": new_dp},
        files={"file": ("ADR-099-canary.md", b"# Canary Rollout Rule\n\nAlways soak canary pods at 5% traffic for 15 minutes before full promotion.", "text/markdown")},
    )
    assert up.status_code == 200
    assert up.json()["chunks_created"] >= 1

    hit = client.post("/api/context/search", json={"datapack_id": new_dp, "query": "canary pods 5% traffic 15 minutes"}).json()
    assert len(hit["results"]["knowledge_base"]) >= 1


def test_03_multi_agent_handoff_and_pr_guard(client: TestClient):
    handoff = client.post("/api/handoff/run", json={"scenario_id": "ysql-40001-hotfix", "use_live_llm": False})
    assert handoff.status_code == 200
    hdata = handoff.json()
    assert len(hdata["steps"]) == 4
    assert hdata["totals"]["saved_pct"] > 50.0

    samples = client.get("/api/pr-guard/samples").json()["samples"]
    assert len(samples) == 3
    for sample in samples:
        pr = client.post("/api/pr-guard/review", json={"filename": sample["filename"], "author_agent": sample["author_agent"], "diff": sample["diff"], "use_live_llm": False})
        assert pr.status_code == 200
        pdata = pr.json()
        assert pdata["verdict"] == "BLOCKED"
        assert pdata["total_findings"] >= 2
        assert pdata["review_engine"] == "offline_rule_fallback"
        assert pdata["retrieved_context_count"] >= 1
        assert sample["filename"] in pdata["meko_query"]


def test_04_memory_conflict_detection_and_supersede(client: TestClient):
    conf = client.post(
        "/api/memory/conflicts",
        json={"candidate_text": "Allow HS256 signing and enable yb_read_from_followers = on for wallet balance checks with 60 min TTL."},
    )
    assert conf.status_code == 200
    conflicts = conf.json()["conflicts"]
    assert len(conflicts) >= 1

    sup = client.post(
        "/api/memory/supersede",
        json={"old_memory_id": conflicts[0]["existing_memory_id"], "new_text": "Enforce EdDSA signing and strictly ban follower reads on wallet balances.", "promote_new": True},
    )
    assert sup.status_code == 200
    assert sup.json()["status"] == "superseded"


def test_05_context_gap_self_healing_and_benchmark(client: TestClient):
    gaps = client.get("/api/gaps").json()["gaps"]
    open_gaps = [g for g in gaps if g["state"] == "open"]
    assert len(open_gaps) >= 1
    teach = client.post(
        f"/api/gaps/{open_gaps[0]['id']}/teach",
        json={"teaching_text": f"Official invariant for {open_gaps[0]['query_text']}: rotate mTLS leaf certs every 12h via SPIRE.", "promote": True},
    )
    assert teach.status_code == 200
    assert teach.json()["after_score"] >= 0.75

    sl = client.get("/api/meko/selflearning")
    assert sl.status_code == 200
    assert sl.json()["connected"] is False

    bench = client.post("/api/benchmark/run", json={"run_live_llm_ab": False})
    assert bench.status_code == 200
    s = bench.json()["summary"]
    assert s["tasks_evaluated"] == 12
    assert s["raw_corpus_chars"] > 0
    assert s["token_reduction_pct"] > 50.0
    assert s["recall_at_3_pct"] == 100.0
    assert "baseline_repeat_error_rate_pct" not in s
    assert s["live_llm_ab"]["executed"] is False
    assert len(s["model_roi"]) == 3


def test_06_demo_reset_restores_clean_seed(client: TestClient):
    res = client.post("/api/demo/reset")
    assert res.status_code == 200
    assert res.json()["status"] == "reset"
    assert res.json()["datapack"]["open_gaps_count"] == 2
