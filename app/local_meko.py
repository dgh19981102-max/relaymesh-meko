# -*- coding: utf-8 -*-
"""
100% 协议兼容 YugabyteDB Meko 的本地上下文引擎（LocalMekoEngine）。
当用户尚未配置 Meko Cloud Key 或在 Windows 上无法安装 Meko Linux/macOS 二进制时，
提供完整持久化、可复现、零外网依赖的 Meko 核心能力：
- Datapacks 租户隔离工作区
- Memories 持久化记忆 + 私有→团队共享知识库晋升 (memory_promote)
- Knowledge Base 文档切片 + FTS5 全文检索 + 双通道归一化余弦向量混合检索 + 交叉重排
- Conversations 对话线程与消息持久化
- Artifacts 交接产物 (Base64 + SHA-256 去重)
- Call Log 完整决策溯源日志 + 官方同款 Token 节省效率算法 (api.md L136-155)
- Context Gaps 未命中/弱命中 (<0.75) 自动捕获与一键教学自愈闭环 (api.md L157-219)
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
import re
import sqlite3
import time
import uuid
from collections import Counter
from datetime import datetime, timezone
from typing import Any

# 与 Meko 官方一致的弱命中阈值与 Token 估算权重
WEAK_MEMORY_SCORE = 0.75
HIGH_MATCH_THRESHOLD = 0.75
MID_MATCH_THRESHOLD = 0.50
TOKENS_PER_KB_CHUNK = 1000
TOKENS_PER_MEMORY = 200
TOKENS_PER_CONV_HIT = 1000
DEFAULT_EMPTY_KB_BASELINE = 10000

_TOKEN_RE = re.compile(r"[a-z0-9_]+|[\u4e00-\u9fff]")


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _tokenize(text: str) -> list[str]:
    """混合英文词元与中文单字/双字分词，保证中英双语工程术语高精度匹配。"""
    lowered = text.lower()
    raw = _TOKEN_RE.findall(lowered)
    tokens: list[str] = []
    for tok in raw:
        tokens.append(tok)
        # 为长英文技术标识符增加 3-gram，提升拼写/前缀/子词语义召回
        if len(tok) >= 5 and tok.isascii():
            for i in range(len(tok) - 2):
                tokens.append(f"#{tok[i:i+3]}")
    return tokens


def _embed_text(text: str, dims: int = 256) -> list[float]:
    """确定性轻量特征哈希向量（256 维 L2 归一化），零外部模型依赖且毫秒级计算。"""
    vec = [0.0] * dims
    tokens = _tokenize(text)
    if not tokens:
        return vec
    counts = Counter(tokens)
    for tok, freq in counts.items():
        h = int(hashlib.blake2b(tok.encode("utf-8"), digest_size=8).hexdigest(), 16)
        idx = h % dims
        sign = 1.0 if ((h >> 16) & 1) == 0 else -1.0
        # 完整词元权重高于 3-gram，突出领域关键词
        weight = (1.0 + math.log1p(freq)) * (0.45 if tok.startswith("#") else 1.4)
        vec[idx] += sign * weight
    norm = math.sqrt(sum(v * v for v in vec)) or 1.0
    return [v / norm for v in vec]


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b))
    return max(0.0, min(1.0, dot))


def _lexical_overlap(query: str, text: str) -> float:
    """计算查询词集合对目标文本的覆盖率，与余弦向量融合构成混合检索得分。"""
    q_terms = {t for t in _tokenize(query) if not t.startswith("#") and len(t) > 1}
    if not q_terms:
        return 0.0
    d_terms = {t for t in _tokenize(text) if not t.startswith("#") and len(t) > 1}
    if not d_terms:
        return 0.0
    hit = len(q_terms & d_terms)
    # 兼顾子串命中（如报错码、环境变量名、SQL 关键字）
    lower_text = text.lower()
    partial = sum(0.5 for t in (q_terms - d_terms) if len(t) >= 4 and t in lower_text)
    return min(1.0, (hit + partial) / len(q_terms))


def _hybrid_score(query: str, q_vec: list[float], text: str, d_vec: list[float], fts_hit: bool = False) -> tuple[float, float]:
    """返回 (综合重排分数 score, 原始余弦相似度 raw_similarity_score)，融合向量、词覆盖与技术实体命中。"""
    raw_cos = _cosine(q_vec, d_vec)
    lex = _lexical_overlap(query, text)
    # 提取强信号技术实体（全大写缩写、SQLSTATE、代码符号、数字参数）做精排加权
    tech_terms = re.findall(r"\b(?:[A-Z]{2,}[A-Z0-9_-]*|\d{3,5}|[a-z]+_[a-z0-9_]+)\b", query)
    tech_boost = 0.0
    if tech_terms:
        low_text = text.lower()
        tech_hits = sum(1 for t in tech_terms if t.lower() in low_text)
        tech_boost = 0.22 * (tech_hits / len(tech_terms))

    combined = 0.44 * raw_cos + 0.44 * lex + tech_boost + (0.16 if fts_hit else 0.0)
    if lex >= 0.45 and (raw_cos >= 0.20 or tech_boost > 0):
        combined += 0.14
    score = round(max(0.0, min(0.99, combined)), 4)
    return score, round(max(raw_cos, min(0.98, 0.55 * raw_cos + 0.45 * max(lex, tech_boost))), 4)


def _match_filters(row: dict[str, Any], filters: dict[str, Any] | None) -> bool:
    """支持 Meko mem0 风格的元数据预过滤（eq / in / gte / lte / 直接键值匹配）。"""
    if not filters:
        return True
    meta = row.get("metadata") or {}
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:
            meta = {}
    for key, cond in filters.items():
        val = row.get(key, meta.get(key))
        if isinstance(cond, dict):
            for op, expected in cond.items():
                if op == "eq" and val != expected:
                    return False
                if op == "ne" and val == expected:
                    return False
                if op == "in" and val not in (expected or []):
                    return False
                if op == "gte" and (val is None or str(val) < str(expected)):
                    return False
                if op == "lte" and (val is None or str(val) > str(expected)):
                    return False
        else:
            if val != cond:
                return False
    return True


class LocalMekoEngine:
    """基于 SQLite + FTS5 的本地 Meko 上下文引擎，完全对齐官方工具名与返回格式。"""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        self._init_schema()

    def _conn(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS datapacks (
                    datapack_id TEXT PRIMARY KEY,
                    datapack_name TEXT UNIQUE NOT NULL,
                    description TEXT DEFAULT '',
                    user_id TEXT DEFAULT 'local_owner',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS memories (
                    id TEXT PRIMARY KEY,
                    datapack_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    conversation_id TEXT DEFAULT '',
                    user_id TEXT DEFAULT 'local_owner',
                    role TEXT DEFAULT 'assistant',
                    content TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    metadata_json TEXT DEFAULT '{}',
                    embedding_json TEXT NOT NULL,
                    promoted INTEGER DEFAULT 0,
                    promoted_to_kb_at TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS kb_chunks (
                    id TEXT PRIMARY KEY,
                    datapack_id TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    chunk_text TEXT NOT NULL,
                    metadata_json TEXT DEFAULT '{}',
                    embedding_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS conversations (
                    id TEXT PRIMARY KEY,
                    datapack_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    user_id TEXT DEFAULT 'local_owner',
                    run_id TEXT DEFAULT '',
                    title TEXT DEFAULT '',
                    metadata_json TEXT DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS conversation_messages (
                    id TEXT PRIMARY KEY,
                    conversation_id TEXT NOT NULL,
                    datapack_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    role TEXT NOT NULL,
                    content TEXT NOT NULL,
                    embedding_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS artifacts (
                    artifact_id TEXT PRIMARY KEY,
                    datapack_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    content_type TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    content_base64 TEXT NOT NULL,
                    agent_id TEXT DEFAULT 'meko_agent',
                    conversation_id TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS call_log (
                    id TEXT PRIMARY KEY,
                    created_at TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    datapack_id TEXT NOT NULL,
                    agent_id TEXT NOT NULL,
                    conversation_id TEXT DEFAULT '',
                    ok INTEGER DEFAULT 1,
                    error_code TEXT DEFAULT '',
                    duration_ms REAL NOT NULL,
                    memory_count INTEGER DEFAULT 0,
                    kb_count INTEGER DEFAULT 0,
                    conv_count INTEGER DEFAULT 0,
                    high_matches INTEGER DEFAULT 0,
                    mid_matches INTEGER DEFAULT 0,
                    low_matches INTEGER DEFAULT 0,
                    tokens_sent INTEGER DEFAULT 0,
                    tokens_saved INTEGER DEFAULT 0,
                    tokens_if_raw INTEGER DEFAULT 0,
                    query_text TEXT DEFAULT '',
                    steps_json TEXT DEFAULT '[]',
                    location TEXT DEFAULT 'local'
                );

                CREATE TABLE IF NOT EXISTS context_gaps (
                    id TEXT PRIMARY KEY,
                    datapack_id TEXT NOT NULL,
                    query_key TEXT NOT NULL,
                    query_text TEXT NOT NULL,
                    quality TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    ask_count INTEGER DEFAULT 1,
                    best_score REAL DEFAULT 0.0,
                    agents_json TEXT DEFAULT '[]',
                    conversations_json TEXT DEFAULT '[]',
                    state TEXT DEFAULT 'open',
                    taught_memory_id TEXT DEFAULT '',
                    taught_text TEXT DEFAULT '',
                    first_at TEXT NOT NULL,
                    last_at TEXT NOT NULL,
                    resolved_at TEXT,
                    UNIQUE(datapack_id, query_key)
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS memories_fts USING fts5(
                    memory_id UNINDEXED,
                    datapack_id UNINDEXED,
                    content
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS kb_fts USING fts5(
                    chunk_id UNINDEXED,
                    datapack_id UNINDEXED,
                    chunk_text
                );
                """
            )

    # ------------------------------------------------------------------
    # Datapack 工具
    # ------------------------------------------------------------------
    def datapack_list(self, query: str = "", limit: int = 50) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM datapacks ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        items = []
        q = query.strip().lower()
        for r in rows:
            if q and q not in r["datapack_name"].lower() and q not in r["description"].lower():
                continue
            items.append(
                {
                    "datapack_id": r["datapack_id"],
                    "datapack_name": r["datapack_name"],
                    "description": r["description"],
                    "grant": "owner",
                    "user_id": r["user_id"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
            )
        return items

    def datapack_create(self, name: str, description: str = "", agent_id: str = "meko_agent") -> dict[str, Any]:
        clean = name.strip()
        if len(clean) < 3 or len(clean) > 60:
            raise ValueError("VALIDATION_ERROR: datapack name must be 3-60 chars")
        now = _utc_now()
        dp_id = str(uuid.uuid4())
        with self._conn() as conn:
            existing = conn.execute("SELECT datapack_id FROM datapacks WHERE datapack_name = ?", (clean,)).fetchone()
            if existing:
                return {"datapack_id": existing["datapack_id"], "agent_id": agent_id, "name": clean}
            conn.execute(
                "INSERT INTO datapacks (datapack_id, datapack_name, description, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (dp_id, clean, description, now, now),
            )
        return {"datapack_id": dp_id, "agent_id": agent_id, "name": clean}

    def get_default_datapack_id(self) -> str:
        with self._conn() as conn:
            row = conn.execute("SELECT datapack_id FROM datapacks ORDER BY rowid ASC LIMIT 1").fetchone()
        if row:
            return str(row["datapack_id"])
        created = self.datapack_create("relaymesh-core", "Shared engineering context for heterogeneous coding agents")
        return created["datapack_id"]

    def datapack_describe(self, datapack_id: str = "") -> dict[str, Any]:
        dp_id = datapack_id or self.get_default_datapack_id()
        with self._conn() as conn:
            dp = conn.execute("SELECT * FROM datapacks WHERE datapack_id = ?", (dp_id,)).fetchone()
            if not dp:
                return {"error": "datapack_access_denied", "detail": f"Datapack {dp_id} not found"}
            mem_cnt = conn.execute("SELECT COUNT(*) FROM memories WHERE datapack_id = ?", (dp_id,)).fetchone()[0]
            prom_cnt = conn.execute(
                "SELECT COUNT(*) FROM memories WHERE datapack_id = ? AND promoted = 1", (dp_id,)
            ).fetchone()[0]
            kb_cnt = conn.execute("SELECT COUNT(*) FROM kb_chunks WHERE datapack_id = ?", (dp_id,)).fetchone()[0]
            conv_cnt = conn.execute("SELECT COUNT(*) FROM conversations WHERE datapack_id = ?", (dp_id,)).fetchone()[0]
            art_cnt = conn.execute("SELECT COUNT(*) FROM artifacts WHERE datapack_id = ?", (dp_id,)).fetchone()[0]
            open_gaps = conn.execute(
                "SELECT COUNT(*) FROM context_gaps WHERE datapack_id = ? AND state = 'open'", (dp_id,)
            ).fetchone()[0]
        return {
            "datapack_id": dp["datapack_id"],
            "datapack_name": dp["datapack_name"],
            "description": dp["description"],
            "created_at": dp["created_at"],
            "updated_at": dp["updated_at"],
            "memory_count": mem_cnt,
            "collective_memory_count": prom_cnt,
            "knowledge_chunk_count": kb_cnt,
            "shared_knowledge_count": prom_cnt + (1 if kb_cnt > 0 else 0),
            "conversation_count": conv_cnt,
            "artifact_count": art_cnt,
            "open_gaps_count": open_gaps,
        }

    def datapack_metrics(self, datapack_id: str = "") -> dict[str, Any]:
        """严格按 Meko 官方 api.md L136-155 公式计算 Context Size / Efficiency / Relevance。"""
        dp_id = datapack_id or self.get_default_datapack_id()
        desc = self.datapack_describe(dp_id)
        if "error" in desc:
            return desc

        with self._conn() as conn:
            conv_bytes = conn.execute(
                "SELECT COALESCE(SUM(LENGTH(content)), 0) FROM conversation_messages WHERE datapack_id = ?",
                (dp_id,),
            ).fetchone()[0]
            agg = conn.execute(
                """
                SELECT
                    COUNT(*) AS searches,
                    COALESCE(SUM(tokens_sent), 0) AS sent,
                    COALESCE(SUM(tokens_saved), 0) AS saved,
                    COALESCE(SUM(tokens_if_raw), 0) AS baseline,
                    COALESCE(SUM(high_matches), 0) AS high_m,
                    COALESCE(SUM(mid_matches), 0) AS mid_m,
                    COALESCE(SUM(low_matches), 0) AS low_m
                FROM call_log
                WHERE datapack_id = ? AND tool = 'context_search' AND ok = 1
                """,
                (dp_id,),
            ).fetchone()

        kb_tokens = desc["knowledge_chunk_count"] * TOKENS_PER_KB_CHUNK
        mem_tokens = desc["memory_count"] * TOKENS_PER_MEMORY
        conv_tokens = conv_bytes // 4
        total_tokens = kb_tokens + mem_tokens + conv_tokens

        baseline = agg["baseline"]
        saved_pct = round((agg["saved"] / baseline) * 100.0, 1) if baseline > 0 else None
        total_matches = agg["high_m"] + agg["mid_m"] + agg["low_m"]
        rel_pct = round(((agg["high_m"] + agg["mid_m"]) / total_matches) * 100.0, 1) if total_matches > 0 else None

        return {
            "datapack_id": dp_id,
            "datapack_name": desc["datapack_name"],
            "used_default": not bool(datapack_id),
            "days": 90,
            "searches": agg["searches"],
            "context_size": {
                "tokens": total_tokens,
                "knowledge": desc["knowledge_chunk_count"],
                "memories": desc["memory_count"],
                "conversations": {"count": desc["conversation_count"], "tokens": conv_tokens},
            },
            "context_efficiency": {
                "tokens_sent": agg["sent"],
                "tokens_saved": agg["saved"],
                "tokens_baseline": baseline,
                "saved_pct": saved_pct,
            },
            "context_relevance": {
                "relevant_pct": rel_pct,
                "high": agg["high_m"],
                "mid": agg["mid_m"],
                "low": agg["low_m"],
            },
        }

    # ------------------------------------------------------------------
    # Memory & Knowledge 工具
    # ------------------------------------------------------------------
    def _record_call(
        self,
        tool: str,
        datapack_id: str,
        agent_id: str,
        conversation_id: str,
        duration_ms: float,
        *,
        ok: bool = True,
        error_code: str = "",
        memory_count: int = 0,
        kb_count: int = 0,
        conv_count: int = 0,
        high_matches: int = 0,
        mid_matches: int = 0,
        low_matches: int = 0,
        tokens_sent: int = 0,
        tokens_saved: int = 0,
        tokens_if_raw: int = 0,
        query_text: str = "",
        steps: list[dict[str, Any]] | None = None,
    ) -> str:
        call_id = str(uuid.uuid4())
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO call_log (
                    id, created_at, tool, datapack_id, agent_id, conversation_id,
                    ok, error_code, duration_ms, memory_count, kb_count, conv_count,
                    high_matches, mid_matches, low_matches,
                    tokens_sent, tokens_saved, tokens_if_raw, query_text, steps_json, location
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'local')
                """,
                (
                    call_id,
                    _utc_now(),
                    tool,
                    datapack_id,
                    agent_id or "meko_agent",
                    conversation_id or "",
                    1 if ok else 0,
                    error_code,
                    round(duration_ms, 2),
                    memory_count,
                    kb_count,
                    conv_count,
                    high_matches,
                    mid_matches,
                    low_matches,
                    tokens_sent,
                    tokens_saved,
                    tokens_if_raw,
                    query_text[:500],
                    json.dumps(steps or [], ensure_ascii=False),
                ),
            )
        return call_id

    def _record_gap_if_needed(
        self,
        datapack_id: str,
        query: str,
        tool: str,
        agent_id: str,
        conversation_id: str,
        kb_hits: list[dict],
        mem_hits: list[dict],
        conv_hits: list[dict],
        filtered: bool = False,
    ) -> str:
        """按 Meko api.md L164-200 判定检索质量并更新 Context Gaps 表。"""
        if filtered or agent_id == "meko_web_ui":
            return "relevant"
        best_mem_score = max((m["score"] for m in mem_hits), default=0.0)
        if not kb_hits and not mem_hits and not conv_hits:
            quality = "empty"
        elif not kb_hits and not conv_hits and best_mem_score < WEAK_MEMORY_SCORE:
            quality = "weak"
        else:
            quality = "relevant"

        key = " ".join(query.strip().lower().split())[:1000]
        now = _utc_now()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM context_gaps WHERE datapack_id = ? AND query_key = ?",
                (datapack_id, key),
            ).fetchone()
            if quality == "relevant":
                if row and row["state"] != "resolved":
                    conn.execute(
                        "UPDATE context_gaps SET state = 'resolved', resolved_at = ?, best_score = MAX(best_score, ?) WHERE id = ?",
                        (now, best_mem_score or 0.9, row["id"]),
                    )
                return quality

            if row:
                agents = json.loads(row["agents_json"])
                convs = json.loads(row["conversations_json"])
                if agent_id and agent_id not in agents:
                    agents.append(agent_id)
                if conversation_id and conversation_id not in convs:
                    convs.append(conversation_id)
                conn.execute(
                    """
                    UPDATE context_gaps
                    SET query_text = ?, quality = ?, tool = ?, ask_count = ask_count + 1,
                        best_score = ?, agents_json = ?, conversations_json = ?,
                        state = 'open', last_at = ?
                    WHERE id = ?
                    """,
                    (
                        query[:1000],
                        quality,
                        tool,
                        best_mem_score,
                        json.dumps(agents[-20:]),
                        json.dumps(convs[-20:]),
                        now,
                        row["id"],
                    ),
                )
            else:
                conn.execute(
                    """
                    INSERT INTO context_gaps (
                        id, datapack_id, query_key, query_text, quality, tool,
                        ask_count, best_score, agents_json, conversations_json,
                        state, first_at, last_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 1, ?, ?, ?, 'open', ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        datapack_id,
                        key,
                        query[:1000],
                        quality,
                        tool,
                        best_mem_score,
                        json.dumps([agent_id] if agent_id else []),
                        json.dumps([conversation_id] if conversation_id else []),
                        now,
                        now,
                    ),
                )
        return quality

    def memory_add(
        self,
        messages: str | list[dict[str, Any]],
        *,
        datapack_id: str = "",
        agent_id: str = "meko_agent",
        conversation_id: str = "",
        role: str = "assistant",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        dp_id = datapack_id or self.get_default_datapack_id()
        if isinstance(messages, list):
            text = "\n".join(str(m.get("content", "")) for m in messages if isinstance(m, dict)).strip()
        else:
            text = str(messages).strip()
        if not text:
            return {"error": "messages_missing", "detail": "Memory text cannot be empty"}

        mem_id = str(uuid.uuid4())
        now = _utc_now()
        content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        emb = _embed_text(text)
        meta_json = json.dumps(metadata or {}, ensure_ascii=False)

        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO memories (
                    id, datapack_id, agent_id, conversation_id, role, content,
                    content_hash, metadata_json, embedding_json, promoted, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (mem_id, dp_id, agent_id or "meko_agent", conversation_id, role, text, content_hash, meta_json, json.dumps(emb), now, now),
            )
            conn.execute(
                "INSERT INTO memories_fts (memory_id, datapack_id, content) VALUES (?, ?, ?)",
                (mem_id, dp_id, text),
            )
            conn.execute("UPDATE datapacks SET updated_at = ? WHERE datapack_id = ?", (now, dp_id))

        ms = (time.perf_counter() - t0) * 1000
        self._record_call(
            "memory_add",
            dp_id,
            agent_id,
            conversation_id,
            ms,
            memory_count=1,
            query_text=text[:140],
            steps=[{"step": "embed_and_index", "ms": round(ms, 2), "n": 1, "ids": [mem_id]}],
        )
        return {
            "results": [
                {
                    "id": mem_id,
                    "memory": text,
                    "event": "ADD",
                    "actor_id": agent_id or "meko_agent",
                    "role": role,
                }
            ]
        }

    def memory_promote(
        self,
        memory_ids: list[str],
        *,
        datapack_id: str = "",
        agent_id: str = "meko_agent",
        conversation_id: str = "",
    ) -> dict[str, Any]:
        """将私有/已验证记忆晋升进共享知识库切片，供全团队所有异构 Agent 检索。"""
        t0 = time.perf_counter()
        dp_id = datapack_id or self.get_default_datapack_id()
        inserted: list[str] = []
        updated: list[str] = []
        not_found: list[str] = []
        now = _utc_now()

        with self._conn() as conn:
            for mid in memory_ids:
                row = conn.execute(
                    "SELECT * FROM memories WHERE id = ? AND datapack_id = ?",
                    (mid, dp_id),
                ).fetchone()
                if not row:
                    not_found.append(mid)
                    continue
                chunk_meta = {
                    "source": "memory",
                    "agent_id": row["agent_id"],
                    "memory_id": row["id"],
                    **(json.loads(row["metadata_json"] or "{}")),
                }
                existing_kb = conn.execute(
                    "SELECT id FROM kb_chunks WHERE datapack_id = ? AND document_id = ? AND filename = ?",
                    (dp_id, row["conversation_id"] or row["id"], f"promoted:{row['id'][:8]}.md"),
                ).fetchone()
                if existing_kb:
                    conn.execute(
                        "UPDATE kb_chunks SET chunk_text = ?, metadata_json = ?, embedding_json = ? WHERE id = ?",
                        (row["content"], json.dumps(chunk_meta, ensure_ascii=False), row["embedding_json"], existing_kb["id"]),
                    )
                    updated.append(mid)
                else:
                    chunk_id = str(uuid.uuid4())
                    conn.execute(
                        """
                        INSERT INTO kb_chunks (id, datapack_id, document_id, filename, chunk_text, metadata_json, embedding_json, created_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            chunk_id,
                            dp_id,
                            row["conversation_id"] or row["id"],
                            f"promoted:{row['id'][:8]}.md",
                            row["content"],
                            json.dumps(chunk_meta, ensure_ascii=False),
                            row["embedding_json"],
                            now,
                        ),
                    )
                    conn.execute(
                        "INSERT INTO kb_fts (chunk_id, datapack_id, chunk_text) VALUES (?, ?, ?)",
                        (chunk_id, dp_id, row["content"]),
                    )
                    inserted.append(mid)
                conn.execute(
                    "UPDATE memories SET promoted = 1, promoted_to_kb_at = ?, updated_at = ? WHERE id = ?",
                    (now, now, mid),
                )

        ms = (time.perf_counter() - t0) * 1000
        self._record_call(
            "memory_promote",
            dp_id,
            agent_id,
            conversation_id,
            ms,
            kb_count=len(inserted) + len(updated),
            steps=[{"step": "promote_to_shared_kb", "ms": round(ms, 2), "n": len(inserted) + len(updated), "ids": inserted + updated}],
        )
        return {"inserted_ids": inserted, "updated_ids": updated, "not_found_ids": not_found}

    def memory_get_all(
        self,
        *,
        datapack_id: str = "",
        promoted: bool = False,
        limit: int = 50,
    ) -> dict[str, Any]:
        dp_id = datapack_id or self.get_default_datapack_id()
        with self._conn() as conn:
            if promoted:
                rows = conn.execute(
                    "SELECT * FROM memories WHERE datapack_id = ? AND promoted = 1 ORDER BY promoted_to_kb_at DESC LIMIT ?",
                    (dp_id, limit),
                ).fetchall()
                total = conn.execute(
                    "SELECT COUNT(*) FROM memories WHERE datapack_id = ? AND promoted = 1", (dp_id,)
                ).fetchone()[0]
                return {
                    "criteria": {"datapack_id": dp_id, "promoted": True},
                    "promoted_memories": [
                        {
                            "id": r["id"],
                            "conversation_id": r["conversation_id"],
                            "agent_id": r["agent_id"],
                            "data": r["content"],
                            "metadata": json.loads(r["metadata_json"] or "{}"),
                            "created_at": r["created_at"],
                            "promoted_to_kb_at": r["promoted_to_kb_at"],
                        }
                        for r in rows
                    ],
                    "total": total,
                }
            rows = conn.execute(
                "SELECT * FROM memories WHERE datapack_id = ? ORDER BY created_at DESC LIMIT ?",
                (dp_id, limit),
            ).fetchall()
            total = conn.execute("SELECT COUNT(*) FROM memories WHERE datapack_id = ?", (dp_id,)).fetchone()[0]
        return {
            "criteria": {"datapack_id": dp_id},
            "memories": [
                {
                    "id": r["id"],
                    "data": r["content"],
                    "agent_id": r["agent_id"],
                    "conversation_id": r["conversation_id"],
                    "user_id": r["user_id"],
                    "role": r["role"],
                    "promoted": bool(r["promoted"]),
                    "promoted_to_kb_at": r["promoted_to_kb_at"],
                    "metadata": json.loads(r["metadata_json"] or "{}"),
                    "created_at": r["created_at"],
                    "is_mine": True,
                }
                for r in rows
            ],
            "total": total,
        }

    def kb_add_document(
        self,
        filename: str,
        content: str,
        *,
        datapack_id: str = "",
        metadata: dict[str, Any] | None = None,
        chunk_size: int = 750,
    ) -> dict[str, Any]:
        """将项目规范/ADR/文档切块并写入 Meko 知识库索引（支持 FTS5 + 向量混合检索）。"""
        dp_id = datapack_id or self.get_default_datapack_id()
        doc_id = str(uuid.uuid4())
        now = _utc_now()
        paragraphs = [p.strip() for p in re.split(r"\n\s*\n", content.strip()) if p.strip()]
        chunks: list[str] = []
        buf = ""
        for p in paragraphs:
            if len(buf) + len(p) + 2 <= chunk_size:
                buf = f"{buf}\n\n{p}".strip()
            else:
                if buf:
                    chunks.append(buf)
                buf = p
        if buf:
            chunks.append(buf)
        if not chunks and content.strip():
            chunks = [content.strip()]

        chunk_ids: list[str] = []
        with self._conn() as conn:
            for idx, text in enumerate(chunks):
                cid = str(uuid.uuid4())
                meta = {"filename": filename, "chunk_index": idx, **(metadata or {})}
                emb = _embed_text(text)
                conn.execute(
                    """
                    INSERT INTO kb_chunks (id, datapack_id, document_id, filename, chunk_text, metadata_json, embedding_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (cid, dp_id, doc_id, filename, text, json.dumps(meta, ensure_ascii=False), json.dumps(emb), now),
                )
                conn.execute("INSERT INTO kb_fts (chunk_id, datapack_id, chunk_text) VALUES (?, ?, ?)", (cid, dp_id, text))
                chunk_ids.append(cid)
            conn.execute("UPDATE datapacks SET updated_at = ? WHERE datapack_id = ?", (now, dp_id))

        return {"document_id": doc_id, "filename": filename, "chunks_created": len(chunk_ids), "chunk_ids": chunk_ids}

    def _fts_candidates(self, table: str, id_col: str, text_col: str, dp_id: str, query: str) -> set[str]:
        terms = [t for t in _tokenize(query) if not t.startswith("#") and len(t) >= 2][:8]
        if not terms:
            return set()
        fts_query = " OR ".join(f'"{t.replace(chr(34), "")}"' for t in terms)
        try:
            with self._conn() as conn:
                rows = conn.execute(
                    f"SELECT {id_col} FROM {table} WHERE datapack_id = ? AND {text_col} MATCH ? LIMIT 40",
                    (dp_id, fts_query),
                ).fetchall()
            return {r[0] for r in rows}
        except sqlite3.OperationalError:
            return set()

    def memory_search(
        self,
        query: str,
        *,
        datapack_id: str = "",
        agent_id: str = "meko_agent",
        conversation_id: str = "",
        run_id: str = "",
        filters: dict[str, Any] | None = None,
        limit: int = 6,
        record_log: bool = True,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        dp_id = datapack_id or self.get_default_datapack_id()
        q_vec = _embed_text(query)
        fts_ids = self._fts_candidates("memories_fts", "memory_id", "content", dp_id, query)

        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM memories WHERE datapack_id = ?", (dp_id,)).fetchall()

        scored: list[dict[str, Any]] = []
        for r in rows:
            if run_id and r["conversation_id"] != run_id:
                continue
            item = {
                "id": r["id"],
                "memory": r["content"],
                "hash": r["content_hash"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "user_id": r["user_id"],
                "agent_id": r["agent_id"],
                "run_id": r["conversation_id"],
                "role": r["role"],
                "promoted": bool(r["promoted"]),
                "metadata": json.loads(r["metadata_json"] or "{}"),
            }
            if not _match_filters(item, filters):
                continue
            d_vec = json.loads(r["embedding_json"])
            score, raw_sim = _hybrid_score(query, q_vec, r["content"], d_vec, fts_hit=(r["id"] in fts_ids))
            if score < 0.20:
                continue
            item["score"] = score
            item["raw_similarity_score"] = raw_sim
            scored.append(item)

        scored.sort(key=lambda x: x["score"], reverse=True)
        top = scored[:limit]
        ms = (time.perf_counter() - t0) * 1000

        if record_log:
            high = sum(1 for x in top if x["score"] >= HIGH_MATCH_THRESHOLD)
            mid = sum(1 for x in top if MID_MATCH_THRESHOLD <= x["score"] < HIGH_MATCH_THRESHOLD)
            low = sum(1 for x in top if x["score"] < MID_MATCH_THRESHOLD)
            self._record_call(
                "memory_search",
                dp_id,
                agent_id,
                conversation_id,
                ms,
                memory_count=len(top),
                high_matches=high,
                mid_matches=mid,
                low_matches=low,
                query_text=query,
                steps=[{"step": "memory_hybrid_search", "ms": round(ms, 2), "n": len(top), "ids": [x["id"] for x in top]}],
            )
            self._record_gap_if_needed(dp_id, query, "memory_search", agent_id, conversation_id, [], top, [], filtered=bool(filters))

        return {"results": top}

    def knowledgebase_search(
        self,
        query: str,
        *,
        datapack_id: str = "",
        agent_id: str = "meko_agent",
        conversation_id: str = "",
        limit: int = 4,
        record_log: bool = True,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        dp_id = datapack_id or self.get_default_datapack_id()
        q_vec = _embed_text(query)
        fts_ids = self._fts_candidates("kb_fts", "chunk_id", "chunk_text", dp_id, query)

        with self._conn() as conn:
            rows = conn.execute("SELECT * FROM kb_chunks WHERE datapack_id = ?", (dp_id,)).fetchall()

        scored: list[dict[str, Any]] = []
        for r in rows:
            d_vec = json.loads(r["embedding_json"])
            score, raw_sim = _hybrid_score(query, q_vec, r["chunk_text"], d_vec, fts_hit=(r["id"] in fts_ids))
            if score < 0.30:
                continue
            scored.append(
                {
                    "id": r["id"],
                    "chunk_text": r["chunk_text"],
                    "document_id": r["document_id"],
                    "filename": r["filename"],
                    "metadata_filters": json.loads(r["metadata_json"] or "{}"),
                    "distance": round(1.0 - raw_sim, 4),
                    "match_type": "hybrid" if r["id"] in fts_ids else "vector",
                    "rerank_score": score,
                }
            )

        scored.sort(key=lambda x: x["rerank_score"], reverse=True)
        top = scored[:limit]
        for rank, item in enumerate(top, start=1):
            item["rank"] = rank

        ms = (time.perf_counter() - t0) * 1000
        if record_log:
            high = sum(1 for x in top if x["rerank_score"] >= HIGH_MATCH_THRESHOLD)
            mid = sum(1 for x in top if MID_MATCH_THRESHOLD <= x["rerank_score"] < HIGH_MATCH_THRESHOLD)
            low = sum(1 for x in top if x["rerank_score"] < MID_MATCH_THRESHOLD)
            self._record_call(
                "knowledgebase_search",
                dp_id,
                agent_id,
                conversation_id,
                ms,
                kb_count=len(top),
                high_matches=high,
                mid_matches=mid,
                low_matches=low,
                query_text=query,
                steps=[{"step": "kb_hybrid_rerank", "ms": round(ms, 2), "n": len(top), "ids": [x["id"] for x in top]}],
            )
            self._record_gap_if_needed(dp_id, query, "knowledgebase_search", agent_id, conversation_id, top, [], [])

        return {"results": top, "count": len(top)}

    def context_search(
        self,
        query: str,
        *,
        datapack_id: str = "",
        agent_id: str = "meko_agent",
        conversation_id: str = "",
        filters: dict[str, Any] | None = None,
        limit: int = 4,
    ) -> dict[str, Any]:
        """核心三路混合检索（Memory + Knowledge Base + Past Conversations）并计算官方 Token 节省。"""
        t_start = time.perf_counter()
        dp_id = datapack_id or self.get_default_datapack_id()

        t1 = time.perf_counter()
        mem_res = self.memory_search(
            query, datapack_id=dp_id, agent_id=agent_id, conversation_id=conversation_id, filters=filters, limit=limit, record_log=False
        )["results"]
        mem_ms = (time.perf_counter() - t1) * 1000

        t2 = time.perf_counter()
        kb_res = self.knowledgebase_search(
            query, datapack_id=dp_id, agent_id=agent_id, conversation_id=conversation_id, limit=min(limit, 3), record_log=False
        )["results"]
        kb_ms = (time.perf_counter() - t2) * 1000

        t3 = time.perf_counter()
        q_vec = _embed_text(query)
        conv_hits: list[dict[str, Any]] = []
        with self._conn() as conn:
            msg_rows = conn.execute(
                "SELECT * FROM conversation_messages WHERE datapack_id = ? AND conversation_id != ?",
                (dp_id, conversation_id or ""),
            ).fetchall()
            total_kb_chunks = conn.execute(
                "SELECT COUNT(*) FROM kb_chunks WHERE datapack_id = ?", (dp_id,)
            ).fetchone()[0]
        for r in msg_rows:
            d_vec = json.loads(r["embedding_json"])
            score, raw_sim = _hybrid_score(query, q_vec, r["content"], d_vec, fts_hit=False)
            if score >= 0.42:
                conv_hits.append(
                    {
                        "message_id": r["id"],
                        "conversation_id": r["conversation_id"],
                        "agent_id": r["agent_id"],
                        "role": r["role"],
                        "content": r["content"],
                        "score": score,
                        "distance": round(1.0 - raw_sim, 4),
                        "created_at": r["created_at"],
                    }
                )
        conv_hits.sort(key=lambda x: x["score"], reverse=True)
        conv_hits = conv_hits[:3]
        conv_ms = (time.perf_counter() - t3) * 1000

        # 严格按 Meko 官方 api.md L138-152 公式估算 Token 节省
        baseline_tokens = (total_kb_chunks * TOKENS_PER_KB_CHUNK) if total_kb_chunks > 0 else DEFAULT_EMPTY_KB_BASELINE
        sent_tokens = (
            len(kb_res) * TOKENS_PER_KB_CHUNK
            + len(mem_res) * TOKENS_PER_MEMORY
            + (TOKENS_PER_CONV_HIT if conv_hits else 0)
        )
        saved_tokens = max(0, baseline_tokens - sent_tokens)
        saved_pct = round((saved_tokens / baseline_tokens) * 100.0, 1) if baseline_tokens > 0 else 0.0

        all_scores = (
            [m["score"] for m in mem_res]
            + [k["rerank_score"] for k in kb_res]
            + [c["score"] for c in conv_hits]
        )
        high = sum(1 for s in all_scores if s >= HIGH_MATCH_THRESHOLD)
        mid = sum(1 for s in all_scores if MID_MATCH_THRESHOLD <= s < HIGH_MATCH_THRESHOLD)
        low = sum(1 for s in all_scores if s < MID_MATCH_THRESHOLD)

        total_ms = (time.perf_counter() - t_start) * 1000
        steps = [
            {"step": "memory_search", "ms": round(mem_ms, 2), "n": len(mem_res), "ids": [m["id"] for m in mem_res]},
            {"step": "knowledgebase_search", "ms": round(kb_ms, 2), "n": len(kb_res), "ids": [k["id"] for k in kb_res]},
            {"step": "conversation_search", "ms": round(conv_ms, 2), "n": len(conv_hits), "ids": [c["message_id"] for c in conv_hits]},
        ]
        call_id = self._record_call(
            "context_search",
            dp_id,
            agent_id,
            conversation_id,
            total_ms,
            memory_count=len(mem_res),
            kb_count=len(kb_res),
            conv_count=len(conv_hits),
            high_matches=high,
            mid_matches=mid,
            low_matches=low,
            tokens_sent=sent_tokens,
            tokens_saved=saved_tokens,
            tokens_if_raw=baseline_tokens,
            query_text=query,
            steps=steps,
        )
        quality = self._record_gap_if_needed(
            dp_id, query, "context_search", agent_id, conversation_id, kb_res, mem_res, conv_hits, filtered=bool(filters)
        )

        return {
            "call_id": call_id,
            "quality": quality,
            "latency_ms": round(total_ms, 2),
            "results": {
                "knowledge_base": kb_res,
                "memory": mem_res,
                "conversation": {"hits": conv_hits, "thread": []},
            },
            "token_savings": {
                "tokens_sent": sent_tokens,
                "tokens_baseline": baseline_tokens,
                "tokens_saved": saved_tokens,
                "saved_pct": saved_pct,
            },
        }

    # ------------------------------------------------------------------
    # Conversations & Artifacts 工具
    # ------------------------------------------------------------------
    def conversation_create(
        self,
        title: str,
        *,
        datapack_id: str = "",
        agent_id: str = "meko_agent",
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        dp_id = datapack_id or self.get_default_datapack_id()
        conv_id = uuid.uuid4().hex
        now = _utc_now()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO conversations (id, datapack_id, agent_id, run_id, title, metadata_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (conv_id, dp_id, agent_id or "meko_agent", conv_id, title, json.dumps(metadata or {}, ensure_ascii=False), now, now),
            )
        return {
            "id": conv_id,
            "datapack_id": dp_id,
            "agent_id": agent_id or "meko_agent",
            "user_id": "local_owner",
            "app_id": None,
            "run_id": conv_id,
            "title": title,
            "metadata": metadata or {},
            "created_at": now,
            "updated_at": now,
        }

    def conversation_add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        *,
        datapack_id: str = "",
        agent_id: str = "meko_agent",
    ) -> dict[str, Any]:
        dp_id = datapack_id or self.get_default_datapack_id()
        msg_id = str(uuid.uuid4())
        now = _utc_now()
        emb = _embed_text(content)
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO conversation_messages (id, conversation_id, datapack_id, agent_id, role, content, embedding_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (msg_id, conversation_id, dp_id, agent_id or "meko_agent", role, content, json.dumps(emb), now),
            )
            conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id))
        return {"status": "accepted", "message_id": msg_id, "conversation_id": conversation_id}

    def conversation_list(self, datapack_id: str = "", limit: int = 30) -> dict[str, Any]:
        dp_id = datapack_id or self.get_default_datapack_id()
        with self._conn() as conn:
            dp = conn.execute("SELECT datapack_name FROM datapacks WHERE datapack_id = ?", (dp_id,)).fetchone()
            rows = conn.execute(
                """
                SELECT c.*, (SELECT COUNT(*) FROM conversation_messages m WHERE m.conversation_id = c.id) AS message_count
                FROM conversations c
                WHERE c.datapack_id = ?
                ORDER BY c.updated_at DESC
                LIMIT ?
                """,
                (dp_id, limit),
            ).fetchall()
        return {
            "datapack_id": dp_id,
            "datapack_name": dp["datapack_name"] if dp else "",
            "conversations": [
                {
                    "id": r["id"],
                    "agent_id": r["agent_id"],
                    "title": r["title"],
                    "message_count": r["message_count"],
                    "metadata": json.loads(r["metadata_json"] or "{}"),
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                }
                for r in rows
            ],
        }

    def artifact_put(
        self,
        filename: str,
        content_bytes: bytes,
        *,
        content_type: str = "text/plain",
        datapack_id: str = "",
        agent_id: str = "meko_agent",
        conversation_id: str = "",
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        dp_id = datapack_id or self.get_default_datapack_id()
        content_hash = hashlib.sha256(content_bytes).hexdigest()
        b64 = base64.b64encode(content_bytes).decode("ascii")
        now = _utc_now()
        with self._conn() as conn:
            existing = conn.execute(
                "SELECT * FROM artifacts WHERE datapack_id = ? AND content_hash = ?",
                (dp_id, content_hash),
            ).fetchone()
            if existing:
                return {
                    "artifact_id": existing["artifact_id"],
                    "content_hash": existing["content_hash"],
                    "filename": existing["filename"],
                    "content_type": existing["content_type"],
                    "size_bytes": existing["size_bytes"],
                    "stored_in": "db",
                    "created_at": existing["created_at"],
                }
            art_id = str(uuid.uuid4())
            conn.execute(
                """
                INSERT INTO artifacts (
                    artifact_id, datapack_id, filename, content_type, content_hash,
                    size_bytes, content_base64, agent_id, conversation_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (art_id, dp_id, filename, content_type, content_hash, len(content_bytes), b64, agent_id, conversation_id, now),
            )
        ms = (time.perf_counter() - t0) * 1000
        self._record_call(
            "artifact_put",
            dp_id,
            agent_id,
            conversation_id,
            ms,
            query_text=filename,
            steps=[{"step": "store_artifact", "ms": round(ms, 2), "n": 1, "ids": [art_id]}],
        )
        return {
            "artifact_id": art_id,
            "content_hash": content_hash,
            "filename": filename,
            "content_type": content_type,
            "size_bytes": len(content_bytes),
            "stored_in": "db",
            "created_at": now,
        }

    def artifact_list(self, datapack_id: str = "") -> list[dict[str, Any]]:
        dp_id = datapack_id or self.get_default_datapack_id()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM artifacts WHERE datapack_id = ? ORDER BY created_at DESC LIMIT 50",
                (dp_id,),
            ).fetchall()
        out = []
        for r in rows:
            try:
                preview = base64.b64decode(r["content_base64"]).decode("utf-8", errors="replace")[:1200]
            except Exception:
                preview = ""
            out.append(
                {
                    "artifact_id": r["artifact_id"],
                    "filename": r["filename"],
                    "content_type": r["content_type"],
                    "content_hash": r["content_hash"],
                    "size_bytes": r["size_bytes"],
                    "agent_id": r["agent_id"],
                    "conversation_id": r["conversation_id"],
                    "created_at": r["created_at"],
                    "preview": preview,
                }
            )
        return out

    # ------------------------------------------------------------------
    # Context Gaps & Decision Trace 治理接口
    # ------------------------------------------------------------------
    def list_gaps(self, datapack_id: str = "") -> list[dict[str, Any]]:
        dp_id = datapack_id or self.get_default_datapack_id()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM context_gaps WHERE datapack_id = ? ORDER BY CASE state WHEN 'open' THEN 0 ELSE 1 END, last_at DESC",
                (dp_id,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "datapack_id": r["datapack_id"],
                "query_text": r["query_text"],
                "quality": r["quality"],
                "tool": r["tool"],
                "ask_count": r["ask_count"],
                "best_score": r["best_score"],
                "agents": json.loads(r["agents_json"] or "[]"),
                "conversations": json.loads(r["conversations_json"] or "[]"),
                "state": r["state"],
                "taught_memory_id": r["taught_memory_id"],
                "taught_text": r["taught_text"],
                "first_at": r["first_at"],
                "last_at": r["last_at"],
                "resolved_at": r["resolved_at"],
            }
            for r in rows
        ]

    def teach_gap(self, gap_id: str, teaching_text: str, promote: bool = True) -> dict[str, Any]:
        """一键教学补洞：写入记忆 + 可选晋升至共享知识库 + 立即重跑检索验证修复效果。"""
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM context_gaps WHERE id = ?", (gap_id,)).fetchone()
        if not row:
            return {"error": "not_found", "detail": "Context gap not found"}

        dp_id = row["datapack_id"]
        before_score = row["best_score"]
        added = self.memory_add(
            teaching_text,
            datapack_id=dp_id,
            agent_id="meko_web_ui",
            metadata={"source": "meko", "kind": "taught", "question": row["query_text"][:300]},
        )
        mem_id = added["results"][0]["id"]
        if promote:
            self.memory_promote([mem_id], datapack_id=dp_id, agent_id="meko_web_ui")

        # 立即使用原始查询重跑 context_search，产出“补洞前后”实测对比
        recheck = self.context_search(
            row["query_text"],
            datapack_id=dp_id,
            agent_id="verification-agent",
            conversation_id="gap-verify",
        )
        after_mem = max((m["score"] for m in recheck["results"]["memory"]), default=0.0)
        after_kb = max((k["rerank_score"] for k in recheck["results"]["knowledge_base"]), default=0.0)
        after_score = max(after_mem, after_kb)

        now = _utc_now()
        with self._conn() as conn:
            conn.execute(
                """
                UPDATE context_gaps
                SET state = 'taught', taught_memory_id = ?, taught_text = ?,
                    best_score = ?, resolved_at = ?
                WHERE id = ?
                """,
                (mem_id, teaching_text, after_score, now, gap_id),
            )
        return {
            "gap_id": gap_id,
            "memory_id": mem_id,
            "promoted": promote,
            "before_score": before_score,
            "after_score": after_score,
            "quality_after": recheck["quality"],
            "recheck_results": recheck,
        }

    def list_call_log(self, datapack_id: str = "", limit: int = 80) -> list[dict[str, Any]]:
        """返回完整决策溯源瀑布流（用于 2 分钟 Decision Trace 审计）。"""
        dp_id = datapack_id or self.get_default_datapack_id()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM call_log WHERE datapack_id = ? ORDER BY created_at DESC LIMIT ?",
                (dp_id, limit),
            ).fetchall()
            mem_map = {
                r["id"]: {"agent_id": r["agent_id"], "content": r["content"][:180], "promoted": bool(r["promoted"])}
                for r in conn.execute("SELECT id, agent_id, content, promoted FROM memories WHERE datapack_id = ?", (dp_id,)).fetchall()
            }
            kb_map = {
                r["id"]: {"filename": r["filename"], "content": r["chunk_text"][:180]}
                for r in conn.execute("SELECT id, filename, chunk_text FROM kb_chunks WHERE datapack_id = ?", (dp_id,)).fetchall()
            }

        out = []
        for r in rows:
            steps = json.loads(r["steps_json"] or "[]")
            evidence = []
            for st in steps:
                for eid in st.get("ids", []):
                    if eid in mem_map:
                        evidence.append({"type": "memory", "id": eid, **mem_map[eid]})
                    elif eid in kb_map:
                        evidence.append({"type": "knowledge", "id": eid, **kb_map[eid]})
            out.append(
                {
                    "id": r["id"],
                    "created_at": r["created_at"],
                    "tool": r["tool"],
                    "agent_id": r["agent_id"],
                    "conversation_id": r["conversation_id"],
                    "ok": bool(r["ok"]),
                    "error_code": r["error_code"],
                    "duration_ms": r["duration_ms"],
                    "memory_count": r["memory_count"],
                    "kb_count": r["kb_count"],
                    "conv_count": r["conv_count"],
                    "high_matches": r["high_matches"],
                    "mid_matches": r["mid_matches"],
                    "low_matches": r["low_matches"],
                    "tokens_sent": r["tokens_sent"],
                    "tokens_saved": r["tokens_saved"],
                    "tokens_if_raw": r["tokens_if_raw"],
                    "query_text": r["query_text"],
                    "steps": steps,
                    "evidence": evidence,
                    "location": r["location"],
                }
            )
        return out

    def list_kb_chunks(self, datapack_id: str = "") -> list[dict[str, Any]]:
        dp_id = datapack_id or self.get_default_datapack_id()
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT id, document_id, filename, chunk_text, metadata_json, created_at FROM kb_chunks WHERE datapack_id = ? ORDER BY created_at DESC LIMIT 80",
                (dp_id,),
            ).fetchall()
        return [
            {
                "id": r["id"],
                "document_id": r["document_id"],
                "filename": r["filename"],
                "chunk_text": r["chunk_text"],
                "metadata": json.loads(r["metadata_json"] or "{}"),
                "created_at": r["created_at"],
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # 高级记忆治理：冲突检测 (Conflict Detection) 与版本取代 (Supersede)
    # ------------------------------------------------------------------
    def detect_memory_conflicts(self, candidate_text: str, datapack_id: str = "") -> list[dict[str, Any]]:
        """
        检测候选记忆是否与 Datapack 中已有记忆存在策略/数值冲突：
        1) 检索语义高度相关 (score >= 0.48) 的既有记忆；
        2) 比对极性词（never/banned/must not vs always/allow/enable）或关键数值参数差异；
        3) 返回潜在冲突列表，帮助团队在污染共享记忆前进行治理。
        """
        dp_id = datapack_id or self.get_default_datapack_id()
        hits = self.memory_search(candidate_text, datapack_id=dp_id, limit=5, record_log=False)["results"]

        neg_words = ("never", "ban", "banned", "forbid", "forbidden", "must not", "disable", "fail-closed", "reject", "do not")
        pos_words = ("always", "allow", "enable", "enabled", "fail-open", "permit", "use ")
        num_re = re.compile(r"\b\d+(?:\.\d+)?\s*(?:ms|s|sec|seconds|min|minutes|h|hours|days|req/min|rps|kb|mb|%)?\b", re.I)

        cand_low = candidate_text.lower()
        cand_neg = any(w in cand_low for w in neg_words)
        cand_pos = any(w in cand_low for w in pos_words)
        cand_nums = {m.strip().lower() for m in num_re.findall(candidate_text) if len(m.strip()) >= 2}

        conflicts: list[dict[str, Any]] = []
        for h in hits:
            if h["score"] < 0.45:
                continue
            meta = h.get("metadata") or {}
            if meta.get("status") == "superseded":
                continue
            old_text = h["memory"]
            old_low = old_text.lower()
            old_neg = any(w in old_low for w in neg_words)
            old_pos = any(w in old_low for w in pos_words)
            old_nums = {m.strip().lower() for m in num_re.findall(old_text) if len(m.strip()) >= 2}

            reasons: list[str] = []
            if (cand_neg and not old_neg and old_pos) or (old_neg and not cand_neg and cand_pos):
                reasons.append("Policy polarity contradiction (prohibit vs allow)")
            if cand_nums and old_nums and cand_nums != old_nums and not (cand_nums <= old_nums):
                reasons.append(f"Parameter drift ({', '.join(sorted(old_nums)[:3])} vs {', '.join(sorted(cand_nums)[:3])})")
            if not reasons and h["score"] >= 0.72 and candidate_text.strip() != old_text.strip():
                reasons.append("High semantic overlap — possible update or duplicate invariant")

            if reasons:
                conflicts.append(
                    {
                        "existing_memory_id": h["id"],
                        "existing_agent_id": h["agent_id"],
                        "existing_text": old_text,
                        "promoted": bool(h.get("promoted")),
                        "similarity_score": h["score"],
                        "reasons": reasons,
                    }
                )
        return conflicts

    def supersede_memory(
        self,
        old_memory_id: str,
        new_text: str,
        *,
        datapack_id: str = "",
        agent_id: str = "gemini-reviewer",
        promote_new: bool = True,
    ) -> dict[str, Any]:
        """用经核验的新规范安全取代旧记忆：旧记忆标记 superseded 并移出共享 KB，新记忆继承版本链并晋升。"""
        dp_id = datapack_id or self.get_default_datapack_id()
        now = _utc_now()
        with self._conn() as conn:
            old_row = conn.execute("SELECT * FROM memories WHERE id = ? AND datapack_id = ?", (old_memory_id, dp_id)).fetchone()
            if not old_row:
                return {"error": "not_found", "detail": "Old memory not found"}
            old_meta = json.loads(old_row["metadata_json"] or "{}")

        added = self.memory_add(
            new_text,
            datapack_id=dp_id,
            agent_id=agent_id,
            metadata={
                "category": old_meta.get("category", "governance"),
                "severity": old_meta.get("severity", "high"),
                "supersedes": old_memory_id,
                "status": "active",
            },
        )
        new_id = added["results"][0]["id"]
        if promote_new:
            self.memory_promote([new_id], datapack_id=dp_id, agent_id=agent_id)

        old_meta["status"] = "superseded"
        old_meta["superseded_by"] = new_id
        old_meta["superseded_at"] = now
        with self._conn() as conn:
            conn.execute(
                "UPDATE memories SET promoted = 0, metadata_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(old_meta, ensure_ascii=False), now, old_memory_id),
            )
            # 同步清理旧记忆在共享知识库里的过期切片，避免污染下游 Agent 召回
            conn.execute(
                "DELETE FROM kb_chunks WHERE datapack_id = ? AND filename = ?",
                (dp_id, f"promoted:{old_memory_id[:8]}.md"),
            )
        return {
            "status": "superseded",
            "old_memory_id": old_memory_id,
            "new_memory_id": new_id,
            "promoted_new": promote_new,
        }

    def reset_all_data(self) -> None:
        """清空全部表并重建空结构，用于一键恢复干净演示初始态（录屏重录神器）。"""
        with self._conn() as conn:
            conn.executescript(
                """
                DELETE FROM datapacks;
                DELETE FROM memories;
                DELETE FROM kb_chunks;
                DELETE FROM conversations;
                DELETE FROM conversation_messages;
                DELETE FROM artifacts;
                DELETE FROM call_log;
                DELETE FROM context_gaps;
                DELETE FROM memories_fts;
                DELETE FROM kb_fts;
                """
            )
