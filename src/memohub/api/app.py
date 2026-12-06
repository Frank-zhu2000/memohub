"""FastAPI main application for MemoHub Core (Dual-Mode Personal & Team/Infra)."""

import inspect
import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal
from urllib.parse import quote

import uvicorn
from fastapi import (
    Body,
    Depends,
    FastAPI,
    File,
    Form,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    UploadFile,
)
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, PlainTextResponse
from pydantic import BaseModel, Field, ValidationError
from pydantic.json_schema import models_json_schema

from memohub import __version__
from memohub.api.compat_mem0 import build_mem0_router
from memohub.config import settings
from memohub.console import build_console_router
from memohub.core.engine import MemoHubEngine
from memohub.core.guard import WriteGuard
from memohub.core.llm_router import ModelRouter
from memohub.core.metrics import PROMETHEUS_CONTENT_TYPE
from memohub.core.uri_projector import UriProjector
from memohub.exceptions import (
    ArchiveIntegrityError,
    ConfigurationError,
    ConflictError,
    CryptoShreddedError,
    InvalidInputError,
    QuotaExceededError,
    SignatureVerificationError,
    UpstreamParserError,
    WriteBlockedError,
)
from memohub.models import (
    AclEntry,
    AclGrantRequest,
    ArchiveRequest,
    ArchiveResponse,
    AttachmentDeleteResponse,
    AttachmentIngestMode,
    AttachmentIngestResponse,
    AttachmentListResponse,
    AttachmentModality,
    AttachmentParseMode,
    AttachmentParseStatus,
    AttachmentRecord,
    AttachmentReparseRequest,
    BusinessEventRequest,
    BusinessEventResponse,
    CertificateVerifyResponse,
    CloudEventEnvelope,
    CompactContextRequest,
    CompactContextResponse,
    ConnectorCreateRequest,
    ConnectorDeleteResponse,
    ConnectorKind,
    ConnectorListResponse,
    DreamRequest,
    DreamResponse,
    EntityAliasCreateRequest,
    EntityAliasListResponse,
    EntityAliasRecord,
    ErasureExecuteRequest,
    ErasureExecuteResponse,
    ErasureRequestListResponse,
    ErasureRequestRecord,
    GraphQueryResponse,
    GrepRequest,
    GrepResponse,
    InsightsListResponse,
    MdSyncRequest,
    MdSyncResponse,
    MemoryFeedbackRequest,
    MemoryFeedbackResponse,
    MemoryInvalidateRequest,
    MemoryInvalidateResponse,
    MemoryItem,
    MemoryResource,
    MemoryRevision,
    MemoryRollbackRequest,
    MemorySlot,
    MemorySource,
    MemoryUpdateRequest,
    MentalModelCreateRequest,
    MentalModelDeleteResponse,
    MentalModelListResponse,
    MentalModelRecord,
    ProfileUpdateRequest,
    RecallRequest,
    RecallResponse,
    ReExtractRequest,
    ReExtractResponse,
    ReflectRequest,
    ReflectResponse,
    RequestContext,
    ResourceDeleteResponse,
    ResourceListResponse,
    RetainRequest,
    RetainResponse,
    ReviewDecisionRequest,
    ReviewItem,
    ReviewKind,
    ReviewListResponse,
    ReviewStatus,
    ReviewSubmitRequest,
    ScopedApiKeyCreateRequest,
    ScopedApiKeyCreateResponse,
    ScopedApiKeyListResponse,
    ScopedApiKeyRevokeResponse,
    SemanticForgetRequest,
    SemanticForgetResponse,
    SlotInvalidateRequest,
    SlotListResponse,
    SlotUpsertRequest,
    SpaceConfigUpdateRequest,
    SpaceRecord,
    SyncConnectorRecord,
    SyncCursorListResponse,
    SyncCursorRecord,
    SyncCursorStatus,
    SyncCursorUpsertRequest,
    SyncTombstoneRequest,
    SyncTombstoneResponse,
    TagListResponse,
    TenantQuotaRecord,
    TenantQuotaUpdateRequest,
    TenantUsageSummaryResponse,
    UriNode,
    UriTier,
    UsageOperation,
    UserProfile,
    Visibility,
)
from memohub.storage.base import StorageRepository

OPENAPI_TAGS: list[dict[str, Any]] = [
    {
        "name": "health",
        "description": (
            "Service liveness, active runtime profile (`personal` or `team`), version, "
            "and auth-gated zero-PII Prometheus `/metrics`."
        ),
    },
    {
        "name": "memory-core",
        "description": (
            "Async 202 ingestion (`retain`), hybrid Vector + Chinese BM25 search (`recall`), "
            "and item lookup."
        ),
    },
    {
        "name": "profile",
        "description": (
            "Dual-layer UserProfile fast-path read and update (`static_facts` and "
            "`dynamic_context`)."
        ),
    },
    {
        "name": "uri",
        "description": (
            "Progressive `mem://` virtual directory listing and L0/L1/L2 views with "
            "bi-temporal `as_of`."
        ),
    },
    {
        "name": "governance",
        "description": (
            "Four-tier ACL management, L0 provenance, revision audit trails, invalidation, "
            "encrypted cold archiving, GDPR erasure, tenant quotas, and model usage/cost ledger."
        ),
    },
    {
        "name": "personal-md",
        "description": "Validated Personal-mode Markdown projection sync back into DB truth.",
    },
    {
        "name": "slots",
        "description": (
            "Deterministic bi-temporal structured `memory_slot` CRUD, CAS optimistic locking, "
            "and soft invalidation."
        ),
    },
    {
        "name": "events",
        "description": (
            "HMAC-SHA256 verified, idempotent business event adapters (`order`, `ticket`, "
            "`github_ci`, `generic`) projecting into structured slots and optional narratives."
        ),
    },
    {
        "name": "reviews",
        "description": (
            "Space-level `review_policy` configuration and human-in-the-loop `review_queue` "
            "approval, rejection, submitter cancellation, and CAS-guarded retraction."
        ),
    },
    {
        "name": "graph",
        "description": (
            "Visibility-bucketed relational 1-2 hop entity and causal light-graph read queries "
            "with SQL-pushed ACL and bi-temporal `as_of` filtering."
        ),
    },
    {
        "name": "dream",
        "description": (
            "Visibility-bucketed Dream consolidation: same-bucket redundant L1 deduplication, "
            "time-decay weight refresh, and L2_observation synthesis."
        ),
    },
    {
        "name": "reflect",
        "description": (
            "Bounded <=3-hop read-only-by-default drill-down Q&A (`reflect`) with verified "
            "`1..M` citations and privacy-guarded optional `L2_observation` write-back."
        ),
    },
    {
        "name": "mem0-compat",
        "description": (
            "Thin Mem0 v1 / SDK v3 compatibility router delegating exclusively to `MemoHubEngine`."
        ),
    },
    {
        "name": "attachments",
        "description": (
            "Dual-profile encrypted multimodal attachments (image VLM, PDF MinerU, audio/video "
            "ASR, Markdown/code), modality-aware ingestion, ACL playback, and zero-residue RTBF."
        ),
    },
    {
        "name": "connectors",
        "description": (
            "External sync connector registry (env-ref credentials only), incremental cursors, "
            "and upstream deletion tombstones with cascade observation retraction."
        ),
    },
]


