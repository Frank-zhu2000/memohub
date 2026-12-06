"""Dual-mode configuration for MemoHub (Personal SQLite vs. Team/Infra PostgreSQL)."""

from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MEMOHUB_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    mode: Literal["personal", "team"] = "personal"
    host: str = "127.0.0.1"
    port: int = 8765

    # Personal storage
    sqlite_path: str = "./data/memohub.db"
    md_export_dir: str = "./data/markdown_view"
    enable_md_projection: bool = True

    # Team / Infra storage
    postgres_dsn: str = "postgresql://memohub:memohub@127.0.0.1:5432/memohub"
    api_key: str = ""
    webhook_signing_secret: str = ""

    # Required Cloud Small LLM & Embedding (no vector-less fallback)
    llm_base_url: str = "https://api.deepseek.com/v1"
    llm_api_key: str = ""
    llm_model: str = "deepseek-chat"
    llm_timeout_s: float = Field(default=90.0, gt=0.0)
    llm_reasoning_effort: str = ""

    embedding_base_url: str = "https://api.siliconflow.cn/v1"
    embedding_api_key: str = ""
    embedding_model: str = "BAAI/bge-m3"
    embedding_dim: int = 1024
    embedding_timeout_s: float = Field(default=30.0, gt=0.0)

    # Optional Independent Fixed Judge (--live --judge; never falls back to llm_*)
    judge_base_url: str = ""
    judge_api_key: str = ""
    judge_model: str = ""
    judge_timeout_s: float = Field(default=60.0, gt=0.0)

    # Optional Cloud Rerank (v0.3-M1; disabled by default, fail-fast when enabled)
    enable_rerank: bool = False
    rerank_base_url: str = ""
    rerank_api_key: str = ""
    rerank_model: str = ""
    rerank_timeout_s: float = Field(default=15.0, gt=0.0)

    # Optional Decision Small Model (v1.1-M2; reuses llm_* when unset, fail-fast on missing key)
    decision_model_base_url: str = ""
    decision_model_api_key: str = ""
    decision_model_name: str = ""
    decision_model_timeout_s: float = Field(default=30.0, gt=0.0)

    # Pipeline tuning
    buffer_turns: int = 5
    buffer_flush_interval_s: float = 30.0
    default_recall_budget_tokens: int = 2048
    recall_timeout_ms: int = 500
    block_prompt_injection: bool = True
    prompt_version: str = "v1"

    # Dream Consolidation (v0.3-M2; background loop disabled by default)
    dream_interval_s: float = Field(default=0.0, ge=0.0)
    dream_min_facts: int = Field(default=3, ge=2)
    dream_decay_half_life_days: float = Field(default=30.0, gt=0.0)

    # Tool-log symbolic offloading (v0.3-M4)
    offload_threshold_chars: int = Field(default=8000, ge=256)

    # Enterprise Redis Hot Cache & Distributed Lock (v1.0-M1; opt-in, fail-fast when enabled)
    enable_redis: bool = False
    redis_url: str = ""
    redis_cache_ttl_s: int = Field(default=120, ge=1)
    redis_lock_ttl_ms: int = Field(default=30000, ge=500)

    # Enterprise Envelope KMS & S3/MinIO Cold Archive (v1.0-M1; opt-in, fail-fast when enabled)
    kms_provider: Literal["local", "http"] = "local"
    kms_master_key: str = ""
    kms_key_id: str = "master-v1"
    kms_http_url: str = ""
    kms_http_token: str = ""
    kms_timeout_s: float = Field(default=10.0, gt=0.0)

    enable_archive: bool = False
    archive_s3_endpoint: str = ""
    archive_s3_region: str = "us-east-1"
    archive_s3_bucket: str = ""
    archive_s3_access_key: str = ""
    archive_s3_secret_key: str = ""
    archive_s3_prefix: str = "memohub"
    archive_s3_path_style: bool = True
    archive_after_days: int = Field(default=30, ge=0)
    archive_timeout_s: float = Field(default=30.0, gt=0.0)

    # Enterprise Right-to-be-Forgotten Deletion Certificate Signing (v1.0-M2)
    erasure_cert_signing_key: str = ""

    # Enterprise Tenant Quotas & Model Pricing (v1.0-M3)
    model_pricing_json: str = ""

    # Optional Zero-Overhead OTLP / Langfuse Tracing (v1.1-M3; disabled by default)
    enable_otel: bool = False
    otel_exporter_otlp_endpoint: str = ""
    otel_service_name: str = "memohub"
    otel_headers_json: str = ""
    otel_timeout_s: float = Field(default=3.0, gt=0.0)

    # Multimodal Attachments & Pluggable Pure-HTTP Parsers (v1.2-M1)
    attachment_dir: str = "./data/attachments"
    attachment_max_bytes: int = Field(default=25 * 1024 * 1024, ge=1024)
    attachment_async_threshold_bytes: int = Field(default=2 * 1024 * 1024, ge=1024)

    vlm_base_url: str = ""
    vlm_api_key: str = ""
    vlm_model: str = ""
    vlm_timeout_s: float = Field(default=60.0, gt=0.0)

    mineru_mode: Literal["cloud_v4", "self_hosted"] = "cloud_v4"
    mineru_base_url: str = "https://mineru.net/api/v4"
    mineru_api_key: str = ""
    mineru_timeout_s: float = Field(default=120.0, gt=0.0)
    mineru_poll_interval_s: float = Field(default=2.0, gt=0.0)

    asr_mode: Literal["openai", "dashscope"] = "openai"
    asr_base_url: str = ""
    asr_api_key: str = ""
    asr_model: str = ""
    asr_timeout_s: float = Field(default=120.0, gt=0.0)
    asr_poll_interval_s: float = Field(default=2.0, gt=0.0)


settings = Settings()
