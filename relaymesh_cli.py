# -*- coding: utf-8 -*-
"""
RelayMesh CLI — 可直接放入 GitHub Actions / 开发者终端的 Meko 共享记忆与 PR Guard 工具。
示例用法:
  python relaymesh_cli.py mcp-ping
  python relaymesh_cli.py search "YugabyteDB 40001 retry policy"
  python relaymesh_cli.py add --agent claude-code --promote "Never use HS256 in production."
  python relaymesh_cli.py guard --file services/checkout/ledger.py --diff-file patch.diff
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import httpx


def _base(args) -> str:
    return args.url.rstrip("/")


def cmd_mcp_ping(args) -> int:
    resp = httpx.post(
        f"{_base(args)}/mcp",
        headers={"Accept": "application/json, text/event-stream"},
        json={"jsonrpc": "2.0", "id": "cli-1", "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
        timeout=15.0,
    )
    resp.raise_for_status()
    print(json.dumps(resp.json(), indent=2, ensure_ascii=False))
    return 0


def cmd_search(args) -> int:
    resp = httpx.post(
        f"{_base(args)}/mcp",
        headers={"Accept": "application/json, text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": "cli-search",
            "method": "tools/call",
            "params": {"name": "context_search", "arguments": {"query": args.query, "agent_id": args.agent, "limit": args.limit}},
        },
        timeout=20.0,
    )
    resp.raise_for_status()
    raw = resp.json()["result"]["structuredContent"]["result"]
    data = json.loads(raw)
    ts = data.get("token_savings", {})
    print(f"[RelayMesh MCP] Quality={data.get('quality')} | Saved={ts.get('saved_pct', 0)}% ({ts.get('tokens_saved', 0)} tokens) | Latency={data.get('latency_ms')}ms")
    for m in (data.get("results") or {}).get("memory", []):
        print(f"  [MEM {m['score']}] ({m['agent_id']}) {m['memory']}")
    for k in (data.get("results") or {}).get("knowledge_base", []):
        print(f"  [KB  {k['rerank_score']}] ({k.get('filename', 'KB')}) {k['chunk_text'][:160]}...")
    return 0


def cmd_add(args) -> int:
    resp = httpx.post(
        f"{_base(args)}/api/memory/add",
        json={"agent_id": args.agent, "content": args.text, "promote": args.promote},
        timeout=20.0,
    )
    resp.raise_for_status()
    data = resp.json()
    print(json.dumps(data, indent=2, ensure_ascii=False))
    return 0


def cmd_guard(args) -> int:
    diff_text = Path(args.diff_file).read_text(encoding="utf-8") if args.diff_file else sys.stdin.read()
    resp = httpx.post(
        f"{_base(args)}/api/pr-guard/review",
        json={"filename": args.file, "author_agent": args.agent, "diff": diff_text},
        timeout=30.0,
    )
    resp.raise_for_status()
    data = resp.json()
    print(f"[RelayMesh PR Guard] Verdict: {data['verdict']} | Findings: {data['total_findings']} ({data['critical_count']} CRITICAL) | Tokens Saved: {data['saved_pct']}%")
    for f in data["findings"]:
        print(f"  Line {f['line']} [{f['severity']}] {f['title']}")
        print(f"    Meko Citation ({f['meko_citation']['score']}): {f['meko_citation']['source']}")
        print(f"    Fix: {f['fix_hint']}")
    return 2 if data["verdict"] == "BLOCKED" else 0


def main() -> int:
    parser = argparse.ArgumentParser(description="RelayMesh CLI for YugabyteDB Meko MCP")
    parser.add_argument("--url", default="http://127.0.0.1:8765", help="RelayMesh base URL")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_ping = sub.add_parser("mcp-ping", help="Verify Streamable HTTP /mcp handshake")
    p_ping.set_defaults(func=cmd_mcp_ping)

    p_search = sub.add_parser("search", help="Run Meko context_search over /mcp")
    p_search.add_argument("query")
    p_search.add_argument("--agent", default="cli-agent")
    p_search.add_argument("--limit", type=int, default=4)
    p_search.set_defaults(func=cmd_search)

    p_add = sub.add_parser("add", help="Save a memory (with conflict check & optional promote)")
    p_add.add_argument("text")
    p_add.add_argument("--agent", default="claude-code")
    p_add.add_argument("--promote", action="store_true")
    p_add.set_defaults(func=cmd_add)

    p_guard = sub.add_parser("guard", help="Gate a PR diff against Meko shared memory (returns exit 2 if BLOCKED)")
    p_guard.add_argument("--file", default="submitted_patch.py")
    p_guard.add_argument("--agent", default="cursor-agent")
    p_guard.add_argument("--diff-file", default="")
    p_guard.set_defaults(func=cmd_guard)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