def _create_engine() -> MemoHubEngine:
    if settings.mode == "team":
        from memohub.storage.postgres_repo import PostgresRepository

        repo: StorageRepository = PostgresRepository(
            settings.postgres_dsn, embedding_dim=settings.embedding_dim
        )
    else:
        from memohub.storage.sqlite_repo import SqliteRepository

        repo = SqliteRepository(
            settings.sqlite_path, embedding_dim=settings.embedding_dim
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


async def get_request_context(
    request: Request,
    engine: Annotated[MemoHubEngine, Depends(get_engine)],
    authorization: str | None = Header(default=None, include_in_schema=False),
    x_tenant_id: str = Header(default="local"),
    x_user_id: str = Header(default="owner"),
    x_agent_id: str = Header(default="default"),
    x_roles: str | None = Header(default=None),
) -> RequestContext:
    """Zero-trust identity extraction supporting global API key & space-scoped mh_sk_ keys."""
    configured_key = settings.api_key.strip()
    scoped_space_id: str | None = None
    scoped_permissions: list[str] = []

    raw_token: str | None = None
    if authorization:
        if authorization.startswith("Bearer "):
            raw_token = authorization[len("Bearer ") :]
        elif request.url.path.startswith("/compat/mem0/") and authorization.startswith("Token "):
            raw_token = authorization[len("Token ") :]

    is_scoped_candidate = bool(raw_token and raw_token.startswith("mh_sk_"))
    if is_scoped_candidate:
        assert raw_token is not None
        auth_fn = getattr(engine, "authenticate_scoped_api_key", None)
        scoped_rec = await auth_fn(x_tenant_id, raw_token) if callable(auth_fn) else None
        if scoped_rec is None:
            raise HTTPException(
                status_code=401, detail="Invalid, expired, or revoked scoped API key"
            )
        scoped_space_id = scoped_rec.space_id
        scoped_permissions = list(scoped_rec.permissions)

        path = request.url.path
        if (
            path == "/metrics"
            or path.startswith("/v1/tenants/")
            or path.startswith("/v1/erasure-requests")
            or path.startswith("/v1/personal/md/sync")
        ):
            raise HTTPException(
                status_code=403,
                detail="Space-scoped API key cannot access tenant-wide or global endpoints",
            )
        req_space_id = request.path_params.get("space_id") or request.query_params.get("space_id")
        if req_space_id and req_space_id != scoped_space_id:
            raise HTTPException(
                status_code=403,
                detail=f"Scoped API key is restricted to space {scoped_space_id!r}",
            )
        if request.method.upper() in {"POST", "PUT", "PATCH", "DELETE"}:
            read_only_posts = (
                path.endswith("/recall")
                or path.endswith("/reflect")
                or path == "/v1/uri/grep"
                or path.endswith("/re-extract")
            )
            if (
                not read_only_posts
                and "write" not in scoped_permissions
                and "admin" not in scoped_permissions
            ):
                raise HTTPException(
                    status_code=403,
                    detail="Scoped API key lacks write permission",
                )
    elif settings.mode == "team":
        if request.url.path == "/metrics" and not configured_key:
            raise HTTPException(
                status_code=401,
                detail="MEMOHUB_API_KEY must be configured to access /metrics in team mode",
            )
        if configured_key:
            allowed = {f"Bearer {configured_key}"}
            if request.url.path.startswith("/compat/mem0/"):
                allowed.add(f"Token {configured_key}")
            if authorization not in allowed:
                raise HTTPException(status_code=401, detail="Invalid or missing API key")
    if x_roles is None:
        roles = ["owner"]
    else:
        roles = [r.strip() for r in x_roles.split(",") if r.strip()] or ["member"]
    return RequestContext(
        tenant_id=x_tenant_id,
        user_id=x_user_id,
        agent_id=x_agent_id,
        roles=roles,
        scoped_space_id=scoped_space_id,
        scoped_permissions=scoped_permissions,
    )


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
        try:
            await engine.stop()
        finally:
            try:
                await engine.aclose()
            finally:
                await engine.repo.close()
                global _engine
                if _engine is engine:
                    _engine = None


app = FastAPI(
    title="MemoHub Core API",
    summary="Unified governable memory platform (Personal SQLite & Team/Infra PostgreSQL)",
    description=(
        "MemoHub unified memory middleware featuring Single Core Dual Profile "
        "(Personal SQLite + sqlite-vec + jieba FTS5 + local Markdown projection, and "
        "Team/Infra PostgreSQL + pgvector + Chinese FTS + FORCE RLS), WriteGuard PII/injection "
        "defense, DB-backed per-user extraction buffer, bi-temporal `as_of` replay, "
        "four-tier ACL, progressive `mem://` URI views, and Mem0 v1/v3 compatibility."
    ),
    version=__version__,
    openapi_tags=OPENAPI_TAGS,
    lifespan=lifespan,
)
app.include_router(build_mem0_router(get_engine, get_request_context))
app.include_router(build_console_router())


def _resolve_active_metrics() -> Any | None:
    """Safely resolve the active engine's MetricsRegistry without instantiating a new engine."""
    override = app.dependency_overrides.get(get_engine)
    if override is not None:
        if (
            inspect.iscoroutinefunction(override)
            or inspect.isasyncgenfunction(override)
            or inspect.isgeneratorfunction(override)
        ):
            return None
        try:
            candidate = override()
        except Exception:
            return None
        if inspect.isawaitable(candidate):
            if inspect.iscoroutine(candidate):
                candidate.close()
            return None
        return getattr(candidate, "metrics", None)
    if _engine is not None:
        return getattr(_engine, "metrics", None)
    return None


@app.middleware("http")
async def record_http_metrics(request: Request, call_next: Any) -> Any:
    """Record zero-PII HTTP request count and latency histogram on the active engine."""
    t0 = time.perf_counter()
    status_code = 500
    try:
        response = await call_next(request)
        status_code = response.status_code
        return response
    finally:
        duration_s = time.perf_counter() - t0
        metrics_reg = _resolve_active_metrics()
        if metrics_reg is not None:
            inc_fn = getattr(metrics_reg, "inc_http_request", None)
            obs_fn = getattr(metrics_reg, "observe_http_duration", None)
            if callable(inc_fn):
                inc_fn(request.method, status_code)
            if callable(obs_fn):
                obs_fn(request.method, status_code, duration_s)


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


@app.exception_handler(ConflictError)
async def handle_conflict_error(_request: Request, exc: ConflictError) -> JSONResponse:
    return JSONResponse(
        status_code=409,
        content={
            "detail": str(exc),
            "expected_version": exc.expected_version,
            "actual_version": exc.actual_version,
        },
    )


@app.exception_handler(SignatureVerificationError)
async def handle_signature_verification_error(
    _request: Request, exc: SignatureVerificationError
) -> JSONResponse:
    return JSONResponse(status_code=401, content={"detail": str(exc)})


@app.exception_handler(CryptoShreddedError)
async def handle_crypto_shredded_error(
    _request: Request, exc: CryptoShreddedError
) -> JSONResponse:
    return JSONResponse(status_code=410, content={"detail": str(exc)})


@app.exception_handler(ArchiveIntegrityError)
async def handle_archive_integrity_error(
    _request: Request, exc: ArchiveIntegrityError
) -> JSONResponse:
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(UpstreamParserError)
async def handle_upstream_parser_error(
    _request: Request, exc: UpstreamParserError
) -> JSONResponse:
    return JSONResponse(status_code=502, content={"detail": str(exc)})


@app.exception_handler(QuotaExceededError)
async def handle_quota_exceeded_error(
    _request: Request, exc: QuotaExceededError
) -> JSONResponse:
    return JSONResponse(
        status_code=429,
        headers={"Retry-After": str(exc.retry_after_s)},
        content={
            "detail": str(exc),
            "quota_dimension": exc.dimension,
            "limit": exc.limit,
            "current": exc.current,
            "retry_after_s": exc.retry_after_s,
        },
    )


class InvalidatePayload(BaseModel):
    valid_to: datetime | None = Field(
        default=None,
        description="Event-time invalidation cutoff (defaults to current UTC timestamp).",
    )
    reason: str = Field(default="", description="Audit reason recorded in memory_revisions.")


class HealthResponse(BaseModel):
    status: str = Field(description="Service health indicator.", examples=["ok"])
    mode: str = Field(
        description="Active deployment profile (`personal` or `team`).",
        examples=["personal"],
    )
    version: str = Field(description="MemoHub package version string.", examples=[__version__])


class UriListResponse(BaseModel):
    uri: str = Field(description="Normalized `mem://` directory URI listed.")
    nodes: list[UriNode] = Field(description="Visible child directory and file nodes under `uri`.")


class UriReadResponse(BaseModel):
    uri: str = Field(description="Normalized `mem://` URI read.")
    tier: str = Field(description="Progressive detail tier rendered (`L0`, `L1`, or `L2`).")
    content: str = Field(description="Rendered Markdown or text payload for the requested tier.")


class InvalidateResponse(BaseModel):
    invalidated: bool = Field(description="Whether the memory item was soft-invalidated.")


class EraseSubjectResponse(BaseModel):
    subject_id: str = Field(description="Target subject identifier erased across layers.")
    erased: dict[str, int] = Field(
        description="Per-store deletion counts across DB tables and Personal Markdown files."
    )
    dry_run: bool = Field(
        default=False,
        description="True when returned from a read-only zero-side-effect dry_run preview.",
    )


class ErrorResponse(BaseModel):
    detail: str = Field(description="Human-readable error explanation.")


class WriteBlockedErrorResponse(BaseModel):
    detail: str = Field(description="WriteGuard rejection reason.")
    matched_rules: list[str] = Field(
        default_factory=list,
        description="WriteGuard rule identifiers triggered by the payload.",
    )


class ConflictErrorResponse(BaseModel):
    detail: str = Field(description="Optimistic-locking (CAS) conflict explanation.")
    expected_version: int | None = Field(
        default=None, description="Caller-supplied expected slot version."
    )
    actual_version: int | None = Field(
        default=None, description="Current active slot version stored in DB."
    )


class QuotaExceededErrorResponse(BaseModel):
    detail: str = Field(description="Human-readable tenant quota limit explanation.")
    quota_dimension: str = Field(
        description=(
            "Exceeded quota dimension (`qps`, `monthly_tokens`, "
            "`active_memories`, or `storage_bytes`)."
        )
    )
    limit: int = Field(description="Configured tenant quota limit.")
    current: int = Field(description="Observed or projected tenant resource usage.")
    retry_after_s: int = Field(
        ge=1,
        description="Recommended wait duration in seconds before retrying (`Retry-After` header).",
    )


_ERR_401: dict[str, Any] = {
    "model": ErrorResponse,
    "description": (
        "Invalid or missing Team Bearer API key (`Authorization: Bearer <MEMOHUB_API_KEY>`)."
    ),
}
_ERR_401_WEBHOOK: dict[str, Any] = {
    "model": ErrorResponse,
    "description": (
        "Invalid or missing Team Bearer API key or webhook HMAC-SHA256 signature "
        "(`X-MemoHub-Signature-256` / `X-Hub-Signature-256`)."
    ),
}
_ERR_403: dict[str, Any] = {
    "model": ErrorResponse,
    "description": "Access denied by four-tier ACL, subject ownership, or mode restriction.",
}
_ERR_404: dict[str, Any] = {
    "model": ErrorResponse,
    "description": "Target memory item not found or invisible under caller ACL.",
}
_ERR_409: dict[str, Any] = {
    "model": ConflictErrorResponse,
    "description": "Optimistic-locking (CAS) expected_version mismatch.",
}
_ERR_410: dict[str, Any] = {
    "model": ErrorResponse,
    "description": "Archived L0 source or attachment encryption key has been crypto-shredded.",
}
_ERR_413: dict[str, Any] = {
    "model": ErrorResponse,
    "description": "Uploaded attachment payload exceeds configured `MEMOHUB_ATTACHMENT_MAX_BYTES`.",
}
_ERR_422: dict[str, Any] = {
    "model": ErrorResponse,
    "description": "Invalid request payload, URI syntax, or query parameter.",
}
_ERR_422_GUARD: dict[str, Any] = {
    "model": WriteBlockedErrorResponse,
    "description": "Blocked by WriteGuard (prompt injection) or invalid input.",
}
_ERR_429: dict[str, Any] = {
    "model": QuotaExceededErrorResponse,
    "description": "Tenant quota exceeded (`Retry-After` response header included).",
}
_ERR_502: dict[str, Any] = {
    "model": ErrorResponse,
    "description": "Cold archive object storage error or cryptographic integrity check failure.",
}
_ERR_503: dict[str, Any] = {
    "model": ErrorResponse,
    "description": (
        "Missing required cloud LLM, Embedding, Rerank, Redis, KMS, S3, or erasure "
        "certificate signing configuration."
    ),
}


@app.get(
    "/health",
    tags=["health"],
    response_model=HealthResponse,
    summary="Health and runtime mode probe",
    description=(
        "Return service liveness status, active deployment mode (`personal` or `team`), "
        "and version."
    ),
)
async def health() -> HealthResponse:
    return HealthResponse(status="ok", mode=settings.mode, version=__version__)


EngineDep = Annotated[MemoHubEngine, Depends(get_engine)]
ContextDep = Annotated[RequestContext, Depends(get_request_context)]


@app.get(
    "/metrics",
    tags=["health"],
    response_class=PlainTextResponse,
    summary="Zero-PII Prometheus 0.0.4 metrics exposition",
    description=(
        "Export process-level Prometheus 0.0.4 metrics covering HTTP traffic, five-operation "
        "model calls/tokens/cost, quota rejections, hot-cache events, and erasure executions "
        "with strictly zero PII labels. Team mode requires valid Bearer API key (`401`) and "
        "`admin` role (`403`); Personal mode allows local `owner` or `admin`."
    ),
    responses={
        200: {
            "description": "Prometheus 0.0.4 text exposition format.",
            "content": {
                "text/plain": {
                    "schema": {"type": "string"},
                }
            },
        },
        401: _ERR_401,
        403: _ERR_403,
    },
)
async def get_metrics(
    engine: EngineDep,
    ctx: ContextDep,
) -> PlainTextResponse:
    text = engine.render_metrics(ctx)
    return PlainTextResponse(content=text, media_type=PROMETHEUS_CONTENT_TYPE)


@app.post(
    "/v1/spaces/{space_id}/retain",
    status_code=202,
    tags=["memory-core"],
    response_model=RetainResponse,
    summary="Queue memory source for buffered extraction",
    description=(
        "Run synchronous WriteGuard PII redaction and prompt-injection checks, persist the L0 "
        "source with MD5 deduplication, and enqueue it in the DB-backed per-user extraction buffer."
    ),
    responses={
        401: _ERR_401,
        403: _ERR_403,
        422: _ERR_422_GUARD,
        429: _ERR_429,
    },
)
async def retain(
    space_id: str,
    req: RetainRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> RetainResponse:
    return await engine.retain(ctx, space_id, req)


@app.get(
    "/v1/spaces/{space_id}/profile/{subject_id}",
    tags=["profile"],
    response_model=UserProfile,
    summary="Read dual-layer UserProfile fast path",
    description=(
        "Fetch precomputed static facts and dynamic context for `subject_id` in `space_id` "
        "(ACL-isolated; returns an empty profile envelope when unauthorized or absent)."
    ),
    responses={401: _ERR_401, 422: _ERR_422, 429: _ERR_429},
)
async def get_profile(
    space_id: str,
    subject_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> UserProfile:
    return await engine.get_profile(ctx, space_id, subject_id)


@app.put(
    "/v1/spaces/{space_id}/profile/{subject_id}",
    tags=["profile"],
    response_model=UserProfile,
    summary="Update dual-layer UserProfile",
    description=(
        "Guard, merge or replace `static_facts` and `dynamic_context`, persist the profile in DB "
        "truth, and sync Personal-mode local Markdown views when applicable."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 422: _ERR_422_GUARD, 429: _ERR_429},
)
async def update_profile(
    space_id: str,
    subject_id: str,
    req: ProfileUpdateRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> UserProfile:
    return await engine.update_profile(ctx, space_id, subject_id, req)


@app.post(
    "/v1/personal/md/sync",
    tags=["personal-md"],
    response_model=MdSyncResponse,
    summary="Sync edited Personal persona.md back to DB",
    description=(
        "Validate human edits to a Personal-mode `persona.md` file, apply WriteGuard bullet "
        "sanitization, persist the updated L0 manual source and profile, and re-project Markdown."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 422: _ERR_422_GUARD},
)
async def sync_personal_md(
    req: MdSyncRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> MdSyncResponse:
    target_subject = req.subject_id if req.subject_id is not None else ctx.user_id
    return await engine.sync_from_personal_md(ctx, req.space_id, target_subject)


@app.post(
    "/v1/spaces/{space_id}/acl",
    tags=["governance"],
    response_model=AclEntry,
    summary="Grant or update space/URI-prefix ACL entry",
    description=(
        "Create or update an explicit ACL permission (`read`, `write`, `admin`) for a principal "
        "on `space_id` and `resource_uri_prefix`. Requires admin role or space ownership."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 422: _ERR_422},
)
async def grant_acl(
    space_id: str,
    req: AclGrantRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> AclEntry:
    return await engine.grant_acl(ctx, space_id, req)


@app.get(
    "/v1/spaces/{space_id}/acl",
    tags=["governance"],
    response_model=list[AclEntry],
    summary="List ACL entries for a space",
    description=(
        "Return explicit ACL grants on `space_id` (requires admin role or space ownership)."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 422: _ERR_422},
)
async def list_acl(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> list[AclEntry]:
    return await engine.list_acl(ctx, space_id)


@app.post(
    "/v1/spaces/{space_id}/recall",
    tags=["memory-core"],
    response_model=RecallResponse,
    summary="Hybrid Vector + Chinese BM25 recall",
    description=(
        "Execute SQL-level ACL-enforced RRF hybrid search (vector similarity + jieba FTS), "
        "optional 1-2 hop light-graph expansion, optional cloud Rerank, fast-path `UserProfile` "
        "inclusion, bi-temporal `as_of` replay, and token budget assembly with timeout degradation."
    ),
    responses={401: _ERR_401, 422: _ERR_422, 429: _ERR_429, 503: _ERR_503},
)
async def recall(
    space_id: str,
    req: RecallRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> RecallResponse:
    return await engine.recall(ctx, space_id, req)


@app.get(
    "/v1/spaces/{space_id}/graph",
    tags=["graph"],
    response_model=GraphQueryResponse,
    summary="Query authorized relational light-graph subgraph",
    description=(
        "Query visibility-bucketed `entities`, `memory_links`, and compact authorized memory "
        "nodes in `space_id` via SQL-pushed tenant isolation, four-tier ACL, and optional "
        "bi-temporal `as_of` filtering (`hops` in `0..2`). Supports `format=json` (default) "
        "and `format=mermaid` (`text/vnd.mermaid` escaped `flowchart LR` view)."
    ),
    responses={
        200: {
            "content": {
                "text/vnd.mermaid": {
                    "schema": {"type": "string"},
                }
            }
        },
        401: _ERR_401,
        422: _ERR_422,
        429: _ERR_429,
    },
)
async def query_graph(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    entity: Annotated[str | None, Query()] = None,
    memory_id: Annotated[str | None, Query()] = None,
    hops: Annotated[int, Query(ge=0, le=2)] = 1,
    as_of: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    output_format: Annotated[Literal["json", "mermaid"], Query(alias="format")] = "json",
) -> Any:
    if output_format == "mermaid":
        mermaid_text = await engine.query_graph_mermaid(
            ctx,
            space_id,
            entity=entity,
            memory_id=memory_id,
            hops=hops,
            as_of=as_of,
            limit=limit,
        )
        return PlainTextResponse(
            content=mermaid_text,
            media_type="text/vnd.mermaid; charset=utf-8",
        )
    return await engine.query_graph(
        ctx,
        space_id,
        entity=entity,
        memory_id=memory_id,
        hops=hops,
        as_of=as_of,
        limit=limit,
    )


@app.post(
    "/v1/spaces/{space_id}/dream",
    tags=["dream"],
    response_model=DreamResponse,
    summary="Trigger visibility-bucketed Dream consolidation",
    description=(
        "Execute same-bucket redundant L1 deduplication, deterministic time-decay weight refresh, "
        "and L2_observation consolidation across caller-writable visibility buckets in `space_id`."
    ),
    responses={
        401: _ERR_401,
        403: _ERR_403,
        422: _ERR_422,
        429: _ERR_429,
        503: _ERR_503,
    },
)
async def run_dream(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    body: Annotated[DreamRequest, Body(default_factory=DreamRequest)],
) -> DreamResponse:
    return await engine.run_dream(ctx, space_id, body)


@app.post(
    "/v1/spaces/{space_id}/reflect",
    tags=["reflect"],
    response_model=ReflectResponse,
    summary="Bounded drill-down Q&A synthesis over authorized memory",
    description=(
        "Execute bounded <=3-hop SQL-ACL-enforced evidence collection (Profile, Slots, RRF + "
        "1-2 hop light graph, `L2_observation`, and optional hop-3 L0 provenance) within "
        "`budget_tokens` and `as_of`, synthesize a grounded answer with anti-hallucination "
        "`1..M` citations (strictly read-only by default), and enforce privacy anti-laundering, "
        "WriteGuard, ACL, and `review_policy` guards when `save_as_observation=true`."
    ),
    responses={
        401: _ERR_401,
        403: _ERR_403,
        410: _ERR_410,
        422: _ERR_422_GUARD,
        429: _ERR_429,
        502: _ERR_502,
        503: _ERR_503,
    },
)
async def reflect(
    space_id: str,
    body: ReflectRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> ReflectResponse:
    return await engine.reflect(ctx, space_id, body)


@app.put(
    "/v1/spaces/{space_id}/slots/{slot_key}",
    tags=["slots"],
    response_model=MemorySlot,
    summary="Create or CAS-update a structured slot",
    description=(
        "Validate `slot_key` and runtime value/schema, run WriteGuard PII redaction and "
        "prompt-injection checks, enforce optional CAS `expected_version` optimistic locking "
        "(`409` on mismatch), and sync Personal Markdown slot views if applicable."
    ),
    responses={
        401: _ERR_401,
        403: _ERR_403,
        409: _ERR_409,
        422: _ERR_422_GUARD,
        429: _ERR_429,
    },
)
async def upsert_slot(
    space_id: str,
    slot_key: str,
    req: SlotUpsertRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> MemorySlot:
    return await engine.upsert_slot(ctx, space_id, slot_key, req)


@app.get(
    "/v1/spaces/{space_id}/slots/{slot_key}",
    tags=["slots"],
    response_model=MemorySlot,
    summary="Read a single structured slot by key",
    description=(
        "Fetch a structured slot by `slot_key` enforcing tenant isolation, four-tier SQL ACL, "
        "optional `subject_id` filter, and bi-temporal `as_of` replay."
    ),
    responses={401: _ERR_401, 404: _ERR_404, 422: _ERR_422},
)
async def get_slot(
    space_id: str,
    slot_key: str,
    engine: EngineDep,
    ctx: ContextDep,
    subject_id: Annotated[str | None, Query()] = None,
    as_of: Annotated[datetime | None, Query()] = None,
) -> MemorySlot:
    slot = await engine.get_slot(
        ctx, space_id, slot_key, subject_id=subject_id, as_of=as_of
    )
    if slot is None:
        raise HTTPException(status_code=404, detail="Slot not found")
    return slot


@app.get(
    "/v1/spaces/{space_id}/slots",
    tags=["slots"],
    response_model=SlotListResponse,
    summary="List structured slots in a space",
    description=(
        "Enumerate structured slots in `space_id` with SQL-pushed tenant and four-tier ACL "
        "isolation, optional `subject_id`, `prefix`, and bi-temporal `as_of` filters."
    ),
    responses={401: _ERR_401, 422: _ERR_422},
)
async def list_slots(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    subject_id: Annotated[str | None, Query()] = None,
    prefix: Annotated[str | None, Query()] = None,
    as_of: Annotated[datetime | None, Query()] = None,
) -> SlotListResponse:
    slots = await engine.list_slots(
        ctx, space_id, subject_id=subject_id, prefix=prefix, as_of=as_of
    )
    return SlotListResponse(slots=slots)


@app.post(
    "/v1/spaces/{space_id}/slots/{slot_key}:invalidate",
    tags=["slots"],
    response_model=InvalidateResponse,
    summary="Bi-temporally invalidate a structured slot",
    description=(
        "Soft-invalidate an active structured slot at `valid_to` with optional CAS "
        "`expected_version` check (`409` on mismatch), record an audit revision, and refresh "
        "Personal Markdown slot projections if active."
    ),
    responses={
        401: _ERR_401,
        403: _ERR_403,
        404: _ERR_404,
        409: _ERR_409,
        422: _ERR_422,
    },
)
async def invalidate_slot(
    space_id: str,
    slot_key: str,
    engine: EngineDep,
    ctx: ContextDep,
    payload: Annotated[
        SlotInvalidateRequest, Body(default_factory=SlotInvalidateRequest)
    ],
) -> InvalidateResponse:
    ok = await engine.invalidate_slot(ctx, space_id, slot_key, payload)
    if not ok:
        raise HTTPException(status_code=404, detail="Slot not found")
    return InvalidateResponse(invalidated=True)


def _sanitize_validation_value(value: Any) -> Any:
    """Decode any raw bytes inside Pydantic error payloads so 422 JSON encoding never fails."""
    if isinstance(value, (bytes, bytearray)):
        return bytes(value).decode("utf-8", errors="replace")
    if isinstance(value, dict):
        return {k: _sanitize_validation_value(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_sanitize_validation_value(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_sanitize_validation_value(item) for item in value)
    return value


def _sanitize_validation_errors(exc: ValidationError) -> list[Any]:
    return [_sanitize_validation_value(err) for err in exc.errors()]


@app.post(
    "/v1/spaces/{space_id}/events",
    tags=["events"],
    response_model=BusinessEventResponse,
    summary="Ingest signed idempotent business event or CloudEvents 1.0 envelope",
    description=(
        "Verify optional `X-MemoHub-Signature-256` / `X-Hub-Signature-256` HMAC-SHA256 against "
        "exact raw request bytes before payload parsing. Accepts standard `BusinessEventRequest` "
        "or CNCF CloudEvents 1.0 (`application/cloudevents+json` / `specversion='1.0'`), "
        "enforcing L0 idempotency, structured slot projection, and automatic same-bucket "
        "`LinkType.CAUSAL` edges ordered by `occurred_at`."
    ),
    responses={
        401: _ERR_401_WEBHOOK,
        403: _ERR_403,
        422: _ERR_422_GUARD,
        429: _ERR_429,
    },
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "application/json": {
                    "schema": {
                        "oneOf": [
                            {"$ref": "#/components/schemas/BusinessEventRequest"},
                            {"$ref": "#/components/schemas/CloudEventEnvelope"},
                        ]
                    }
                },
                "application/cloudevents+json": {
                    "schema": {"$ref": "#/components/schemas/CloudEventEnvelope"}
                },
            },
        }
    },
)
async def ingest_event(
    space_id: str,
    request: Request,
    engine: EngineDep,
    ctx: ContextDep,
    x_memohub_signature_256: Annotated[
        str | None,
        Header(
            alias="X-MemoHub-Signature-256",
            description=(
                "Optional HMAC-SHA256 webhook signature (`sha256=<64-hex>`) "
                "over exact raw request body bytes."
            ),
        ),
    ] = None,
    x_hub_signature_256: Annotated[
        str | None,
        Header(
            alias="X-Hub-Signature-256",
            description=(
                "GitHub-compatible HMAC-SHA256 webhook signature (`sha256=<64-hex>`) "
                "over exact raw request body bytes."
            ),
        ),
    ] = None,
) -> BusinessEventResponse:
    raw_body = await request.body()
    signature_header = (
        x_memohub_signature_256
        if x_memohub_signature_256 is not None
        else x_hub_signature_256
    )
    engine.verify_event_signature(raw_body, signature_header)
    try:
        raw_text = raw_body.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise RequestValidationError(
            [
                {
                    "type": "json_invalid",
                    "loc": ("body",),
                    "msg": f"Invalid UTF-8 request body: {exc.reason}",
                    "input": raw_body.decode("utf-8", errors="replace"),
                }
            ]
        ) from exc
    content_type = (request.headers.get("content-type") or "").lower()
    is_cloudevent = "application/cloudevents+json" in content_type
    if not is_cloudevent:
        try:
            peek = json.loads(raw_text)
        except ValueError:
            peek = None
        if isinstance(peek, dict) and peek.get("specversion") == "1.0":
            is_cloudevent = True

    ce_envelope: CloudEventEnvelope | None = None
    req: BusinessEventRequest | None = None
    try:
        if is_cloudevent:
            ce_envelope = CloudEventEnvelope.model_validate_json(raw_text)
        else:
            req = BusinessEventRequest.model_validate_json(raw_text)
    except ValidationError as exc:
        raise RequestValidationError(_sanitize_validation_errors(exc)) from exc
    except ValueError as exc:
        raise RequestValidationError(
            [
                {
                    "type": "value_error",
                    "loc": ("body",),
                    "msg": str(exc),
                    "input": raw_text,
                }
            ]
        ) from exc
    if ce_envelope is not None:
        return await engine.ingest_cloudevent(ctx, space_id, ce_envelope)
    assert req is not None
    return await engine.ingest_event(ctx, space_id, req)


@app.patch(
    "/v1/spaces/{space_id}/config",
    tags=["reviews"],
    response_model=SpaceRecord,
    summary="Update space review_policy configuration",
    description=(
        "Update space-level `review_policy` (`none`, `restricted_only`, `team_and_restricted`, "
        "`all`) and optional `review_require_self_approval` flag. Restricted to space `owner`, "
        "`admin` role, or space-wide `ADMIN` ACL."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 422: _ERR_422},
)
async def update_space_config(
    space_id: str,
    req: SpaceConfigUpdateRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> SpaceRecord:
    return await engine.update_space_config(ctx, space_id, req)


@app.post(
    "/v1/spaces/{space_id}/reviews",
    status_code=201,
    tags=["reviews"],
    response_model=ReviewItem,
    summary="Submit a pending review_queue proposal",
    description=(
        "Validate, guard against prompt injection, and enqueue a pending `memory_item` or "
        "`slot_update` proposal into `review_queue` without polluting recall indexes."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 422: _ERR_422_GUARD},
)
async def submit_review(
    space_id: str,
    req: ReviewSubmitRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> ReviewItem:
    return await engine.submit_review(ctx, space_id, req)


@app.get(
    "/v1/spaces/{space_id}/reviews",
    tags=["reviews"],
    response_model=ReviewListResponse,
    summary="List caller-visible review_queue items",
    description=(
        "List `review_queue` proposals visible to the caller in `space_id` via SQL-pushed "
        "tenant, approver, and private-owner isolation filters."
    ),
    responses={401: _ERR_401, 422: _ERR_422},
)
async def list_reviews(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    status: Annotated[ReviewStatus | None, Query()] = None,
    kind: Annotated[ReviewKind | None, Query()] = None,
    subject_id: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> ReviewListResponse:
    reviews = await engine.list_reviews(
        ctx, space_id, status=status, kind=kind, subject_id=subject_id, limit=limit
    )
    return ReviewListResponse(reviews=reviews)


@app.get(
    "/v1/spaces/{space_id}/reviews/{review_id}",
    tags=["reviews"],
    response_model=ReviewItem,
    summary="Get a single review_queue proposal",
    description=(
        "Fetch a single review item by `review_id` when visible to the caller; hidden private "
        "or cross-tenant records return HTTP 404."
    ),
    responses={401: _ERR_401, 404: _ERR_404},
)
async def get_review(
    space_id: str,
    review_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> ReviewItem:
    item = await engine.get_review(ctx, space_id, review_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Review item not found")
    return item


@app.post(
    "/v1/spaces/{space_id}/reviews/{review_id}:approve",
    tags=["reviews"],
    response_model=ReviewItem,
    summary="Atomically approve and materialize a review_queue proposal",
    description=(
        "Approve a `pending` review item: materializes `memory_item` (vector + FTS + provenance) "
        "or CAS-applies `slot_update` (HTTP 409 on version drift) and writes `memory_revisions`."
    ),
    responses={
        401: _ERR_401,
        403: _ERR_403,
        404: _ERR_404,
        409: _ERR_409,
        422: _ERR_422_GUARD,
        503: _ERR_503,
    },
)
async def approve_review(
    space_id: str,
    review_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    req: ReviewDecisionRequest | None = None,
) -> ReviewItem:
    reason = req.reason if req is not None else ""
    item = await engine.approve_review(ctx, space_id, review_id, reason=reason)
    if item is None:
        raise HTTPException(status_code=404, detail="Review item not found")
    return item


@app.post(
    "/v1/spaces/{space_id}/reviews/{review_id}:reject",
    tags=["reviews"],
    response_model=ReviewItem,
    summary="Reject a pending review_queue proposal",
    description="Transition a `pending` review item to `rejected` (approvers only).",
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404, 409: _ERR_409},
)
async def reject_review(
    space_id: str,
    review_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    req: ReviewDecisionRequest | None = None,
) -> ReviewItem:
    reason = req.reason if req is not None else ""
    item = await engine.reject_review(ctx, space_id, review_id, reason=reason)
    if item is None:
        raise HTTPException(status_code=404, detail="Review item not found")
    return item


@app.post(
    "/v1/spaces/{space_id}/reviews/{review_id}:cancel",
    tags=["reviews"],
    response_model=ReviewItem,
    summary="Cancel a caller-submitted pending review_queue proposal",
    description="Allow the original submitter to cancel their own `pending` review item.",
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404, 409: _ERR_409},
)
async def cancel_review(
    space_id: str,
    review_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    req: ReviewDecisionRequest | None = None,
) -> ReviewItem:
    reason = req.reason if req is not None else ""
    item = await engine.cancel_review(ctx, space_id, review_id, reason=reason)
    if item is None:
        raise HTTPException(status_code=404, detail="Review item not found")
    return item


@app.post(
    "/v1/spaces/{space_id}/reviews/{review_id}:retract",
    tags=["reviews"],
    response_model=ReviewItem,
    summary="Retract an approved review_queue proposal with CAS protection",
    description=(
        "One-click retract for an `approved` review item: invalidates approved `memory_item` or "
        "restores pre-approval `memory_slot` value (HTTP 409 if the slot drifted to a newer "
        "version) while recording `memory_revisions`."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404, 409: _ERR_409},
)
async def retract_review(
    space_id: str,
    review_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    req: ReviewDecisionRequest | None = None,
) -> ReviewItem:
    reason = req.reason if req is not None else ""
    item = await engine.retract_review(ctx, space_id, review_id, reason=reason)
    if item is None:
        raise HTTPException(status_code=404, detail="Review item not found")
    return item


@app.get(
    "/v1/uri/ls",
    tags=["uri"],
    response_model=UriListResponse,
    summary="List mem:// virtual directory children",
    description=(
        "Enumerate ACL-visible virtual child directories and leaf memory nodes under a `mem://` "
        "URI prefix, optionally evaluated at historical timestamp `as_of`."
    ),
    responses={401: _ERR_401, 422: _ERR_422, 429: _ERR_429},
)
async def list_uri(
    space_id: Annotated[str, Query()],
    engine: EngineDep,
    ctx: ContextDep,
    uri: Annotated[str, Query()] = "mem://",
    as_of: Annotated[datetime | None, Query()] = None,
) -> UriListResponse:
    nodes = await engine.list_uri(ctx, space_id, uri, as_of=as_of)
    return UriListResponse(uri=uri, nodes=nodes)


@app.get(
    "/v1/uri/read",
    tags=["uri"],
    response_model=UriReadResponse,
    summary="Read progressive L0/L1/L2 mem:// URI view",
    description=(
        "Render progressive `L0` (one-line `.abstract`), `L1` (structured `.overview`), or `L2` "
        "(full text + provenance) views for a `mem://` URI under strict ACL and `as_of` filters."
    ),
    responses={401: _ERR_401, 410: _ERR_410, 422: _ERR_422, 429: _ERR_429, 502: _ERR_502},
)
async def read_uri(
    space_id: Annotated[str, Query()],
    engine: EngineDep,
    ctx: ContextDep,
    uri: Annotated[str, Query()] = "mem://",
    tier: Annotated[UriTier, Query()] = UriTier.L1,
    as_of: Annotated[datetime | None, Query()] = None,
) -> UriReadResponse:
    content = await engine.browse_uri(ctx, space_id, uri, tier, as_of=as_of)
    return UriReadResponse(uri=uri, tier=tier.value, content=content)


@app.post(
    "/v1/uri/grep",
    tags=["uri"],
    response_model=GrepResponse,
    summary="Exact or regex grep across ACL-authorized mem:// items",
    description=(
        "Search authorized `memory_items`, `resource_chunks`, `refs/*.md`, and `memory_slots` "
        "under `uri_prefix` using SQL-pushed 4-tier ACL, PG `FORCE RLS`, static ReDoS guards, "
        "and time-bounded line scanning with exact 1-based line numbers."
    ),
    responses={401: _ERR_401, 422: _ERR_422, 429: _ERR_429},
)
async def grep_uri(
    req: GrepRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> GrepResponse:
    return await engine.grep_uri(ctx, req)


@app.get(
    "/v1/spaces/{space_id}/resources",
    tags=["memory-core"],
    response_model=ResourceListResponse,
    summary="List authorized RAG document resources in a space",
    description=(
        "Enumerate `rag_only` document resources visible to the caller in `space_id` via "
        "SQL-pushed 4-tier ACL with optional `uri_prefix`, `tag`, `as_of`, and pagination."
    ),
    responses={401: _ERR_401, 422: _ERR_422},
)
async def list_resources(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    uri_prefix: Annotated[str | None, Query()] = None,
    tag: Annotated[str | None, Query()] = None,
    as_of: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ResourceListResponse:
    return await engine.list_resources(
        ctx,
        space_id,
        uri_prefix=uri_prefix,
        tag=tag,
        as_of=as_of,
        limit=limit,
        offset=offset,
    )


@app.get(
    "/v1/spaces/{space_id}/resources/{resource_id}",
    tags=["memory-core"],
    response_model=MemoryResource,
    summary="Get a single authorized RAG document resource",
    description=(
        "Fetch a single active `MemoryResource` by `resource_id` enforcing tenant isolation and "
        "four-tier SQL ACL (unauthorized or missing resources return HTTP 404)."
    ),
    responses={401: _ERR_401, 404: _ERR_404},
)
async def get_resource(
    space_id: str,
    resource_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> MemoryResource:
    resource = await engine.get_resource(ctx, space_id, resource_id)
    if resource is None:
        raise HTTPException(status_code=404, detail="Resource not found")
    return resource


@app.delete(
    "/v1/spaces/{space_id}/resources/{resource_id}",
    tags=["memory-core"],
    response_model=ResourceDeleteResponse,
    summary="Delete a RAG document resource and its chunks/tags",
    description=(
        "Enforce 4-tier write/delete ACL (owner-only for `private`) and atomically remove the "
        "resource, all `resource_chunks`, vector/FTS indexes, and associated `memory_tags`."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404},
)
async def delete_resource(
    space_id: str,
    resource_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> ResourceDeleteResponse:
    deleted = await engine.delete_resource(ctx, space_id, resource_id)
    if deleted is None:
        raise HTTPException(status_code=404, detail="Resource not found")
    return deleted


@app.get(
    "/v1/spaces/{space_id}/tags",
    tags=["memory-core"],
    response_model=TagListResponse,
    summary="List ACL-scoped entity and resource tags in a space",
    description=(
        "Aggregate distinct normalized lowercase tags visible to the caller across active "
        "`memory_items` and `memory_resources` in `space_id` with optional prefix & pagination."
    ),
    responses={401: _ERR_401, 422: _ERR_422},
)
async def list_space_tags(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    prefix: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> TagListResponse:
    return await engine.list_tags(ctx, space_id, prefix=prefix, limit=limit, offset=offset)


@app.get(
    "/v1/memories/{memory_id}",
    tags=["memory-core"],
    response_model=MemoryItem,
    summary="Get single memory item by ID",
    description=(
        "Fetch a single non-deleted memory item enforcing tenant isolation and four-tier ACL."
    ),
    responses={401: _ERR_401, 404: _ERR_404},
)
async def get_memory(
    memory_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> MemoryItem:
    item = await engine.get_memory(ctx, memory_id)
    if item is None:
        raise HTTPException(status_code=404, detail="Memory not found")
    if ctx.scoped_space_id is not None and item.space_id != ctx.scoped_space_id:
        raise HTTPException(
            status_code=403,
            detail=f"Scoped API key is restricted to space {ctx.scoped_space_id!r}",
        )
    return item


@app.patch(
    "/v1/memories/{memory_id}",
    tags=["governance"],
    response_model=MemoryItem,
    summary="Manually edit an active memory item",
    description=(
        "Update an active memory's text, L0 abstract, or attrs patch after running WriteGuard "
        "(PII redaction / prompt-injection rejection), recomputing embeddings, recording an "
        "immutable `memory_revisions` before/after audit entry, and enforcing four-tier write ACL."
    ),
    responses={
        401: _ERR_401,
        403: _ERR_403,
        404: _ERR_404,
        422: _ERR_422,
        429: _ERR_429,
    },
)
async def patch_memory_endpoint(
    memory_id: str,
    req: MemoryUpdateRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> MemoryItem:
    updated = await engine.update_memory(ctx, memory_id, req)
    if updated is None:
        raise HTTPException(status_code=404, detail="Memory not found")
    return updated


@app.post(
    "/v1/memories/{memory_id}:rollback",
    tags=["governance"],
    response_model=MemoryItem,
    summary="Roll back a memory item to a previous revision",
    description=(
        "Restore an active memory's text and summary from a prior `memory_revisions` snapshot "
        "(either explicit `revision_id` or latest prior text snapshot), re-embed, and append an "
        "immutable rollback revision while enforcing four-tier write ACL."
    ),
    responses={
        401: _ERR_401,
        403: _ERR_403,
        404: _ERR_404,
        422: _ERR_422,
        429: _ERR_429,
    },
)
async def rollback_memory_endpoint(
    memory_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    req: Annotated[MemoryRollbackRequest | None, Body()] = None,
) -> MemoryItem:
    restored = await engine.rollback_memory(ctx, memory_id, req)
    if restored is None:
        raise HTTPException(status_code=404, detail="Memory not found")
    return restored


@app.get(
    "/v1/memories/{memory_id}/provenance",
    tags=["governance"],
    response_model=list[MemorySource],
    summary="Get L0 provenance sources for a memory item",
    description="Return ACL-verified L0 `MemorySource` records supporting a derived memory item.",
    responses={401: _ERR_401, 410: _ERR_410, 502: _ERR_502},
)
async def get_memory_provenance(
    memory_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> list[MemorySource]:
    if ctx.scoped_space_id is not None:
        item = await engine.get_memory(ctx, memory_id)
        if item is not None and item.space_id != ctx.scoped_space_id:
            raise HTTPException(
                status_code=403,
                detail=f"Scoped API key is restricted to space {ctx.scoped_space_id!r}",
            )
    return await engine.get_provenance(ctx, memory_id)


@app.get(
    "/v1/memories/{memory_id}/revisions",
    tags=["governance"],
    response_model=list[MemoryRevision],
    summary="Get audit revision history for a memory item",
    description="Return chronological `MemoryRevision` audit entries visible to the caller.",
    responses={401: _ERR_401},
)
async def get_memory_revisions(
    memory_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> list[MemoryRevision]:
    if ctx.scoped_space_id is not None:
        item = await engine.get_memory(ctx, memory_id)
        if item is not None and item.space_id != ctx.scoped_space_id:
            raise HTTPException(
                status_code=403,
                detail=f"Scoped API key is restricted to space {ctx.scoped_space_id!r}",
            )
    return await engine.get_revisions(ctx, memory_id)


@app.post(
    "/v1/memories/{memory_id}:invalidate",
    tags=["governance"],
    response_model=InvalidateResponse,
    summary="Bi-temporally invalidate a memory item",
    description=(
        "Mark an active memory item `invalidated` at `valid_to` (preserving historical `as_of` "
        "replay), record an audit revision, and resync Personal Markdown projections if active."
    ),
    responses={401: _ERR_401, 404: _ERR_404, 422: _ERR_422},
)
async def invalidate_memory(
    memory_id: str,
    payload: InvalidatePayload,
    engine: EngineDep,
    ctx: ContextDep,
) -> InvalidateResponse:
    if ctx.scoped_space_id is not None:
        item = await engine.get_memory(ctx, memory_id)
        if item is not None and item.space_id != ctx.scoped_space_id:
            raise HTTPException(
                status_code=403,
                detail=f"Scoped API key is restricted to space {ctx.scoped_space_id!r}",
            )
    ts = payload.valid_to or datetime.now(UTC)
    ok = await engine.invalidate(ctx, memory_id, ts, payload.reason)
    if not ok:
        raise HTTPException(status_code=404, detail="Memory not found")
    return InvalidateResponse(invalidated=True)


@app.post(
    "/v1/spaces/{space_id}/archive",
    tags=["governance"],
    response_model=ArchiveResponse,
    summary="Archive eligible L0 sources to encrypted cold storage",
    description=(
        "Encrypt completed L0 `memory_sources` in `space_id` with per-subject envelope DEKs "
        "(`AES-256-GCM`), upload ciphertext to S3/MinIO/COS cold storage, persist integrity "
        "metadata in `cold_archive_blobs`, and replace DB source bodies with compact "
        "`[ARCHIVED:{source_id}]` placeholders while preserving `content_hash` idempotency. "
        "Restricted to space `owner` or `admin`."
    ),
    responses={
        401: _ERR_401,
        403: _ERR_403,
        422: _ERR_422,
        429: _ERR_429,
        502: _ERR_502,
        503: _ERR_503,
    },
)
async def archive_space_sources(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    body: Annotated[ArchiveRequest, Body(default_factory=ArchiveRequest)],
) -> ArchiveResponse:
    return await engine.archive_space_sources(ctx, space_id, body)


@app.delete(
    "/v1/subjects/{subject_id}/erasure",
    tags=["governance"],
    response_model=EraseSubjectResponse,
    summary="Cascade erase subject memories (GDPR/compliance)",
    description=(
        "Transactionally erase all L0 sources, L1 facts, vector rows, FTS entries, provenance, "
        "revisions, dual-layer profile, cold archive blobs, subject DEKs, and Personal Markdown "
        "files for `subject_id`. Pass `dry_run=true` for a read-only zero-side-effect preview."
    ),
    responses={
        401: _ERR_401,
        403: _ERR_403,
        422: _ERR_422,
        502: _ERR_502,
        503: _ERR_503,
    },
)
async def erase_subject(
    subject_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    space_id: Annotated[str | None, Query()] = None,
    dry_run: Annotated[bool, Query()] = False,
) -> EraseSubjectResponse:
    if dry_run:
        preview = await engine.preview_erasure(ctx, space_id, subject_id)
        return EraseSubjectResponse(
            subject_id=subject_id,
            erased={
                **preview.db_counts,
                "s3_archive_objects": preview.s3_archive_objects,
                "redis_cache_keys": preview.redis_cache_keys,
                "md_files": preview.md_files,
            },
            dry_run=True,
        )
    counts = await engine.erase_subject(ctx, space_id, subject_id)
    return EraseSubjectResponse(subject_id=subject_id, erased=counts, dry_run=False)


@app.post(
    "/v1/subjects/{subject_id}/erasure",
    tags=["governance"],
    response_model=ErasureExecuteResponse,
    summary="Preview or execute Right-to-be-Forgotten erasure with deletion certificate",
    description=(
        "When `dry_run=true`, returns a read-only zero-side-effect `ErasureImpactPreview` across "
        "all 13 subject tables, derived `L2_observation`s, S3 archive objects, active `DEK`s, "
        "Redis cache keys, and Personal `.md` files. When `dry_run=false`, validates signing key "
        "readiness before any mutation, executes full cascade erasure + subject `DEK` "
        "crypto-shredding, runs an independent zero-residue post-scan across DB/Redis/S3/`.md`, "
        "and persists an immutable zero-PII `HMAC-SHA256` signed `DeletionCertificate`."
    ),
    responses={
        401: _ERR_401,
        403: _ERR_403,
        422: _ERR_422,
        502: _ERR_502,
        503: _ERR_503,
    },
)
async def execute_subject_erasure(
    subject_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    body: Annotated[ErasureExecuteRequest, Body(default_factory=ErasureExecuteRequest)],
) -> ErasureExecuteResponse:
    return await engine.execute_erasure(ctx, subject_id, body)


@app.get(
    "/v1/erasure-requests",
    tags=["governance"],
    response_model=ErasureRequestListResponse,
    summary="List caller-visible erasure audit requests and deletion certificates",
    description=(
        "List immutable zero-PII `erasure_requests` records visible to the caller "
        "(SQL-isolated by tenant plus `admin` role, `requested_by`, or `subject_id_hash`)."
    ),
    responses={401: _ERR_401, 422: _ERR_422},
)
async def list_erasure_requests(
    engine: EngineDep,
    ctx: ContextDep,
    space_id: Annotated[str | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
) -> ErasureRequestListResponse:
    records = await engine.list_erasure_requests(ctx, space_id=space_id, limit=limit)
    return ErasureRequestListResponse(requests=records)


@app.get(
    "/v1/erasure-requests/{request_id}",
    tags=["governance"],
    response_model=ErasureRequestRecord,
    summary="Get a single erasure audit request and deletion certificate",
    description=(
        "Fetch a persisted zero-PII `ErasureRequestRecord` if visible to the caller; "
        "missing, cross-tenant, or unauthorized records return HTTP 404."
    ),
    responses={401: _ERR_401, 404: _ERR_404},
)
async def get_erasure_request(
    request_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> ErasureRequestRecord:
    record = await engine.get_erasure_request(ctx, request_id)
    if record is None:
        raise HTTPException(status_code=404, detail="Erasure request not found")
    return record


@app.post(
    "/v1/erasure-requests/{request_id}:verify",
    tags=["governance"],
    response_model=CertificateVerifyResponse,
    summary="Verify HMAC-SHA256 signature and tamper integrity of a deletion certificate",
    description=(
        "Run constant-time SHA-256 + `HMAC-SHA256` signature and DB-column cross-consistency "
        "verification on a persisted deletion certificate, flagging any tamper with "
        "`tampered=true`. Returns HTTP 404 if missing or invisible to the caller."
    ),
    responses={401: _ERR_401, 404: _ERR_404},
)
async def verify_erasure_certificate(
    request_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> CertificateVerifyResponse:
    result = await engine.verify_erasure_certificate(ctx, request_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Erasure request not found")
    return result


@app.get(
    "/v1/tenants/{tenant_id}/quotas",
    tags=["governance"],
    response_model=TenantQuotaRecord,
    summary="Read configured tenant resource quotas",
    description=(
        "Return per-tenant quota limits (`max_qps`, `monthly_token_budget`, "
        "`max_active_memories`, `max_storage_bytes`; `null` means unlimited). "
        "Restricted to `admin` role within the matching tenant."
    ),
    responses={401: _ERR_401, 403: _ERR_403},
)
async def get_tenant_quota(
    tenant_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> TenantQuotaRecord:
    return await engine.get_tenant_quota(ctx, tenant_id)


@app.put(
    "/v1/tenants/{tenant_id}/quotas",
    tags=["governance"],
    response_model=TenantQuotaRecord,
    summary="Configure or update tenant resource quotas",
    description=(
        "Upsert per-tenant real-time quota limits (`max_qps`, `monthly_token_budget`, "
        "`max_active_memories`, `max_storage_bytes`; `null` removes the limit) and "
        "immediately invalidate cached quota state. Restricted to `admin` role within "
        "the matching tenant."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 422: _ERR_422},
)
async def update_tenant_quota(
    tenant_id: str,
    req: TenantQuotaUpdateRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> TenantQuotaRecord:
    return await engine.update_tenant_quota(ctx, tenant_id, req)


@app.get(
    "/v1/tenants/{tenant_id}/usage",
    tags=["governance"],
    response_model=TenantUsageSummaryResponse,
    summary="Query multi-dimensional tenant token and USD cost ledger",
    description=(
        "Aggregate immutable zero-PII `usage_ledger` totals and breakdowns by operation "
        "(`extract`, `consolidate`, `reflect`, `embed`, `rerank`), model, space, and UTC "
        "day alongside current configured quotas and live resource usage. Restricted to "
        "`admin` role within the matching tenant."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 422: _ERR_422},
)
async def get_tenant_usage(
    tenant_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    from_ts: Annotated[datetime | None, Query()] = None,
    to_ts: Annotated[datetime | None, Query()] = None,
    space_id: Annotated[str | None, Query()] = None,
    operation: Annotated[UsageOperation | None, Query()] = None,
) -> TenantUsageSummaryResponse:
    return await engine.get_tenant_usage(
        ctx,
        tenant_id,
        from_ts=from_ts,
        to_ts=to_ts,
        space_id=space_id,
        operation=operation,
    )


@app.post(
    "/v1/spaces/{space_id}/memories/{memory_id}:invalidate",
    tags=["memory-core"],
    response_model=MemoryInvalidateResponse,
    summary="Invalidate a single memory and cascade retraction recalculation",
    description=(
        "Bi-temporally invalidate an active memory item under write ACL and cascade "
        "retractions into dependent L2_observations (invalidating orphaned observations "
        "or locally recalculating observations that still have surviving active parents)."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404, 422: _ERR_422},
)
async def invalidate_memory_endpoint(
    space_id: str,
    memory_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    payload: Annotated[
        MemoryInvalidateRequest, Body(default_factory=MemoryInvalidateRequest)
    ],
) -> MemoryInvalidateResponse:
    res = await engine.invalidate_memory(ctx, space_id, memory_id, payload)
    if not res.invalidated:
        raise HTTPException(status_code=404, detail="Memory not found or write access denied")
    return res


@app.post(
    "/v1/spaces/{space_id}/memories/{memory_id}:feedback",
    tags=["memory-core"],
    response_model=MemoryFeedbackResponse,
    summary="Record positive or negative ranking feedback on a memory",
    description=(
        "Update bounded positive/negative feedback counters and ranking multiplier "
        "(`0.5..1.5`) on an active memory (especially procedure SOPs) with revision audit."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404, 422: _ERR_422},
)
async def memory_feedback_endpoint(
    space_id: str,
    memory_id: str,
    req: MemoryFeedbackRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> MemoryFeedbackResponse:
    res = await engine.record_memory_feedback(ctx, space_id, memory_id, req)
    if res is None:
        raise HTTPException(status_code=404, detail="Memory not found")
    return res


@app.post(
    "/v1/spaces/{space_id}/memories:semantic-forget",
    tags=["governance"],
    response_model=SemanticForgetResponse,
    summary="ACL-enforced semantic forget with dry_run=true default preview",
    description=(
        "Search authorized memories matching a semantic query. Defaults to `dry_run=true` "
        "with zero side effects; `dry_run=false` invalidates matched memories the caller "
        "may write and cascades observation retraction recalculation."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 422: _ERR_422, 429: _ERR_429},
)
async def semantic_forget_endpoint(
    space_id: str,
    req: SemanticForgetRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> SemanticForgetResponse:
    return await engine.semantic_forget(ctx, space_id, req)


@app.get(
    "/v1/spaces/{space_id}/insights",
    tags=["dream"],
    response_model=InsightsListResponse,
    summary="Read-only authorized listing of L2 observations and evolved procedures",
    description=(
        "List active `L2_observation` insights strictly enforced by SQL 4-tier ACL, "
        "filterable by evolution track (`all`, `observation`, `procedure`) and visibility."
    ),
    responses={401: _ERR_401, 403: _ERR_403},
)
async def list_insights_endpoint(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    track: Annotated[Literal["all", "observation", "procedure"], Query()] = "all",
    visibility: Annotated[Visibility | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> InsightsListResponse:
    return await engine.list_insights(
        ctx, space_id, track=track, visibility=visibility, limit=limit, offset=offset
    )


@app.post(
    "/v1/spaces/{space_id}/mental-models",
    tags=["dream"],
    response_model=MentalModelRecord,
    summary="Create or update a zero-LLM standing Mental Model topic page",
    description=(
        "Build a standing Markdown topic page strictly from memories in the same "
        "`(visibility, owner_scope)` bucket (zero private-to-team laundering) and cache it."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 422: _ERR_422, 429: _ERR_429},
)
async def create_mental_model_endpoint(
    space_id: str,
    req: MentalModelCreateRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> MentalModelRecord:
    return await engine.create_mental_model(ctx, space_id, req)


@app.get(
    "/v1/spaces/{space_id}/mental-models",
    tags=["dream"],
    response_model=MentalModelListResponse,
    summary="List authorized standing Mental Models in a space",
    description=(
        "List authorized standing Mental Model topic pages in `space_id` strictly under "
        "SQL 4-tier ACL and PostgreSQL FORCE RLS."
    ),
    responses={401: _ERR_401, 403: _ERR_403},
)
async def list_mental_models_endpoint(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    visibility: Annotated[Visibility | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> MentalModelListResponse:
    return await engine.list_mental_models(
        ctx, space_id, visibility=visibility, limit=limit, offset=offset
    )


@app.get(
    "/v1/spaces/{space_id}/mental-models/{slug}",
    tags=["dream"],
    response_model=MentalModelRecord,
    summary="Zero-LLM millisecond read of a standing Mental Model topic page",
    description=(
        "Read a standing Mental Model topic page by slug with zero LLM calls, preferring "
        "caller-scope-isolated hot cache before SQL 4-tier ACL fallback."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404},
)
async def get_mental_model_endpoint(
    space_id: str,
    slug: str,
    engine: EngineDep,
    ctx: ContextDep,
    visibility: Annotated[Visibility | None, Query()] = None,
) -> MentalModelRecord:
    found = await engine.get_mental_model(ctx, space_id, slug, visibility=visibility)
    if found is None:
        raise HTTPException(status_code=404, detail="Mental model not found")
    return found


@app.post(
    "/v1/spaces/{space_id}/mental-models/{slug}:refresh",
    tags=["dream"],
    response_model=MentalModelRecord,
    summary="Incrementally refresh a standing Mental Model inside its visibility bucket",
    description=(
        "Re-aggregate active memories strictly within the Mental Model's `(visibility, "
        "owner_scope)` bucket, bump its version, and refresh hot caches."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404, 429: _ERR_429},
)
async def refresh_mental_model_endpoint(
    space_id: str,
    slug: str,
    engine: EngineDep,
    ctx: ContextDep,
    visibility: Annotated[Visibility | None, Query()] = None,
    top_k: Annotated[int, Query(ge=1, le=50)] = 12,
) -> MentalModelRecord:
    refreshed = await engine.refresh_mental_model(
        ctx, space_id, slug, visibility=visibility, top_k=top_k
    )
    if refreshed is None:
        raise HTTPException(status_code=404, detail="Mental model not found")
    return refreshed


@app.delete(
    "/v1/spaces/{space_id}/mental-models/{slug}",
    tags=["dream"],
    response_model=MentalModelDeleteResponse,
    summary="Delete a standing Mental Model enforcing write ACL",
    description=(
        "Delete a standing Mental Model by slug after verifying SQL write ACL and "
        "immediately invalidate space Mental Model caches."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404},
)
async def delete_mental_model_endpoint(
    space_id: str,
    slug: str,
    engine: EngineDep,
    ctx: ContextDep,
    visibility: Annotated[Visibility | None, Query()] = None,
) -> MentalModelDeleteResponse:
    res = await engine.delete_mental_model(ctx, space_id, slug, visibility=visibility)
    if not res.deleted:
        raise HTTPException(status_code=404, detail="Mental model not found")
    return res


@app.post(
    "/v1/spaces/{space_id}/entity-aliases",
    tags=["graph"],
    response_model=EntityAliasRecord,
    summary="Register a same-visibility-bucket alias for an authorized entity",
    description=(
        "Bind an alias string to an existing authorized entity strictly inside the target "
        "entity's `(visibility, owner_scope)` bucket for lightweight entity resolution."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 422: _ERR_422},
)
async def create_entity_alias_endpoint(
    space_id: str,
    req: EntityAliasCreateRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> EntityAliasRecord:
    return await engine.create_entity_alias(ctx, space_id, req)


@app.get(
    "/v1/spaces/{space_id}/entity-aliases",
    tags=["graph"],
    response_model=EntityAliasListResponse,
    summary="List authorized entity aliases in a space",
    description=(
        "List authorized entity aliases in `space_id` (optionally filtered by `entity_id`) "
        "strictly under SQL 4-tier ACL and PostgreSQL FORCE RLS."
    ),
    responses={401: _ERR_401, 403: _ERR_403},
)
async def list_entity_aliases_endpoint(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    entity_id: Annotated[str | None, Query()] = None,
) -> EntityAliasListResponse:
    return await engine.list_entity_aliases(ctx, space_id, entity_id=entity_id)


@app.post(
    "/v1/spaces/{space_id}/compact-context",
    tags=["memory-core"],
    response_model=CompactContextResponse,
    summary="Goal-aware context compaction with WriteGuard refs offloading",
    description=(
        "Compact long conversation histories within `budget_tokens` while deterministically "
        "preserving `system`, `pinned=true`, and recent `keep_recent_turns` turns losslessly. "
        "Low-value bulky or `tool` turns pass through WriteGuard and offload to recoverable "
        "`mem://.../refs/{source_id}.md` pointers; optional Decision Model scoring logs usage "
        "under `UsageOperation.COMPACT`."
    ),
    responses={
        401: _ERR_401,
        403: _ERR_403,
        422: _ERR_422,
        429: _ERR_429,
        503: _ERR_503,
    },
)
async def compact_context_endpoint(
    space_id: str,
    req: CompactContextRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> CompactContextResponse:
    return await engine.compact_context(ctx, space_id, req)


@app.post(
    "/v1/spaces/{space_id}/re-extract",
    tags=["governance"],
    response_model=ReExtractResponse,
    summary="Preview or batch re-extract active memories by prompt_version",
    description=(
        "Find active L1 memories in `space_id` matching `from_prompt_version` under caller ACL. "
        "Defaults to `dry_run=true` zero-side-effect preview; when `dry_run=false`, re-extracts "
        "linked L0 sources under the current `prompt_version` and supersedes prior items."
    ),
    responses={
        401: _ERR_401,
        403: _ERR_403,
        422: _ERR_422,
        429: _ERR_429,
    },
)
async def re_extract_space_endpoint(
    space_id: str,
    req: ReExtractRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> ReExtractResponse:
    return await engine.re_extract_space(ctx, space_id, req)


@app.post(
    "/v1/spaces/{space_id}/keys",
    tags=["governance"],
    response_model=ScopedApiKeyCreateResponse,
    summary="Create a space-scoped API key",
    description=(
        "Issue a least-privilege API key bound strictly to `space_id`. Only the SHA-256 hash is "
        "persisted in `scoped_api_keys`; the plaintext `mh_sk_...` secret is returned once."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 422: _ERR_422},
)
async def create_scoped_api_key_endpoint(
    space_id: str,
    req: ScopedApiKeyCreateRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> ScopedApiKeyCreateResponse:
    return await engine.create_scoped_api_key(ctx, space_id, req)


@app.get(
    "/v1/spaces/{space_id}/keys",
    tags=["governance"],
    response_model=ScopedApiKeyListResponse,
    summary="List space-scoped API key metadata",
    description=(
        "Return space-scoped API key summaries (`id`, `name`, `key_prefix`, `permissions`, "
        "`expires_at`, `revoked_at`) without ever exposing plaintext keys or hashes."
    ),
    responses={401: _ERR_401, 403: _ERR_403},
)
async def list_scoped_api_keys_endpoint(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> ScopedApiKeyListResponse:
    return await engine.list_scoped_api_keys(ctx, space_id)


@app.delete(
    "/v1/spaces/{space_id}/keys/{key_id}",
    tags=["governance"],
    response_model=ScopedApiKeyRevokeResponse,
    summary="Revoke a space-scoped API key",
    description=(
        "Immediately revoke a space-scoped API key so subsequent requests using it return HTTP 401."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404},
)
async def revoke_scoped_api_key_endpoint(
    space_id: str,
    key_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> ScopedApiKeyRevokeResponse:
    res = await engine.revoke_scoped_api_key(ctx, space_id, key_id)
    if not res.revoked:
        raise HTTPException(status_code=404, detail="Scoped API key not found or already revoked")
    return res


def _build_content_disposition(filename: str) -> str:
    """Build RFC 5987 safe inline Content-Disposition header supporting UTF-8 filenames."""
    clean = "".join(
        ch for ch in filename if ord(ch) >= 32 and ch not in {'"', "\\", "/", "\r", "\n"}
    )
    clean = clean.strip() or "attachment.bin"
    ascii_fallback = (
        "".join(ch if 32 <= ord(ch) < 127 else "_" for ch in clean) or "attachment.bin"
    )
    encoded = quote(clean, safe="")
    return f"inline; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"


@app.post(
    "/v1/spaces/{space_id}/attachments",
    tags=["attachments"],
    response_model=AttachmentIngestResponse,
    summary="Upload and parse a governed multimodal attachment",
    description=(
        "Upload an image, PDF, Markdown/code file, or audio/video clip into `space_id`. "
        "Validates magic bytes and MIME types, stores encrypted/controlled binary payload via "
        "dual-profile `AttachmentBlobStore`, parses via pluggable pure-HTTP VLM / MinerU / ASR / "
        "Markdown-Code parsers (sync or async), sanitizes 100% of extracted text with WriteGuard, "
        "and indexes according to `ingest_mode` (default `both` for images, `rag_only` otherwise)."
    ),
    responses={
        202: {
            "model": AttachmentIngestResponse,
            "description": "Attachment persisted and queued for asynchronous background parsing.",
        },
        401: _ERR_401,
        403: _ERR_403,
        413: _ERR_413,
        422: _ERR_422_GUARD,
        429: _ERR_429,
        502: _ERR_502,
        503: _ERR_503,
    },
)
async def upload_attachment_endpoint(
    space_id: str,
    response: Response,
    engine: EngineDep,
    ctx: ContextDep,
    file: Annotated[UploadFile, File(...)],
    subject_id: Annotated[str | None, Form()] = None,
    visibility: Annotated[Visibility | None, Form()] = None,
    ingest_mode: Annotated[AttachmentIngestMode | None, Form()] = None,
    parse_mode: Annotated[AttachmentParseMode, Form()] = "auto",
    tags: Annotated[str | None, Form()] = None,
    prompt_hint: Annotated[str | None, Form()] = None,
    uri_hint: Annotated[str | None, Form()] = None,
) -> AttachmentIngestResponse:
    max_bytes = int(engine.cfg.attachment_max_bytes)
    raw = await file.read(max_bytes + 1)
    if len(raw) > max_bytes:
        raise HTTPException(
            status_code=413,
            detail=(
                f"Attachment payload exceeds maximum configured limit "
                f"({max_bytes} bytes)."
            ),
        )
    tag_list = [t.strip() for t in tags.split(",") if t.strip()] if tags else None
    result = await engine.ingest_attachment(
        ctx,
        space_id,
        filename=file.filename or "upload.bin",
        content=raw,
        declared_media_type=file.content_type,
        subject_id=subject_id,
        visibility=visibility,
        ingest_mode=ingest_mode,
        parse_mode=parse_mode,
        tags=tag_list,
        prompt_hint=prompt_hint,
        uri_hint=uri_hint,
    )
    if result.attachment.parse_status == AttachmentParseStatus.PENDING:
        response.status_code = 202
    return result


@app.get(
    "/v1/spaces/{space_id}/attachments",
    tags=["attachments"],
    response_model=AttachmentListResponse,
    summary="List authorized multimodal attachments in a space",
    description=(
        "List active multimodal attachments visible to the caller in `space_id` under SQL-pushed "
        "four-tier ACL and PostgreSQL `FORCE RLS`, with optional `modality` and `parse_status` "
        "filters."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 429: _ERR_429},
)
async def list_attachments_endpoint(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    modality: Annotated[AttachmentModality | None, Query()] = None,
    parse_status: Annotated[AttachmentParseStatus | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AttachmentListResponse:
    return await engine.list_attachments(
        ctx,
        space_id,
        modality=modality,
        parse_status=parse_status,
        limit=limit,
        offset=offset,
    )


@app.get(
    "/v1/attachments/{attachment_id}",
    tags=["attachments"],
    response_model=AttachmentRecord,
    summary="Get multimodal attachment metadata and parse status",
    description=(
        "Fetch metadata, parse lifecycle state, WriteGuard audit flags, and extracted text for "
        "an active attachment enforcing SQL four-tier ACL and space-scoped API key boundaries."
    ),
    responses={401: _ERR_401, 404: _ERR_404},
)
async def get_attachment_endpoint(
    attachment_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> AttachmentRecord:
    att = await engine.get_attachment(ctx, attachment_id)
    if att is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    return att


@app.get(
    "/v1/attachments/{attachment_id}/content",
    tags=["attachments"],
    response_class=Response,
    summary="Stream ACL-protected original attachment bytes",
    description=(
        "Verify SQL four-tier ACL and space-scoped API key boundaries, decrypt KMS envelope "
        "ciphertext (when enabled), verify SHA-256 integrity, and return the original binary bytes."
    ),
    responses={
        200: {
            "description": "Original verified attachment binary bytes.",
            "content": {
                "application/octet-stream": {
                    "schema": {"type": "string", "format": "binary"}
                }
            },
        },
        401: _ERR_401,
        404: _ERR_404,
        410: _ERR_410,
        429: _ERR_429,
        502: _ERR_502,
        503: _ERR_503,
    },
)
async def get_attachment_content_endpoint(
    attachment_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> Response:
    found = await engine.get_attachment_content(ctx, attachment_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    att, raw = found
    return Response(
        content=raw,
        media_type=att.media_type,
        headers={
            "Content-Disposition": _build_content_disposition(att.filename),
            "X-Content-Type-Options": "nosniff",
            "Cache-Control": "private, no-store",
        },
    )


@app.post(
    "/v1/attachments/{attachment_id}:reparse",
    tags=["attachments"],
    response_model=AttachmentIngestResponse,
    summary="Re-parse an existing multimodal attachment",
    description=(
        "Decrypt the stored original attachment payload and re-run parsing, WriteGuard "
        "sanitization, and indexing with optional updated `ingest_mode`, `parse_mode`, or "
        "`prompt_hint`."
    ),
    responses={
        202: {
            "model": AttachmentIngestResponse,
            "description": "Attachment re-parse scheduled asynchronously.",
        },
        401: _ERR_401,
        403: _ERR_403,
        404: _ERR_404,
        410: _ERR_410,
        422: _ERR_422_GUARD,
        429: _ERR_429,
        502: _ERR_502,
        503: _ERR_503,
    },
)
async def reparse_attachment_endpoint(
    attachment_id: str,
    response: Response,
    engine: EngineDep,
    ctx: ContextDep,
    req: Annotated[
        AttachmentReparseRequest | None, Body()
    ] = None,
) -> AttachmentIngestResponse:
    res = await engine.reparse_attachment(
        ctx, attachment_id, req if req is not None else AttachmentReparseRequest()
    )
    if res is None:
        raise HTTPException(status_code=404, detail="Attachment not found")
    if res.attachment.parse_status == AttachmentParseStatus.PENDING:
        response.status_code = 202
    return res


@app.delete(
    "/v1/attachments/{attachment_id}",
    tags=["attachments"],
    response_model=AttachmentDeleteResponse,
    summary="Delete a multimodal attachment, its blob, and linked RAG resource",
    description=(
        "Enforce write ACL and owner boundaries, remove the physical binary payload from "
        "local/S3 storage, soft-delete the `memory_attachments` row, and delete any linked "
        "`memory_resources` document."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404, 503: _ERR_503},
)
async def delete_attachment_endpoint(
    attachment_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> AttachmentDeleteResponse:
    res = await engine.delete_attachment(ctx, attachment_id)
    if not res.deleted:
        raise HTTPException(status_code=404, detail="Attachment not found")
    return res


@app.post(
    "/v1/spaces/{space_id}/connectors",
    tags=["connectors"],
    response_model=SyncConnectorRecord,
    summary="Register or update an external sync connector",
    description=(
        "Upsert a governed external sync connector under `space_id`. Credentials MUST be "
        "`env:<VAR_NAME>` references (zero plaintext secrets in DB), and `team` visibility "
        "requires space `owner` or tenant `admin` role."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 422: _ERR_422, 429: _ERR_429},
)
async def create_connector_endpoint(
    space_id: str,
    req: ConnectorCreateRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> SyncConnectorRecord:
    return await engine.create_connector(ctx, space_id, req)


@app.get(
    "/v1/spaces/{space_id}/connectors",
    tags=["connectors"],
    response_model=ConnectorListResponse,
    summary="List authorized sync connectors in a space",
    description=(
        "List sync connectors visible to the caller in `space_id` under SQL four-tier ACL and "
        "PostgreSQL `FORCE RLS`, including active cursor counts."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 429: _ERR_429},
)
async def list_connectors_endpoint(
    space_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    kind: Annotated[ConnectorKind | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> ConnectorListResponse:
    return await engine.list_connectors(
        ctx, space_id, kind=kind, limit=limit, offset=offset
    )


@app.get(
    "/v1/connectors/{connector_id}",
    tags=["connectors"],
    response_model=SyncConnectorRecord,
    summary="Get sync connector metadata and status",
    description=(
        "Return a single sync connector record enforcing SQL four-tier ACL and space-scoped "
        "API key isolation."
    ),
    responses={401: _ERR_401, 404: _ERR_404},
)
async def get_connector_endpoint(
    connector_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> SyncConnectorRecord:
    conn = await engine.get_connector(ctx, connector_id)
    if conn is None:
        raise HTTPException(status_code=404, detail="Connector not found")
    return conn


@app.delete(
    "/v1/connectors/{connector_id}",
    tags=["connectors"],
    response_model=ConnectorDeleteResponse,
    summary="Delete a sync connector and its cursor ledger",
    description=(
        "Enforce item-level write ACL and delete the sync connector together with its "
        "cursor rows."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404},
)
async def delete_connector_endpoint(
    connector_id: str,
    engine: EngineDep,
    ctx: ContextDep,
) -> ConnectorDeleteResponse:
    res = await engine.delete_connector(ctx, connector_id)
    if not res.deleted:
        raise HTTPException(status_code=404, detail="Connector not found")
    return res


@app.put(
    "/v1/connectors/{connector_id}/cursors",
    tags=["connectors"],
    response_model=SyncCursorRecord,
    summary="Upsert an incremental sync cursor entry",
    description=(
        "Record or update an external item's SHA-256 / ETag cursor and linked resource, "
        "attachment, or L0 source identifier under connector write ACL."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404, 422: _ERR_422, 429: _ERR_429},
)
async def upsert_cursor_endpoint(
    connector_id: str,
    req: SyncCursorUpsertRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> SyncCursorRecord:
    rec = await engine.upsert_cursor(ctx, connector_id, req)
    if rec is None:
        raise HTTPException(status_code=404, detail="Connector not found")
    return rec


@app.get(
    "/v1/connectors/{connector_id}/cursors",
    tags=["connectors"],
    response_model=SyncCursorListResponse,
    summary="List sync cursor entries for a connector",
    description=(
        "List incremental sync cursors for an authorized connector with optional `status` filter "
        "(`active`, `tombstoned`, `error`)."
    ),
    responses={401: _ERR_401, 404: _ERR_404},
)
async def list_cursors_endpoint(
    connector_id: str,
    engine: EngineDep,
    ctx: ContextDep,
    status: Annotated[SyncCursorStatus | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=1000)] = 500,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> SyncCursorListResponse:
    res = await engine.list_cursors(
        ctx, connector_id, status=status, limit=limit, offset=offset
    )
    if res is None:
        raise HTTPException(status_code=404, detail="Connector not found")
    return res


@app.post(
    "/v1/connectors/{connector_id}:tombstone",
    tags=["connectors"],
    response_model=SyncTombstoneResponse,
    summary="Tombstone deleted upstream items and cascade observation retraction",
    description=(
        "Mark deleted upstream `external_ids` as `tombstoned`, delete linked RAG resources and "
        "attachments, invalidate derived L1 memories, and trigger `RetractionService` to "
        "retract or recalculate affected `L2_observation` records."
    ),
    responses={401: _ERR_401, 403: _ERR_403, 404: _ERR_404, 422: _ERR_422, 429: _ERR_429},
)
async def tombstone_connector_items_endpoint(
    connector_id: str,
    req: SyncTombstoneRequest,
    engine: EngineDep,
    ctx: ContextDep,
) -> SyncTombstoneResponse:
    res = await engine.tombstone_connector_items(ctx, connector_id, req)
    if res is None:
        raise HTTPException(status_code=404, detail="Connector not found")
    return res


def _custom_openapi() -> dict[str, Any]:
    if app.openapi_schema:
        return app.openapi_schema
    schema = get_openapi(
        title=app.title,
        version=app.version,
        summary=app.summary,
        description=app.description,
        openapi_version=app.openapi_version,
        tags=app.openapi_tags,
        routes=app.routes,
    )
    components = schema.setdefault("components", {})
    schemas = components.setdefault("schemas", {})
    if "BusinessEventRequest" not in schemas or "CloudEventEnvelope" not in schemas:
        _, extra_defs = models_json_schema(
            [
                (BusinessEventRequest, "validation"),
                (CloudEventEnvelope, "validation"),
            ],
            ref_template="#/components/schemas/{model}",
        )
        for def_name, def_schema in extra_defs.get("$defs", {}).items():
            schemas.setdefault(def_name, def_schema)
    security_schemes = components.setdefault("securitySchemes", {})
    security_schemes["BearerAuth"] = {
        "type": "http",
        "scheme": "bearer",
        "bearerFormat": "API Key",
        "description": (
            "Team/Infra authentication via `Authorization: Bearer <MEMOHUB_API_KEY>`. "
            "Enforced on `/v1/*` and accepted on `/compat/mem0/*` when `MEMOHUB_MODE=team` "
            "and `MEMOHUB_API_KEY` is configured."
        ),
    }
    security_schemes["Mem0TokenAuth"] = {
        "type": "apiKey",
        "in": "header",
        "name": "Authorization",
        "description": (
            "Mem0 SDK compatibility header `Authorization: Token <MEMOHUB_API_KEY>`. "
            "Accepted on `/compat/mem0/*` in Team mode."
        ),
    }
    for path, path_item in schema.get("paths", {}).items():
        if not isinstance(path_item, dict):
            continue
        if path.startswith("/v1/") or path == "/metrics":
            sec: list[dict[str, list[str]]] | None = [{"BearerAuth": []}]
        elif path.startswith("/compat/mem0/"):
            sec = [{"BearerAuth": []}, {"Mem0TokenAuth": []}]
        else:
            sec = None
        if sec is not None:
            for method, operation in path_item.items():
                if method.lower() in {"get", "post", "put", "patch", "delete"} and isinstance(
                    operation, dict
                ):
                    operation.setdefault("security", sec)
    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = _custom_openapi  # type: ignore[method-assign]


def main() -> None:
    uvicorn.run("memohub.api.app:app", host=settings.host, port=settings.port, reload=False)


if __name__ == "__main__":
    main()
