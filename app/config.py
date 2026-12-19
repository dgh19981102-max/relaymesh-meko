# -*- coding: utf-8 -*-
"""运行时配置管理：支持无缝切换本地内置 Meko 兼容引擎、本地 Meko 二进制与 Meko Cloud，并支持可选 OpenAI 兼容 LLM（如 SCNet）。"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from dotenv import load_dotenv

# 项目根目录与数据目录
BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(parents=True, exist_ok=True)

load_dotenv(BASE_DIR / ".env")


@dataclass
class RuntimeConfig:
    """运行期可变配置，允许在前端设置面板热切换 Meko 连接模式与 LLM 参数。"""

    # Meko 接入模式: "local_engine"（内置兼容引擎） | "meko_local"（本机 127.0.0.1:7777） | "meko_cloud"（云端 mcp.mekodata.ai）
    meko_mode: str = os.getenv("MEKO_MODE", "local_engine")
    meko_mcp_url: str = os.getenv("MEKO_MCP_URL", "https://mcp.mekodata.ai/mcp")
    meko_api_key: str = os.getenv("MEKO_API_KEY", "")
    meko_datapack_id: str = os.getenv("MEKO_DATAPACK_ID", "")

    # 本地 SQLite 数据库路径
    db_path: str = os.getenv("RELAYMESH_DB_PATH", str(DATA_DIR / "relaymesh_meko.db"))

    # 可选大模型配置（支持 SCNet https://api.scnet.ai/api/llm/v1 或任意 OpenAI 兼容端点）
    llm_base_url: str = os.getenv("LLM_BASE_URL", "https://api.scnet.ai/api/llm/v1")
    llm_api_key: str = os.getenv("LLM_API_KEY", "")
    llm_model: str = os.getenv("LLM_MODEL", "gemini-4-neon")

    # 服务监听端口
    host: str = os.getenv("RELAYMESH_HOST", "127.0.0.1")
    port: int = int(os.getenv("RELAYMESH_PORT", "8765"))

    def public_view(self) -> dict:
        """返回脱敏后的配置视图，绝不向前端泄露完整 API Key。"""
        return {
            "meko_mode": self.meko_mode,
            "meko_mcp_url": self.meko_mcp_url,
            "meko_key_configured": bool(self.meko_api_key.strip()),
            "meko_key_hint": f"...{self.meko_api_key[-4:]}" if len(self.meko_api_key) >= 8 else "",
            "meko_datapack_id": self.meko_datapack_id,
            "llm_base_url": self.llm_base_url,
            "llm_model": self.llm_model,
            "llm_key_configured": bool(self.llm_api_key.strip()),
            "llm_key_hint": f"...{self.llm_api_key[-4:]}" if len(self.llm_api_key) >= 8 else "",
        }


config = RuntimeConfig()
