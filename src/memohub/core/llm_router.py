"""OpenAI-compatible router for required Cloud Small LLM & Commercial Embedding."""

from typing import Any

import httpx

from memohub.config import Settings


class ModelRouter:
    """Unified client for cloud small LLM (extraction) + commercial Embedding."""

    def __init__(self, cfg: Settings) -> None:
        self.cfg = cfg

    async def embed(self, texts: list[str]) -> list[list[float]]:
        if not self.cfg.embedding_api_key:
            # Skeleton guard: fail fast in real execution once configured
            return [[0.0] * self.cfg.embedding_dim for _ in texts]

        url = f"{self.cfg.embedding_base_url.rstrip('/')}/embeddings"
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await client.post(
                url,
                headers={"Authorization": f"Bearer {self.cfg.embedding_api_key}"},
                json={"model": self.cfg.embedding_model, "input": texts},
            )
            resp.raise_for_status()
            data = resp.json()["data"]
            return [row["embedding"] for row in data]

    async def extract_facts_and_profile(
        self,
        conversation_text: str,
        existing_indexed_facts: list[tuple[int, str]],
    ) -> dict[str, Any]:
        """Extract atomic facts + conflict decisions (UUID->int mapping anti-hallucination)."""
        if not self.cfg.llm_api_key:
            return {
                "add": [],
                "invalidate_indices": [],
                "profile_static": [],
                "profile_dynamic": [],
            }

        # TODO(Week 1): implement structured JSON extraction prompt (DeepSeek/Qwen compatible)
        return {
            "add": [],
            "invalidate_indices": [],
            "profile_static": [],
            "profile_dynamic": [],
        }
