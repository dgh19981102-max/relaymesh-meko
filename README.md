<p align="center">
  <img src="static/relaymesh-serpent-logo.jpg" width="180" alt="RelayMesh Ouroboros Cyber-Python Emblem" style="border-radius:50%;" />
</p>

# RelayMesh — Cross-Agent Shared Memory, Governance & Token-Efficiency Studio for YugabyteDB Meko

[![Meko Context](https://raw.githubusercontent.com/yugabyte/meko/main/assets/badges/meko-context.svg)](https://mekodata.ai)

> **ContextCon: Remember Everything (HackerEarth × YugabyteDB)**  
> **Primary Theme**: *#1 One Memory, Every Coding Agent*  
> **Bonus Coverage**: *#7 Show Your Work (2-Minute Decision Trace)* & *#8 Do More with Fewer Tokens*  
> **Team**: Petter AI Studio

---

## 1. The Problem: Multi-Agent Amnesia, Token Bloat & Black-Box Decisions

Modern engineering teams run heterogeneous AI coding agents side by side — **Claude Code** for architecture, **Cursor** for implementation, **Gemini** for security review, and **Codex CLI** for test automation. Without a governed shared context layer:

1. **Cross-Agent Amnesia**: A production root cause fixed by Claude Code (e.g., YugabyteDB `SQLSTATE 40001` missing `idempotency_key`) is unknown to Cursor in the next session, causing repeated outages.
2. **Naive Context Stuffing**: Stuffing full ADR corpora and chat history into every prompt burns excess input tokens while diluting attention on critical invariants.
3. **Opaque Decisions**: When an agent violates an org-specific policy, engineers cannot audit which memory or stale doc it relied on in under 2 minutes.

---

## 2. Deep Native Use of YugabyteDB Meko (MCP v3.2.4)

RelayMesh integrates directly with **YugabyteDB Meko's native Streamable HTTP MCP protocol (`/mcp`)** and governance primitives — returning and rendering real Meko Cloud responses directly (zero local-mock masking when connected):

```mermaid
flowchart LR
    C["Claude Code (Architect)"] -->|/mcp| M["RelayMesh Meko Gateway\n(Meko Cloud v3.2.4 / Local Fallback)"]
    U["Cursor Agent (Implementer)"] -->|/mcp| M
    G["Gemini Reviewer (Security)"] -->|/mcp| M
    X["Codex CLI (Test Engineer)"] -->|/mcp| M
    M --> KB["Meko Cloud KB & S3 Upload\n(knowledgebase_upload_document + memory_promote)"]
    M --> SL["Meko Native Self-Learning\n(selflearning_status · query_log · verify)"]
    M --> TK["Real Token Telemetry\n(track_token_usage + context_search savings)"]
    M --> PR["Memory-Driven PR Guard\n(context_search -> Live LLM Review -> Safe Patch)"]
```

### Core Capabilities Implemented (V2 Hardened & Cloud-Verified)
* **True Cloud-First Meko Gateway (`app/meko_gateway.py`)**:
  * **Meko Cloud Live (`https://mcp.mekodata.ai/mcp`)**: Connects natively via Streamable HTTP MCP (`Meko MCP v3.2.4`, 49 tools discovered). Directly consumes and renders live cloud `context_search` semantic hits & `token_savings`, ingests ADR documents via official **`knowledgebase_upload_document` (S3 Presigned POST `HTTP 204`)**, forwards real LLM usage via **`track_token_usage`**, and pulls native **`selflearning_status` / `selflearning_query_log` / `selflearning_verify`** telemetry.
  * **Zero-Config Local Fallback Engine (`app/local_meko.py`)**: Ships an embedded SQLite **FTS5 + deterministic feature-hashing** fallback (explicitly labeled as local fallback; neural semantic vectors run on Meko Cloud) so judges can test every workflow offline in under 10 seconds.
* **🛡 Memory-Driven PR Guard (`app/pr_guard.py` + `relaymesh_cli.py`)**:
  * **Step 1**: Extracts dynamic code symbols from the PR diff and queries Meko `context_search` first.
  * **Step 2**: Feeds the PR diff + retrieved Meko team memories/ADRs into a live LLM (`review_engine: meko_memory_llm`) for structured JSON violation detection + Safe Patch generation, logging real token usage via `track_token_usage`.
  * **Step 3**: Explicitly falls back to `offline_rule_fallback` only when no LLM API key is configured.
* **⚡ Live Split-Screen Battle & Interactive Collective Memory Brain**: Runs a genuine **cold-start No-Meko LLM baseline** side-by-side against a 4-agent Meko-backed handoff (`Claude Code → Cursor → Gemini Reviewer → Codex`), plus an interactive SVG neural memory graph for healing pulsing Context Gaps live.
* **⚔️ Policy Conflict Detection & Version Supersede**: Detects polarity contradictions and threshold drift before polluting collective memory, cleanly superseding outdated KB chunks.
* **🔍 2-Min Decision Trace + 📡 Live MCP Wire Inspector & Playground**: Full `call_log` waterfall, raw JSON-RPC 2.0 wire frames, and interactive `/mcp` testing.

---

## 3. Quick Start (Runs in < 10 Seconds)

```bash
# 1. Create virtualenv & install lightweight dependencies
python -m venv .venv
# Windows: .venv\Scripts\activate  |  macOS/Linux: source .venv/bin/activate
pip install -r requirements.txt

# 2. Launch RelayMesh Studio (Web UI + Native /mcp endpoint)
python run.py
```

Open **http://127.0.0.1:8765** in your browser.

### Connecting to Live Meko Cloud + Live LLM (Optional)
1. Click **⚙ Connect Meko / LLM** in the top-right header (or copy `.env.example` to `.env`).
2. Select **Meko Cloud Live**, paste your Meko API key from [cloud.mekodata.ai](https://cloud.mekodata.ai/), click **Save & Test Handshake**, and optionally click **☁ Push Local → Meko Cloud** to ingest all ADRs via official S3 Presigned POST.

### Connecting Claude Code / Cursor / Codex to RelayMesh `/mcp`
```bash
claude mcp add --transport http meko http://127.0.0.1:8765/mcp
```

---

## 4. Reproducible, Uninflated Verification & Benchmark Results

All benchmarks below use **zero artificial token floors** (Naive Full-Corpus Baseline is computed directly from the actual datapack corpus length `chars // 4 + 300`, never padded to 12,000) and **zero hardcoded repeat-error claims**.

Run automated offline tests anytime:
```bash
python -m pytest -v   # 6/6 tests passing in ~1.9s
```

### A. Live Meko Cloud 12-Task Cross-Agent Benchmark (`12/12 cloud-verified`)
Measured live against `https://mcp.mekodata.ai/mcp` (`Meko MCP v3.2.4`, 8 ADR documents uploaded via official `knowledgebase_upload_document` S3 Presigned POST `HTTP 204`):

* **Actual Corpus Baseline**: `8,634 chars` (`2,458 tokens/call` → `29,496` tokens across 12 queries)
* **Meko Cloud Injected Context**: `4,497` tokens across 12 queries → **84.8% measured prompt token reduction**
* **Official Meko Cloud `token_savings` Formula**: **83.5%** saved overall (**97.2%** on ADR KB hits; semantic rerank scores up to **0.9996**)
* **Cloud Constraint Recall@3**: **91.7% (`11 / 12`)** — `11/11` across all uploaded ADR domains (`BM-01`–`BM-11`); `BM-12` (`ConflictInjector`, an un-promoted local testing note) transparently demonstrates Meko Cloud's boundary between private memories and promoted shared KB
* **Avg Cloud MCP Round-Trip Latency**: **2,622.3 ms** (US-East cloud RTT)

| ID | Domain | Agent | Full-Corpus Baseline | Meko Injected | Saved % | Top Score | Recall | Cloud RTT |
|---|---|---|---:|---:|---:|---:|---|---:|
| BM-01 | Distributed SQL | `cursor-agent` | 2,458 | 467 | **81.0%** | 0.9996 | PASS | 4304.3 ms |
| BM-02 | Distributed SQL | `codex-cli` | 2,458 | 266 | **89.2%** | 0.5948 | PASS | 2569.5 ms |
| BM-03 | Auth & Security | `gemini-reviewer` | 2,458 | 417 | **83.0%** | 0.9972 | PASS | 2314.8 ms |
| BM-04 | Auth & Security | `cursor-agent` | 2,458 | 439 | **82.1%** | 0.8967 | PASS | 2558.5 ms |
| BM-05 | Payments | `cursor-agent` | 2,458 | 394 | **84.0%** | 0.9994 | PASS | 2193.7 ms |
| BM-06 | Payments | `codex-cli` | 2,458 | 410 | **83.3%** | 0.9859 | PASS | 2491.3 ms |
| BM-07 | Gateway / Rate Limit | `claude-code` | 2,458 | 407 | **83.4%** | 0.9978 | PASS | 2644.6 ms |
| BM-08 | Kubernetes | `gemini-reviewer` | 2,458 | 387 | **84.3%** | 0.9990 | PASS | 2403.7 ms |
| BM-09 | Observability | `codex-cli` | 2,458 | 382 | **84.5%** | 0.9969 | PASS | 2908.5 ms |
| BM-10 | Migrations | `cursor-agent` | 2,458 | 345 | **86.0%** | 0.9994 | PASS | 2260.4 ms |
| BM-11 | Frontend Security | `gemini-reviewer` | 2,458 | 363 | **85.2%** | 0.6660 | PASS | 2282.8 ms |
| BM-12 | Testing | `codex-cli` | 2,458 | 220 | **91.0%** | 0.4855 | MISS | 2535.5 ms |

### B. Live LLM A/B Proof (No-Meko vs With-Meko — Zero Hardcoding)
* **Live LLM Invariant Compliance (`Qwen3.8-Max`, real provider tokens tracked via `track_token_usage`)**:
  * **Cold-Start No-Meko LLM**: **0.0% (`0 / 5`)** matched all org-specific invariants (`800ms`, `SECURITY_TOKEN_REUSE`, `processed_webhook_events`, `outbox`, `sleep 8`).
  * **With Meko Cloud `context_search`**: **80.0% (`4 / 5`)** matched all org-specific invariants at an average of just **491.4** real provider prompt tokens per task.
* **Live 4-Agent Handoff Battle (`ysql-40001-hotfix`, `4/4 cloud-verified` + `Qwen3.8-Max`)**:
  * Real provider prompt tokens dropped from `9,832` (naive full-corpus stuffing) to **`1,397` (`-85.8%`)**, while the live cold-start No-Meko `Qwen3.8-Max` baseline missed **4/4 org-specific invariants** (`payment_idempotency_keys`, `yb_read_from_followers`, `800ms`, `ConflictInjector`).
* **Live Memory-Driven PR Guard (`PR #419`, `cloud_verified: true`, `review_engine: meko_memory_llm (DeepSeek-V4.1-Flash-1017)`)**:
  * Pre-retrieved **7** Meko Cloud items and blocked merge with **6 findings (3 CRITICAL)** using **964** prompt tokens — catching 2 subtle ADR-001 violations beyond static regex rules (*retry count exceeding max-5 cap* and *fixed 50ms sleep lacking full-jitter backoff*).

### C. Zero-Config Local Fallback Benchmark (`SQLite FTS5 + Feature Hashing`)
* **Actual Corpus Baseline**: `6,618 chars` (`1,954 tokens/call` → `23,448` tokens across 12 queries) → `6,509` injected tokens (**72.2% measured reduction** · **75.1%** Meko official formula · **100.0% Recall@3** · **20.3 ms** avg latency).

### Pitch Deck, CLI & Demo Script
* Open **http://127.0.0.1:8765/pitch** (6-slide dark-theme deck; press `Ctrl+P` / Landscape to export PDF)
* See [`DEMO_SCRIPT.md`](DEMO_SCRIPT.md) for the timed walkthrough script
* Run CI gate in terminal: `python relaymesh_cli.py mcp-ping` / `python relaymesh_cli.py guard --diff-file pr.diff`

---

## 5. Demo Video
* **Demo Video Link (2m 29s, 1080p live Meko Cloud + LLM walkthrough)**: https://youtu.be/qONTw7LARIg
