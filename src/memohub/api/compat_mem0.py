"""Thin Mem0 v1 / SDK v3 compatibility router delegating exclusively to MemoHubEngine."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from memohub.exceptions import InvalidInputError
from memohub.models import (
    MemoryItem,
    MemoryRevision,
    RecallRequest,
    RequestContext,
    RetainRequest,
)


class Mem0AddPayload(BaseModel):
    messages: list[dict[str, Any]] | str
    user_id: str | None = None
    agent_id: str | None = None
    space_id: str | None = None
    filters: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None


class Mem0SearchPayload(BaseModel):
    query: str
    user_id: str | None = None
    agent_id: str | None = None
    space_id: str | None = None
    filters: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None
    limit: int = 10
    top_k: int | None = None
    as_of: datetime | None = None


class Mem0ListPayload(BaseModel):
    user_id: str | None = None
    agent_id: str | None = None
    space_id: str | None = None
    filters: dict[str, Any] | None = None
    metadata: dict[str, Any] | None = None
    uri_prefix: str = "mem://"
    as_of: datetime | None = None
    page: int | None = Field(default=None, ge=1)
    page_size: int | None = Field(default=None, ge=1, le=500)


def _validate_non_blank(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        raise InvalidInputError(f"Invalid {field_name}: must not be blank")
    return cleaned


def _extract_filter_entity(filters: dict[str, Any] | None, key: str) -> str | None:
    """Recursively extract a non-blank entity ID from flat or Mem0 v2/v3 AND/OR filters."""
    if not filters:
        return None
    if key in filters:
        raw = filters[key]
        if raw is not None:
            if isinstance(raw, str):
                return _validate_non_blank(raw, key)
            if isinstance(raw, dict) and isinstance(raw.get("eq"), str):
                return _validate_non_blank(raw["eq"], key)
            raise InvalidInputError(f"Unsupported filter value for {key}")
    for branch_key in ("AND", "OR", "and", "or"):
        branch = filters.get(branch_key)
        if isinstance(branch, list):
            for sub in branch:
                if isinstance(sub, dict):
                    found = _extract_filter_entity(sub, key)
                    if found is not None:
                        return found
    return None


def _resolve_space_id(
    ctx: RequestContext,
    user_id: str | None,
    metadata: dict[str, Any] | None = None,
    explicit_space_id: str | None = None,
) -> str:
    cleaned_explicit = _validate_non_blank(explicit_space_id, "space_id")
    if cleaned_explicit is not None:
        return cleaned_explicit
    if metadata:
        meta_space = metadata.get("space_id")
        if isinstance(meta_space, str) and meta_space.strip():
            return meta_space.strip()
    target_user = _validate_non_blank(user_id, "user_id") or ctx.user_id
    return f"personal:{target_user}"


def _format_mem0_item(item: MemoryItem) -> dict[str, Any]:
    return {
        "id": item.id,
        "memory": item.text,
        "uri": item.uri_path,
        "user_id": item.user_id,
        "agent_id": item.agent_id,
        "hash": item.content_hash,
        "created_at": item.recorded_at.isoformat(),
        "updated_at": (item.expired_at or item.recorded_at).isoformat(),
        "metadata": {
            "visibility": item.visibility.value,
            "fact_type": item.fact_type.value,
            "valid_from": item.valid_from.isoformat(),
            "valid_to": item.valid_to.isoformat() if item.valid_to is not None else None,
            "confidence": item.confidence,
            "proof_count": item.proof_count,
            "status": item.status.value,
        },
    }


def _format_mem0_revision(rev: MemoryRevision) -> dict[str, Any]:
    before_text = rev.before_json.get("text") if isinstance(rev.before_json, dict) else None
    after_text = rev.after_json.get("text") if isinstance(rev.after_json, dict) else None
    return {
        "id": rev.id,
        "memory_id": rev.memory_id,
        "action": rev.action,
        "event": rev.action,
        "reason": rev.reason,
        "actor_id": rev.actor_id,
        "old_memory": before_text,
        "new_memory": after_text,
        "before": rev.before_json,
        "after": rev.after_json,
        "created_at": rev.created_at.isoformat(),
    }


def _paginate_results(
    formatted: list[dict[str, Any]],
    page: int | None,
    page_size: int | None,
) -> dict[str, Any]:
    if page is None and page_size is None:
        return {"results": formatted}
    eff_page = page if page is not None else 1
    eff_page_size = page_size if page_size is not None else 100
    total = len(formatted)
    start = (eff_page - 1) * eff_page_size
    end = start + eff_page_size
    next_link = f"?page={eff_page + 1}&page_size={eff_page_size}" if end < total else None
    prev_link = f"?page={eff_page - 1}&page_size={eff_page_size}" if eff_page > 1 else None
    return {
        "count": total,
        "next": next_link,
        "previous": prev_link,
        "results": formatted[start:end],
    }


def _resolve_target_entities(
    user_id: str | None,
    agent_id: str | None,
    space_id: str | None,
    filters: dict[str, Any] | None,
) -> tuple[str | None, str | None, str | None]:
    explicit_user = _validate_non_blank(user_id, "user_id")
    filter_user = _extract_filter_entity(filters, "user_id")
    explicit_agent = _validate_non_blank(agent_id, "agent_id")
    filter_agent = _extract_filter_entity(filters, "agent_id")
    explicit_space = _validate_non_blank(space_id, "space_id")
    filter_space = _extract_filter_entity(filters, "space_id")
    return (
        explicit_user or filter_user,
        explicit_agent or filter_agent,
        explicit_space or filter_space,
    )


def build_mem0_router(get_engine_dep, get_ctx_dep) -> APIRouter:
    router = APIRouter(prefix="/compat/mem0", tags=["mem0-compat"])

    async def _do_add(
        payload: Mem0AddPayload, engine: Any, ctx: RequestContext
    ) -> dict[str, Any]:
        target_user, _, explicit_space = _resolve_target_entities(
            payload.user_id, payload.agent_id, payload.space_id, payload.filters
        )
        meta = dict(payload.metadata or {})
        space_id = _resolve_space_id(ctx, target_user, meta, explicit_space)
        text = (
            payload.messages
            if isinstance(payload.messages, str)
            else "\n".join(
                f"{m.get('role', 'user')}: {m.get('content', '')}" for m in payload.messages
            )
        )
        res = await engine.retain(
            ctx,
            space_id,
            RetainRequest(content=text, subject_id=target_user, metadata=meta),
        )
        return {
            "results": [
                {"id": res.source_id, "event": "ACCEPTED", "operation_id": res.operation_id}
            ]
        }

    async def _do_search(
        payload: Mem0SearchPayload, engine: Any, ctx: RequestContext
    ) -> dict[str, Any]:
        target_user, target_agent, explicit_space = _resolve_target_entities(
            payload.user_id, payload.agent_id, payload.space_id, payload.filters
        )
        space_id = _resolve_space_id(ctx, target_user, payload.metadata, explicit_space)
        effective_top_k = payload.top_k if payload.top_k is not None else payload.limit
        res = await engine.recall(
            ctx,
            space_id,
            RecallRequest(
                query=payload.query,
                subject_id=target_user,
                top_k=effective_top_k,
                include_profile=False,
                as_of=payload.as_of,
            ),
        )
        items = res.items
        if target_agent is not None:
            items = [item for item in items if item.agent_id == target_agent]
        return {"results": [_format_mem0_item(item) for item in items]}

    async def _do_list(
        engine: Any,
        ctx: RequestContext,
        *,
        user_id: str | None,
        agent_id: str | None,
        space_id: str | None,
        filters: dict[str, Any] | None,
        metadata: dict[str, Any] | None,
        uri_prefix: str,
        as_of: datetime | None,
        page: int | None,
        page_size: int | None,
    ) -> dict[str, Any]:
        target_user, target_agent, explicit_space = _resolve_target_entities(
            user_id, agent_id, space_id, filters
        )
        resolved_space = _resolve_space_id(ctx, target_user, metadata, explicit_space)
        items = await engine.list_memories(ctx, resolved_space, uri_prefix=uri_prefix, as_of=as_of)
        if target_user is not None:
            items = [item for item in items if item.user_id == target_user]
        if target_agent is not None:
            items = [item for item in items if item.agent_id == target_agent]
        return _paginate_results([_format_mem0_item(item) for item in items], page, page_size)

    @router.get("/v1/ping")
    @router.get("/v1/ping/", include_in_schema=False)
    async def ping(ctx: Annotated[RequestContext, Depends(get_ctx_dep)]) -> dict[str, str]:
        return {
            "status": "ok",
            "user_email": ctx.user_id,
            "org_id": ctx.tenant_id,
            "project_id": f"personal:{ctx.user_id}",
        }

    @router.post("/v1/memories")
    @router.post("/v1/memories/", include_in_schema=False)
    @router.post("/v3/memories/add")
    @router.post("/v3/memories/add/", include_in_schema=False)
    async def add_memories(
        payload: Mem0AddPayload,
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
    ) -> dict[str, Any]:
        return await _do_add(payload, engine, ctx)

    @router.post("/v1/memories/search")
    @router.post("/v1/memories/search/", include_in_schema=False)
    @router.post("/v3/memories/search")
    @router.post("/v3/memories/search/", include_in_schema=False)
    async def search_memories(
        payload: Mem0SearchPayload,
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
    ) -> dict[str, Any]:
        return await _do_search(payload, engine, ctx)

    @router.get("/v1/memories")
    @router.get("/v1/memories/", include_in_schema=False)
    async def list_memories_v1(
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
        user_id: Annotated[str | None, Query()] = None,
        agent_id: Annotated[str | None, Query()] = None,
        space_id: Annotated[str | None, Query()] = None,
        uri_prefix: Annotated[str, Query()] = "mem://",
        as_of: Annotated[datetime | None, Query()] = None,
        page: Annotated[int | None, Query(ge=1)] = None,
        page_size: Annotated[int | None, Query(ge=1, le=500)] = None,
    ) -> dict[str, Any]:
        return await _do_list(
            engine,
            ctx,
            user_id=user_id,
            agent_id=agent_id,
            space_id=space_id,
            filters=None,
            metadata=None,
            uri_prefix=uri_prefix,
            as_of=as_of,
            page=page,
            page_size=page_size,
        )

    @router.post("/v3/memories")
    @router.post("/v3/memories/", include_in_schema=False)
    async def list_memories_v3(
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
        payload: Annotated[Mem0ListPayload | None, Body()] = None,
        page: Annotated[int | None, Query(ge=1)] = None,
        page_size: Annotated[int | None, Query(ge=1, le=500)] = None,
    ) -> dict[str, Any]:
        req = payload or Mem0ListPayload()
        return await _do_list(
            engine,
            ctx,
            user_id=req.user_id,
            agent_id=req.agent_id,
            space_id=req.space_id,
            filters=req.filters,
            metadata=req.metadata,
            uri_prefix=req.uri_prefix,
            as_of=req.as_of,
            page=req.page if req.page is not None else page,
            page_size=req.page_size if req.page_size is not None else page_size,
        )

    @router.delete("/v1/memories")
    @router.delete("/v1/memories/", include_in_schema=False)
    async def delete_all_memories(
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
        user_id: Annotated[str | None, Query()] = None,
        space_id: Annotated[str | None, Query()] = None,
    ) -> dict[str, Any]:
        cleaned_user = _validate_non_blank(user_id, "user_id")
        cleaned_space = _validate_non_blank(space_id, "space_id")
        if cleaned_user is None and cleaned_space is None:
            raise InvalidInputError("user_id or space_id is required for bulk memory deletion")
        target_subject = cleaned_user or ctx.user_id
        target_space = _resolve_space_id(ctx, target_subject, None, cleaned_space)
        counts = await engine.erase_subject(ctx, target_space, target_subject)
        return {
            "message": "Memories deleted successfully",
            "user_id": target_subject,
            "space_id": target_space,
            "erased": counts,
        }

    @router.get("/v1/memories/{memory_id}")
    @router.get("/v1/memories/{memory_id}/", include_in_schema=False)
    async def get_memory(
        memory_id: str,
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
    ) -> dict[str, Any]:
        item = await engine.get_memory(ctx, memory_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Memory not found")
        return _format_mem0_item(item)

    @router.get("/v1/memories/{memory_id}/history")
    @router.get("/v1/memories/{memory_id}/history/", include_in_schema=False)
    async def get_memory_history(
        memory_id: str,
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
    ) -> list[dict[str, Any]]:
        revisions = await engine.get_revisions(ctx, memory_id)
        return [_format_mem0_revision(rev) for rev in revisions]

    @router.delete("/v1/memories/{memory_id}")
    @router.delete("/v1/memories/{memory_id}/", include_in_schema=False)
    async def delete_memory(
        memory_id: str,
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
    ) -> dict[str, str]:
        ok = await engine.invalidate(ctx, memory_id, datetime.now(UTC), "mem0_compat_delete")
        if not ok:
            raise HTTPException(status_code=404, detail="Memory not found")
        return {"message": "Memory deleted successfully", "id": memory_id}

    return router
