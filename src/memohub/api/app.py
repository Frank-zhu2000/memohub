"""FastAPI main application for MemoHub Core (Dual-Mode Personal & Team/Infra)."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from memohub import __version__
from memohub.api.compat_mem0 import build_mem0_router
from memohub.config import settings
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.uri_projector import UriProjector
from memohub.exceptions import ConfigurationError, InvalidInputError, WriteBlockedError
from memohub.models import (
    AclEntry,
    AclGrantRequest,
    MdSyncRequest,
    MdSyncResponse,
    MemoryItem,
    MemoryRevision,
    MemorySource,
    ProfileUpdateRequest,
    RecallRequest,
    RecallResponse,
    RequestContext,
    RetainRequest,
    RetainResponse,
    UriTier,
    UserProfile,
)
from memohub.storage import PostgresRepository, SqliteRepository


def _create_engine() -> MemoHubEngine:
    repo = (
        PostgresRepository(settings.postgres_dsn, embedding_dim=settings.embedding_dim)
        if settings.mode == "team"
        else SqliteRepository(settings.sqlite_path, embedding_dim=settings.embedding_dim)
    )
    return MemoHubEngine(
        cfg=settings,
        repo=repo,
        guard=WriteGuard(block_prompt_injection=settings.block_prompt_injection),
        router=ModelRouter(settings),
        projector=UriProjector(
            export_dir=settings.md_export_dir,
            enable_local_md=(settings.mode == "personal" and settings.enable_md_projection),
        ),
    )


_engine: MemoHubEngine | None = None


def get_engine() -> MemoHubEngine:
    global _engine
    if _engine is None:
        _engine = _create_engine()
    return _engine


def get_request_context(
    request: Request,
    authorization: str | None = Header(default=None),
    x_tenant_id: str = Header(default="local"),
    x_user_id: str = Header(default="owner"),
    x_agent_id: str = Header(default="default"),
) -> RequestContext:
    """Zero-trust identity extraction: team mode requires valid Bearer (or mem0 Token) API key."""
    if settings.mode == "team" and settings.api_key:
        allowed = {f"Bearer {settings.api_key}"}
        if request.url.path.startswith("/compat/mem0/"):
            allowed.add(f"Token {settings.api_key}")
        if authorization not in allowed:
            raise HTTPException(status_code=401, detail="Invalid or missing API key")
    return RequestContext(tenant_id=x_tenant_id, user_id=x_user_id, agent_id=x_agent_id)


@asynccontextmanager
async def lifespan(app: FastAPI):
    if get_engine in app.dependency_overrides:
        yield
        return
    engine = get_engine()
    await engine.repo.init_schema()
    await engine.start()
    try:
        yield
    finally:
        await engine.stop()
        await engine.repo.close()
        global _engine
        if _engine is engine:
            _engine = None


app = FastAPI(title="MemoHub Core API", version=__version__, lifespan=lifespan)
app.include_router(build_mem0_router(get_engine, get_request_context))


@app.exception_handler(WriteBlockedError)
async def handle_write_blocked(_request: Request, exc: WriteBlockedError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"detail": str(exc), "matched_rules": exc.matched_rules},
    )


@app.exception_handler(ConfigurationError)
async def handle_configuration_error(_request: Request, exc: ConfigurationError) -> JSONResponse:
    return JSONResponse(status_code=503, content={"detail": str(exc)})


@app.exception_handler(PermissionError)
async def handle_permission_error(_request: Request, exc: PermissionError) -> JSONResponse:
    return JSONResponse(status_code=403, content={"detail": str(exc)})


@app.exception_handler(InvalidInputError)
async def handle_invalid_input_error(_request: Request, exc: InvalidInputError) -> JSONResponse:
    return JSONResponse(status_code=422, content={"detail": str(exc)})


class InvalidatePayload(BaseModel):
    valid_to: datetime | None = None
    reason: str = ""


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok", "mode": settings.mode, "version": __version__}


EngineDep = Annotated[MemoHubEngine, Depends(get_engine)]
ContextDep = Annotated[RequestContext, Depends(get_request_context)]


@app.post("/v1/spaces/{space_id}/retain", status_code=202, response_model=RetainResponse)
async def retain(
    space_id: str,
    req: RetainRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> RetainResponse:
    return await engine.retain(ctx, space_id, req)


@app.get("/v1/spaces/{space_id}/profile/{subject_id}", response_model=UserProfile)
async def get_profile(
    space_id: str,
    subject_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> UserProfile:
    return await engine.get_profile(ctx, space_id, subject_id)


@app.put("/v1/spaces/{space_id}/profile/{subject_id}", response_model=UserProfile)
async def update_profile(
    space_id: str,
    subject_id: str,
    req: ProfileUpdateRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> UserProfile:
    return await engine.update_profile(ctx, space_id, subject_id, req)


@app.post("/v1/personal/md/sync", response_model=MdSyncResponse)
async def sync_personal_md(
    req: MdSyncRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> MdSyncResponse:
    target_subject = req.subject_id if req.subject_id is not None else ctx.user_id
    return await engine.sync_from_personal_md(ctx, req.space_id, target_subject)


@app.post("/v1/spaces/{space_id}/acl", response_model=AclEntry)
async def grant_acl(
    space_id: str,
    req: AclGrantRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> AclEntry:
    return await engine.grant_acl(ctx, space_id, req)


@app.get("/v1/spaces/{space_id}/acl", response_model=list[AclEntry])
async def list_acl(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> list[AclEntry]:
    return await engine.list_acl(ctx, space_id)


@app.post("/v1/spaces/{space_id}/recall", response_model=RecallResponse)
async def recall(
    space_id: str,
    req: RecallRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> RecallResponse:
    return await engine.recall(ctx, space_id, req)


@app.get("/v1/uri/ls")
async def list_uri(
    space_id: Annotated[str, Query()],
    engine: EngineDep,
    ctx: ContextDep,
    uri: Annotated[str, Query()] = "mem://",
    as_of: Annotated[datetime | None, Query()] = None,
) -> dict[str, object]:
    nodes = await engine.list_uri(ctx, space_id, uri, as_of=as_of)
    return {"uri": uri, "nodes": [n.model_dump() for n in nodes]}


@app.get("/v1/uri/read")
async def read_uri(
    space_id: Annotated[str, Query()],
    engine: EngineDep,
    ctx: ContextDep,
    uri: Annotated[str, Query()] = "mem://",
    tier: Annotated[UriTier, Query()] = UriTier.L1,
    as_of: Annotated[datetime | None, Query()] = None,
) -> dict[str, str]:
    content = await engine.browse_uri(ctx, space_id, uri, tier, as_of=as_of)
    return {"uri": uri, "tier": tier.value, "content": content}


@app.get("/v1/memories/{memory_id}", response_model=MemoryItem)
async def get_memory(
    memory_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> MemoryItem:
    item = await engine.get_memory(ctx, memory_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Memory not found")
    return item


@app.get("/v1/memories/{memory_id}/provenance", response_model=list[MemorySource])
async def get_memory_provenance(
    memory_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> list[MemorySource]:
    return await engine.get_provenance(ctx, memory_id)


@app.get("/v1/memories/{memory_id}/revisions", response_model=list[MemoryRevision])
async def get_memory_revisions(
    memory_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> list[MemoryRevision]:
    return await engine.get_revisions(ctx, memory_id)


@app.post("/v1/memories/{memory_id}:invalidate")
async def invalidate_memory(
    memory_id: str,
    payload: InvalidatePayload,
    engine: EngineDep,
    ctx: ContextDep,
) -> dict[str, bool]:
    ts = payload.valid_to or datetime.now(UTC)
    ok = await engine.invalidate(ctx, memory_id, ts, payload.reason)
    if not ok:
        raise HTTPException(status_code=404, detail="Memory not found")
    return {"invalidated": True}


@app.delete("/v1/subjects/{subject_id}/erasure")
async def erase_subject(
    subject_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    space_id: Annotated[str | None, Query()] = None,
) -> dict[str, object]:
    counts = await engine.erase_subject(ctx, space_id, subject_id)
    return {"subject_id": subject_id, "erased": counts}


def main() -> None:
    uvicorn.run("memohub.api.app:app", host=settings.host, port=settings.port, reload=False)


if __name__ == "__main__":
    main()
