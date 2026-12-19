# Meko Datapack — RelayMesh

This repository follows the YugabyteDB Meko agent-first convention.
Before modifying code or opening a PR, every coding agent (Claude Code, Cursor, Gemini CLI, Codex) should query the shared Meko datapack using `context_search`, and promote verified invariants with `memory_promote`.

| Datapack | Scope | MCP Endpoint |
|---|---|---|
| `acme-distributed-platform` | Shared architectural ADRs, incident gotchas, decision traces, and cross-agent handoff artifacts | `https://mcp.mekodata.ai/mcp` (or `http://127.0.0.1:8765/mcp` locally) |
