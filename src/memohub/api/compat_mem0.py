"""Thin Mem0 v1 / SDK v3 compatibility router delegating exclusively to MemoHubEngine."""

from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Body, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from memohub.exceptions import InvalidInputError
from memohub.models import (
    MemoryItem,
    MemoryRevision,
    RecallFilters,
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


class Mem0PingResponse(BaseModel):
    status: str = Field(description="Compatibility endpoint status.", examples=["ok"])
    user_email: str = Field(description="Caller user ID mapped from `X-User-Id`.")
    org_id: str = Field(description="Caller tenant ID mapped from `X-Tenant-Id`.")
    project_id: str = Field(description="Resolved default personal space identifier.")


class Mem0AddResultItem(BaseModel):
    id: str = Field(description="Persisted L0 source identifier (`source_id`).")
    event: str = Field(description="Async ingestion status.", examples=["ACCEPTED"])
    operation_id: str = Field(description="Per-user extraction buffer operation ID.")


class Mem0AddResponse(BaseModel):
    results: list[Mem0AddResultItem] = Field(description="Accepted memory ingestion records.")


class Mem0ItemMetadata(BaseModel):
    visibility: str = Field(
        description="Four-tier ACL visibility (`private`, `team`, `restricted`, `agent`)."
    )
    fact_type: str = Field(
        description="Extracted fact category (`world`, `experience`, `preference`, `procedure`)."
    )
    valid_from: str = Field(description="ISO-8601 event validity start timestamp.")
    valid_to: str | None = Field(
        default=None,
        description="ISO-8601 event invalidation timestamp (`null` while active).",
    )
    confidence: float = Field(description="Extraction confidence score.")
    proof_count: int = Field(description="Number of supporting L0 evidence records.")
    status: str = Field(description="Lifecycle status (`active`, `invalidated`, `deleted`).")


class Mem0MemoryItem(BaseModel):
    id: str = Field(description="Unique memory item identifier.")
    memory: str = Field(description="Canonical extracted memory text.")
    uri: str = Field(description="Normalized `mem://` directory URI.")
    user_id: str = Field(description="Subject/owner user identifier.")
    agent_id: str = Field(description="Originating agent identifier.")
    hash: str = Field(description="MD5 content hash for deduplication.")
    created_at: str = Field(description="ISO-8601 system ingestion timestamp.")
    updated_at: str = Field(description="ISO-8601 last update or expiration timestamp.")
    metadata: Mem0ItemMetadata = Field(description="Governance and bi-temporal metadata.")


class Mem0SearchResponse(BaseModel):
    results: list[Mem0MemoryItem] = Field(description="Ranked matching memory items.")


class Mem0ListResponse(BaseModel):
    results: list[Mem0MemoryItem] = Field(description="Matching memory items without pagination.")


class Mem0PaginatedListResponse(BaseModel):
    count: int = Field(description="Total number of matching memory items across all pages.")
    next: str | None = Field(default=None, description="Query string for the next page, if any.")
    previous: str | None = Field(
        default=None,
        description="Query string for the previous or clamped last valid page, if any.",
    )
    results: list[Mem0MemoryItem] = Field(description="Memory items for the requested page slice.")


class Mem0DeleteAllResponse(BaseModel):
    message: str = Field(description="Cascade deletion confirmation message.")
    user_id: str = Field(description="Target subject user ID erased.")
    space_id: str = Field(description="Target space ID erased.")
    erased: dict[str, int] = Field(description="Per-store deletion counts.")


class Mem0RevisionItem(BaseModel):
    id: str = Field(description="Revision audit identifier.")
    memory_id: str = Field(description="Target memory item identifier.")
    action: str = Field(
        description="Mutation action (`created`, `reinforced`, `invalidated`, etc.)."
    )
    event: str = Field(description="Mem0-compatible event alias matching `action`.")
    reason: str = Field(description="Human-readable audit reason.")
    actor_id: str = Field(description="Actor identifier recording the change.")
    old_memory: str | None = Field(default=None, description="Previous text before mutation.")
    new_memory: str | None = Field(default=None, description="Updated text after mutation.")
    before: dict[str, Any] | None = Field(default=None, description="Pre-mutation JSON snapshot.")
    after: dict[str, Any] | None = Field(default=None, description="Post-mutation JSON snapshot.")
    created_at: str = Field(description="ISO-8601 revision timestamp.")


class Mem0DeleteResponse(BaseModel):
    message: str = Field(description="Invalidation confirmation message.")
    id: str = Field(description="Invalidated memory item identifier.")


class Mem0ErrorResponse(BaseModel):
    detail: str = Field(description="Human-readable error detail.")


class Mem0WriteBlockedResponse(BaseModel):
    detail: str = Field(description="WriteGuard rejection reason.")
    matched_rules: list[str] = Field(
        default_factory=list,
        description="WriteGuard rules triggered by the rejected input.",
    )


_COMPAT_ERR_401: dict[str, Any] = {
    "model": Mem0ErrorResponse,
    "description": "Invalid or missing Team API key (`Authorization: Token` or `Bearer`).",
}
_COMPAT_ERR_403: dict[str, Any] = {
    "model": Mem0ErrorResponse,
    "description": "Access denied by ACL or subject ownership checks.",
}
_COMPAT_ERR_404: dict[str, Any] = {
    "model": Mem0ErrorResponse,
    "description": "Memory item not found or inaccessible under caller ACL.",
}
_COMPAT_ERR_422: dict[str, Any] = {
    "model": Mem0ErrorResponse,
    "description": "Invalid Mem0 filter/query parameters.",
}
_COMPAT_ERR_422_GUARD: dict[str, Any] = {
    "model": Mem0WriteBlockedResponse,
    "description": "Rejected by WriteGuard (prompt injection) or invalid input.",
}
_COMPAT_ERR_503: dict[str, Any] = {
    "model": Mem0ErrorResponse,
    "description": "Missing required cloud LLM or Embedding API configuration.",
}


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
    if eff_page <= 1 or total == 0:
        prev_link = None
    elif start >= total:
        last_valid_page = max(1, (total - 1) // eff_page_size + 1)
        prev_link = f"?page={last_valid_page}&page_size={eff_page_size}"
    else:
        prev_link = f"?page={eff_page - 1}&page_size={eff_page_size}"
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
        recall_filters = (
            RecallFilters(user_id=target_user, agent_id=target_agent)
            if (target_user is not None or target_agent is not None)
            else None
        )
        res = await engine.recall(
            ctx,
            space_id,
            RecallRequest(
                query=payload.query,
                subject_id=target_user,
                top_k=effective_top_k,
                include_profile=False,
                as_of=payload.as_of,
                filters=recall_filters,
            ),
        )
        return {"results": [_format_mem0_item(item) for item in res.items]}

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

    @router.get(
        "/v1/ping",
        response_model=Mem0PingResponse,
        summary="Mem0 compatibility ping and caller identity",
        description=(
            "Verify API reachability and inspect resolved tenant/user/default personal space "
            "for Mem0 SDK clients."
        ),
        responses={401: _COMPAT_ERR_401},
    )
    @router.get("/v1/ping/", response_model=Mem0PingResponse, include_in_schema=False)
    async def ping(ctx: Annotated[RequestContext, Depends(get_ctx_dep)]) -> dict[str, str]:
        return {
            "status": "ok",
            "user_email": ctx.user_id,
            "org_id": ctx.tenant_id,
            "project_id": f"personal:{ctx.user_id}",
        }

    @router.post(
        "/v1/memories",
        response_model=Mem0AddResponse,
        summary="Add memories (Mem0 v1)",
        description=(
            "Queue string or chat-turn messages through WriteGuard into the per-user L0 extraction "
            "buffer (`200` Mem0 wire payload with `ACCEPTED` operation ID)."
        ),
        responses={
            401: _COMPAT_ERR_401,
            403: _COMPAT_ERR_403,
            422: _COMPAT_ERR_422_GUARD,
        },
    )
    @router.post("/v1/memories/", response_model=Mem0AddResponse, include_in_schema=False)
    @router.post(
        "/v3/memories/add",
        response_model=Mem0AddResponse,
        summary="Add memories (Mem0 SDK v3)",
        description=(
            "Mem0 SDK v3 ingestion route delegating to `MemoHubEngine.retain` with WriteGuard "
            "PII redaction and prompt-injection enforcement."
        ),
        responses={
            401: _COMPAT_ERR_401,
            403: _COMPAT_ERR_403,
            422: _COMPAT_ERR_422_GUARD,
        },
    )
    @router.post("/v3/memories/add/", response_model=Mem0AddResponse, include_in_schema=False)
    async def add_memories(
        payload: Mem0AddPayload,
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
    ) -> dict[str, Any]:
        return await _do_add(payload, engine, ctx)

    @router.post(
        "/v1/memories/search",
        response_model=Mem0SearchResponse,
        summary="Search memories (Mem0 v1)",
        description=(
            "Run hybrid vector + Chinese BM25 recall with bi-temporal `as_of` and SQL-pushed "
            "four-tier ACL enforcement, formatted as Mem0 v1 items."
        ),
        responses={401: _COMPAT_ERR_401, 422: _COMPAT_ERR_422, 503: _COMPAT_ERR_503},
    )
    @router.post(
        "/v1/memories/search/", response_model=Mem0SearchResponse, include_in_schema=False
    )
    @router.post(
        "/v3/memories/search",
        response_model=Mem0SearchResponse,
        summary="Search memories with structured filters (Mem0 SDK v3)",
        description=(
            "Mem0 SDK v3 hybrid recall supporting nested `AND`/`OR` `filters`, `top_k`, and "
            "`as_of` historical replay under SQL-level tenant/ACL isolation."
        ),
        responses={401: _COMPAT_ERR_401, 422: _COMPAT_ERR_422, 503: _COMPAT_ERR_503},
    )
    @router.post(
        "/v3/memories/search/", response_model=Mem0SearchResponse, include_in_schema=False
    )
    async def search_memories(
        payload: Mem0SearchPayload,
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
    ) -> dict[str, Any]:
        return await _do_search(payload, engine, ctx)

    @router.get(
        "/v1/memories",
        response_model=Mem0PaginatedListResponse | Mem0ListResponse,
        summary="List memories (Mem0 v1)",
        description=(
            "List visible memories under a target space and optional `uri_prefix`/`as_of`. "
            "Returns `{results}` when unpaginated or `{count, next, previous, results}` when "
            "`page`/`page_size` is supplied."
        ),
        responses={401: _COMPAT_ERR_401, 422: _COMPAT_ERR_422},
    )
    @router.get(
        "/v1/memories/",
        response_model=Mem0PaginatedListResponse | Mem0ListResponse,
        include_in_schema=False,
    )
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

    @router.post(
        "/v3/memories",
        response_model=Mem0PaginatedListResponse | Mem0ListResponse,
        summary="List memories with structured filters (Mem0 SDK v3)",
        description=(
            "Mem0 SDK v3 POST listing endpoint supporting nested `AND`/`OR` `filters`, `as_of`, "
            "and bounded pagination."
        ),
        responses={401: _COMPAT_ERR_401, 422: _COMPAT_ERR_422},
    )
    @router.post(
        "/v3/memories/",
        response_model=Mem0PaginatedListResponse | Mem0ListResponse,
        include_in_schema=False,
    )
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

    @router.delete(
        "/v1/memories",
        response_model=Mem0DeleteAllResponse,
        summary="Cascade erase subject memories (Mem0 v1)",
        description=(
            "Cascade-erase all L0 sources, L1 facts, vectors, FTS entries, provenance, revisions, "
            "profile, and Personal Markdown projections for a subject."
        ),
        responses={401: _COMPAT_ERR_401, 403: _COMPAT_ERR_403, 422: _COMPAT_ERR_422},
    )
    @router.delete("/v1/memories/", response_model=Mem0DeleteAllResponse, include_in_schema=False)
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

    @router.get(
        "/v1/memories/{memory_id}",
        response_model=Mem0MemoryItem,
        summary="Get memory item (Mem0 v1)",
        description="Fetch a single memory item formatted in Mem0 wire shape, enforcing ACL.",
        responses={401: _COMPAT_ERR_401, 404: _COMPAT_ERR_404},
    )
    @router.get("/v1/memories/{memory_id}/", response_model=Mem0MemoryItem, include_in_schema=False)
    async def get_memory(
        memory_id: str,
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
    ) -> dict[str, Any]:
        item = await engine.get_memory(ctx, memory_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Memory not found")
        return _format_mem0_item(item)

    @router.get(
        "/v1/memories/{memory_id}/history",
        response_model=list[Mem0RevisionItem],
        summary="Get memory revision history (Mem0 v1)",
        description="Return ACL-filtered audit revision trail for a memory item in Mem0 shape.",
        responses={401: _COMPAT_ERR_401},
    )
    @router.get(
        "/v1/memories/{memory_id}/history/",
        response_model=list[Mem0RevisionItem],
        include_in_schema=False,
    )
    async def get_memory_history(
        memory_id: str,
        engine: Annotated[Any, Depends(get_engine_dep)],
        ctx: Annotated[RequestContext, Depends(get_ctx_dep)],
    ) -> list[dict[str, Any]]:
        revisions = await engine.get_revisions(ctx, memory_id)
        return [_format_mem0_revision(rev) for rev in revisions]

    @router.delete(
        "/v1/memories/{memory_id}",
        response_model=Mem0DeleteResponse,
        summary="Invalidate single memory item (Mem0 v1)",
        description=(
            "Soft-invalidate a memory item at current UTC time and record an audit revision "
            "while preserving bi-temporal `as_of` replay."
        ),
        responses={401: _COMPAT_ERR_401, 404: _COMPAT_ERR_404},
    )
    @router.delete(
        "/v1/memories/{memory_id}/", response_model=Mem0DeleteResponse, include_in_schema=False
    )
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
