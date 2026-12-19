# -*- coding: utf-8 -*-
"""RelayMesh 一键启动入口：运行后访问 http://127.0.0.1:8765 即可体验全部功能。"""

from __future__ import annotations

import uvicorn

from app.config import config


def main() -> None:
    print(f"[RelayMesh] Starting Meko Shared-Memory Studio on http://{config.host}:{config.port}")
    print(f"[RelayMesh] Native MCP endpoint ready at       http://{config.host}:{config.port}/mcp")
    uvicorn.run("app.main:app", host=config.host, port=config.port, reload=False, log_level="info")


if __name__ == "__main__":
    main()
