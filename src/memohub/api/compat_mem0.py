"""/compat/mem0/v1/memories compatibility router (add / search / delete)."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from memohub.models import RecallRequest, RequestContext, RetainRequest

router = APIRouter(prefix="/compat/mem0/v1", tags=["mem0-compat"])


class Mem0AddPayload(BaseModel):
    messages: list[dict[str, Any]] | str
    user_id: str | None = None
    agent_id: str | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class Mem0SearchPayload(BaseModel):
    query: str
    user_id: str | None = None
    agent_id: str | None = None
    limit: int = 10


def build_mem0_router(get_engine_dep, get_ctx_dep) -> APIRouter:
    @router.post("/memories")
    async def add_memories(
        payload: Mem0AddPayload,
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
    ) -> dict[str, Any]:
        text = (
            payload.messages
            if isinstance(payload.messages, str)
            else "\n".join(
                f"{m.get('role', 'user')}: {m.get('content', '')}" for m in payload.messages
            )
        )
        space_id = f"personal:{payload.user_id or ctx.user_id}"
        res = await engine.retain(
            ctx,
            space_id,
            RetainRequest(content=text, subject_id=payload.user_id, metadata=payload.metadata),
        )
        return {
            "results": [
                {"id": res.source_id, "event": "ACCEPTED", "operation_id": res.operation_id}
            ]
        }

    @router.post("/memories/search")
    async def search_memories(
        payload: Mem0SearchPayload,
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
    ) -> dict[str, Any]:
        space_id = f"personal:{payload.user_id or ctx.user_id}"
        res = await engine.recall(
            ctx,
            space_id,
            RecallRequest(query=payload.query, subject_id=payload.user_id, top_k=payload.limit),
        )
        return {
            "results": [
                {
                    "id": item.id,
                    "memory": item.text,
                    "uri": item.uri_path,
                    "metadata": {
                        "visibility": item.visibility.value,
                        "valid_from": item.valid_from.isoformat(),
                    },
                }
                for item in res.items
            ]
        }

    return router
