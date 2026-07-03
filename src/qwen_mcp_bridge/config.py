"""환경 변수 로딩."""
from __future__ import annotations
from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    vllm_base_url: str = "http://localhost:8016/v1"
    vllm_api_key: str = "unused"
    vllm_model: str = "sakamakismile/Qwen3.6-35B-A3B-NVFP4"

    urban_mcp_root: str = "/home/akidor/urban_mcp"

    bind_host: str = "0.0.0.0"
    bind_port: int = 8090

    max_tool_iterations: int = 12
    vllm_timeout: float = 120.0
    mcp_tool_timeout: float = 60.0
    mcp_tool_result_max_bytes: int = 16384

    # latency 레버. thinking은 A/B 검증 후 intent_conditional 채택(단순 질의 ~2× 단축);
    # scoping·max_tokens는 회귀/미검증으로 OFF 유지.
    tool_scoping: str = "off"          # "off" | "intent"
    default_max_tokens: int = 0        # 0 = 무제한(주입 안 함)
    thinking_mode: str = "intent_conditional"   # "always_on" | "intent_conditional" | "off"

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
