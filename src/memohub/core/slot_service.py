"""Pure-Python domain validation, webhook HMAC verification, and business event adapters."""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import re
from collections.abc import Callable
from typing import Any

from pydantic import BaseModel, model_validator

from memohub.exceptions import InvalidInputError, SignatureVerificationError
from memohub.models import (
    BusinessEventKind,
    BusinessEventRequest,
    CloudEventEnvelope,
    SlotSchemaSpec,
    SlotUpsertRequest,
    SlotValueType,
)

_SLOT_KEY_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}\Z")
_REPO_SLUG_RE = re.compile(r"[^a-z0-9_-]+")
_URI_SEGMENT_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,127}\Z")
_SHA256_HEX_RE = re.compile(r"[0-9a-fA-F]{64}", re.ASCII)

_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)


def validate_slot_key(slot_key: str) -> str:
    """Validate slot_key against path-traversal, Windows device names, and format rules."""
    if not isinstance(slot_key, str):
        raise InvalidInputError("slot_key must be a string")
    if "\x00" in slot_key:
        raise InvalidInputError("slot_key must not contain null bytes")
    if ".." in slot_key or slot_key.endswith("."):
        raise InvalidInputError(
            f"Unsafe slot_key {slot_key!r}: '..' and trailing '.' are forbidden"
        )
    if not _SLOT_KEY_RE.fullmatch(slot_key):
        raise InvalidInputError(
            f"Invalid slot_key {slot_key!r}: must match ^[a-zA-Z0-9][a-zA-Z0-9._-]{{0,127}}$"
        )
    stem = slot_key.split(".", 1)[0].upper()
    if stem in _WINDOWS_RESERVED_NAMES:
        raise InvalidInputError(
            f"Reserved Windows stem {stem!r} is not allowed in slot_key {slot_key!r}"
        )
    return slot_key


def _validate_json_container(value: dict[Any, Any] | list[Any], kind: str) -> None:
    """Verify container is acyclic, finite JSON-serializable data with string dict keys."""
    active: set[int] = set()
    visited: set[int] = set()
    stack: list[tuple[bool, Any]] = [(True, value)]
    while stack:
        entering, current = stack.pop()
        node_id = id(current)
        if not entering:
            active.discard(node_id)
            visited.add(node_id)
            continue
        if node_id in active:
            raise InvalidInputError(f"Circular reference in slot {kind} value")
        if node_id in visited:
            continue
        active.add(node_id)
        stack.append((False, current))
        if isinstance(current, dict):
            for k, v in current.items():
                if not isinstance(k, str):
                    raise InvalidInputError(f"Slot {kind} keys must all be strings")
                if isinstance(v, (dict, list, tuple)):
                    stack.append((True, v))
        elif isinstance(current, (list, tuple)):
            for item in current:
                if isinstance(item, (dict, list, tuple)):
                    stack.append((True, item))
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise InvalidInputError(
            f"Slot {kind} must be finite JSON-serializable data: {exc}"
        ) from exc


def infer_slot_value_type(value: Any) -> SlotValueType:
    """Infer SlotValueType from a Python runtime value, checking bool before int."""
    if value is None:
        raise InvalidInputError("Slot value cannot be None")
    if isinstance(value, bool):
        return SlotValueType.BOOLEAN
    if isinstance(value, int):
        return SlotValueType.INTEGER
    if isinstance(value, float):
        if not math.isfinite(value):
            raise InvalidInputError(f"Slot float value must be finite, got {value!r}")
        return SlotValueType.NUMBER
    if isinstance(value, str):
        return SlotValueType.STRING
    if isinstance(value, dict):
        _validate_json_container(value, "object")
        return SlotValueType.OBJECT
    if isinstance(value, list):
        _validate_json_container(value, "array")
        return SlotValueType.ARRAY
    raise InvalidInputError(f"Unsupported slot value type: {type(value).__name__}")


def _strict_equals(left: Any, right: Any) -> bool:
    """Type-strict equality so True != 1 and False != 0 inside enum comparisons."""
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _strict_equals(x, y) for x, y in zip(left, right, strict=True)
        )
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(_strict_equals(left[k], right[k]) for k in left)
    if isinstance(left, (int, float)) and isinstance(right, (int, float)):
        return left == right
    return type(left) is type(right) and left == right


def validate_slot_value(
    value: Any,
    value_type: SlotValueType,
    schema_spec: SlotSchemaSpec | None = None,
) -> None:
    """Validate runtime value against declared SlotValueType and optional SlotSchemaSpec."""
    if value is None:
        raise InvalidInputError("Slot value cannot be None")

    if value_type == SlotValueType.STRING:
        if not isinstance(value, str):
            raise InvalidInputError(f"Expected string value, got {type(value).__name__}")
    elif value_type == SlotValueType.BOOLEAN:
        if not isinstance(value, bool):
            raise InvalidInputError(f"Expected boolean value, got {type(value).__name__}")
    elif value_type == SlotValueType.INTEGER:
        if not isinstance(value, int) or isinstance(value, bool):
            raise InvalidInputError(
                f"Expected integer value (not bool), got {type(value).__name__}"
            )
    elif value_type == SlotValueType.NUMBER:
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            raise InvalidInputError(
                f"Expected numeric value (not bool), got {type(value).__name__}"
            )
        if isinstance(value, float) and not math.isfinite(value):
            raise InvalidInputError(f"Slot numeric value must be finite, got {value!r}")
    elif value_type == SlotValueType.OBJECT:
        if not isinstance(value, dict):
            raise InvalidInputError(f"Expected object (dict) value, got {type(value).__name__}")
        _validate_json_container(value, "object")
    elif value_type == SlotValueType.ARRAY:
        if not isinstance(value, list):
            raise InvalidInputError(f"Expected array (list) value, got {type(value).__name__}")
        _validate_json_container(value, "array")
    else:
        raise InvalidInputError(f"Unsupported SlotValueType: {value_type!r}")

    if schema_spec is None:
        return

    if schema_spec.value_type != value_type:
        raise InvalidInputError(
            f"Schema value_type mismatch: slot has {value_type.value!r}, "
            f"schema requires {schema_spec.value_type.value!r}"
        )

    if schema_spec.allowed_values is not None and not any(
        _strict_equals(value, candidate) for candidate in schema_spec.allowed_values
    ):
        raise InvalidInputError(f"Value {value!r} is not in schema allowed_values")

    if schema_spec.required_keys:
        if not isinstance(value, dict):
            raise InvalidInputError("schema_spec.required_keys requires an object value")
        missing = [key for key in schema_spec.required_keys if key not in value]
        if missing:
            raise InvalidInputError(f"Object slot missing required keys: {', '.join(missing)}")


def verify_webhook_signature(raw_body: bytes, signature_header: str | None, secret: str) -> None:
    """Verify HMAC-SHA256 webhook signature when secret is configured; no-op when empty."""
    if not secret or not secret.strip():
        return
    if not isinstance(raw_body, (bytes, bytearray)):
        raise SignatureVerificationError("Webhook body must be bytes")
    if not signature_header or not signature_header.strip():
        raise SignatureVerificationError("Missing webhook HMAC signature header")

    scheme, sep, provided_digest = signature_header.strip().partition("=")
    if (
        sep != "="
        or scheme.lower() != "sha256"
        or not _SHA256_HEX_RE.fullmatch(provided_digest)
    ):
        raise SignatureVerificationError(
            "Invalid webhook signature format; expected sha256=<64 hex chars>"
        )

    expected_hex = hmac.new(secret.encode("utf-8"), bytes(raw_body), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_hex, provided_digest.lower()):
        raise SignatureVerificationError("Webhook HMAC-SHA256 signature verification failed")


class NormalizedEventResult(BaseModel):
    """Normalized business event ready for L0 persistence + deterministic slot updates."""

    subject_id: str
    summary_text: str
    slot_updates: list[SlotUpsertRequest]
    slot_keys: list[str]
    uri_subpath: str

    @model_validator(mode="after")
    def _validate_parallel_lists(self) -> NormalizedEventResult:
        if len(self.slot_keys) != len(self.slot_updates):
            raise ValueError(
                f"slot_keys length ({len(self.slot_keys)}) must match "
                f"slot_updates length ({len(self.slot_updates)})"
            )
        return self


def _validate_subject_id(subject_id: Any) -> str:
    if not isinstance(subject_id, str) or not subject_id or not subject_id.strip():
        raise InvalidInputError("Invalid subject_id: must be a non-empty string")
    if (
        subject_id in {".", ".."}
        or ".." in subject_id
        or "/" in subject_id
        or "\\" in subject_id
        or "\x00" in subject_id
        or any(ord(ch) < 32 for ch in subject_id)
    ):
        raise InvalidInputError(f"Unsafe subject_id: {subject_id!r}")
    return subject_id


def _resolve_subject_id(
    req: BusinessEventRequest,
    payload_candidate: Any,
    default_subject_id: str,
) -> str:
    if req.subject_id:
        return _validate_subject_id(req.subject_id)
    if payload_candidate is not None and not isinstance(payload_candidate, str):
        raise InvalidInputError("Event payload subject identifier must be a string")
    resolved = payload_candidate or default_subject_id
    return _validate_subject_id(resolved)


def _require_non_empty_str(payload: dict[str, Any], field_name: str, *, adapter: str) -> str:
    value = payload.get(field_name)
    if not isinstance(value, str) or not value.strip():
        raise InvalidInputError(f"{adapter} event requires non-empty string field {field_name!r}")
    return value


def _optional_non_empty_str(
    payload: dict[str, Any],
    field_name: str,
    *,
    adapter: str,
) -> str | None:
    if field_name not in payload or payload[field_name] is None:
        return None
    value = payload[field_name]
    if not isinstance(value, str):
        raise InvalidInputError(f"{adapter} event field {field_name!r} must be a string")
    if value == "":
        return None
    if not value.strip():
        raise InvalidInputError(f"{adapter} event field {field_name!r} cannot be whitespace-only")
    return value


def _append_slot_update(
    slot_keys: list[str],
    slot_updates: list[SlotUpsertRequest],
    *,
    slot_key: str,
    value: Any,
    value_type: SlotValueType,
    req: BusinessEventRequest,
    subject_id: str,
) -> None:
    validated_key = validate_slot_key(slot_key)
    validate_slot_value(value, value_type)
    slot_keys.append(validated_key)
    slot_updates.append(
        SlotUpsertRequest(
            subject_id=subject_id,
            value=value,
            value_type=value_type,
            visibility=req.visibility,
            valid_from=req.occurred_at,
            reason=f"event:{req.adapter.value}:{req.external_event_id}",
        )
    )


def _format_summary(headline: str, attributes: list[tuple[str, Any]]) -> str:
    parts = [f"{key}={val}" for key, val in attributes if val is not None and val != ""]
    return f"{headline} ({', '.join(parts)})" if parts else headline


def _extract_repo_text(raw_repo: Any) -> Any:
    if isinstance(raw_repo, dict):
        return raw_repo.get("full_name") or raw_repo.get("name")
    return raw_repo


def _slugify_github_repo(raw_repo: Any) -> tuple[str, str]:
    repo_text = _extract_repo_text(raw_repo)
    if not isinstance(repo_text, str) or not repo_text.strip():
        raise InvalidInputError("github_ci event requires non-empty 'repository' or 'repo'")
    if (
        ".." in repo_text
        or "\\" in repo_text
        or "\x00" in repo_text
        or any(ord(ch) < 32 for ch in repo_text)
    ):
        raise InvalidInputError(f"Unsafe github_ci repository identifier: {repo_text!r}")
    slug = _REPO_SLUG_RE.sub("_", repo_text.strip().lower()).strip("_-")
    if not slug:
        raise InvalidInputError(f"Could not derive safe slug from repository {repo_text!r}")
    return slug, repo_text.strip()


def _validate_uri_subpath(raw_subpath: Any, *, default: str = "events/generic") -> str:
    if raw_subpath is None:
        return default
    if not isinstance(raw_subpath, str) or not raw_subpath.strip():
        raise InvalidInputError("uri_subpath must be a non-empty string")
    if "\x00" in raw_subpath or "\\" in raw_subpath or "://" in raw_subpath:
        raise InvalidInputError(f"Unsafe uri_subpath: {raw_subpath!r}")
    if raw_subpath.startswith("/") or raw_subpath.endswith("/"):
        raise InvalidInputError(
            f"uri_subpath must be relative without leading/trailing '/': {raw_subpath!r}"
        )
    segments = raw_subpath.split("/")
    for seg in segments:
        if (
            seg in {".", "..", ""}
            or ".." in seg
            or seg.endswith(".")
            or not _URI_SEGMENT_RE.fullmatch(seg)
        ):
            raise InvalidInputError(f"Invalid segment {seg!r} in uri_subpath {raw_subpath!r}")
        if seg.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
            raise InvalidInputError(f"Reserved segment {seg!r} in uri_subpath {raw_subpath!r}")
    return "/".join(segments)


def _adapt_order_event(
    req: BusinessEventRequest,
    default_subject_id: str,
) -> NormalizedEventResult:
    payload = req.payload
    subject_id = _resolve_subject_id(req, payload.get("customer_id"), default_subject_id)
    order_id = _require_non_empty_str(payload, "order_id", adapter="order")
    status = _require_non_empty_str(payload, "status", adapter="order")
    tier = _optional_non_empty_str(payload, "tier", adapter="order")
    amount = payload.get("amount")
    currency = _optional_non_empty_str(payload, "currency", adapter="order")

    slot_keys: list[str] = []
    slot_updates: list[SlotUpsertRequest] = []
    _append_slot_update(
        slot_keys,
        slot_updates,
        slot_key=f"order.{order_id}.status",
        value=status,
        value_type=SlotValueType.STRING,
        req=req,
        subject_id=subject_id,
    )
    if tier is not None:
        _append_slot_update(
            slot_keys,
            slot_updates,
            slot_key="account.tier",
            value=tier,
            value_type=SlotValueType.STRING,
            req=req,
            subject_id=subject_id,
        )

    amount_text = str(amount).strip() if amount is not None else ""
    amount_str = (
        f"{amount_text} {currency}".strip() if amount_text and currency else (amount_text or None)
    )
    raw_customer = payload.get("customer_id")
    customer_summary = (
        raw_customer.strip() if isinstance(raw_customer, str) and raw_customer.strip() else None
    )
    summary_text = _format_summary(
        f"Order {order_id} status={status}",
        [("customer", customer_summary), ("tier", tier), ("amount", amount_str)],
    )
    return NormalizedEventResult(
        subject_id=subject_id,
        summary_text=summary_text,
        slot_updates=slot_updates,
        slot_keys=slot_keys,
        uri_subpath="events/orders",
    )


def _adapt_ticket_event(
    req: BusinessEventRequest,
    default_subject_id: str,
) -> NormalizedEventResult:
    payload = req.payload
    subject_id = _resolve_subject_id(req, payload.get("requester_id"), default_subject_id)
    ticket_id = _require_non_empty_str(payload, "ticket_id", adapter="ticket")
    status = _require_non_empty_str(payload, "status", adapter="ticket")
    priority = _optional_non_empty_str(payload, "priority", adapter="ticket")
    assignee = _optional_non_empty_str(payload, "assignee", adapter="ticket")
    title = _optional_non_empty_str(payload, "title", adapter="ticket")

    slot_keys: list[str] = []
    slot_updates: list[SlotUpsertRequest] = []
    _append_slot_update(
        slot_keys,
        slot_updates,
        slot_key=f"ticket.{ticket_id}.status",
        value=status,
        value_type=SlotValueType.STRING,
        req=req,
        subject_id=subject_id,
    )
    if priority is not None:
        _append_slot_update(
            slot_keys,
            slot_updates,
            slot_key=f"ticket.{ticket_id}.priority",
            value=priority,
            value_type=SlotValueType.STRING,
            req=req,
            subject_id=subject_id,
        )

    summary_text = _format_summary(
        f"Ticket {ticket_id} status={status}",
        [("priority", priority), ("title", title), ("assignee", assignee)],
    )
    return NormalizedEventResult(
        subject_id=subject_id,
        summary_text=summary_text,
        slot_updates=slot_updates,
        slot_keys=slot_keys,
        uri_subpath="events/tickets",
    )


def _adapt_github_ci_event(
    req: BusinessEventRequest,
    default_subject_id: str,
) -> NormalizedEventResult:
    payload = req.payload
    subject_id = _resolve_subject_id(req, None, default_subject_id)
    raw_repo = (
        payload.get("repository")
        if payload.get("repository") is not None
        else payload.get("repo")
    )
    repo_slug, repo_display = _slugify_github_repo(raw_repo)

    conclusion = payload.get("conclusion")
    raw_status = conclusion if conclusion not in (None, "") else payload.get("status")
    if not isinstance(raw_status, str) or not raw_status.strip():
        raise InvalidInputError(
            "github_ci event requires non-empty string 'conclusion' or 'status'"
        )

    commit_sha = _optional_non_empty_str(payload, "commit_sha", adapter="github_ci")
    branch = _optional_non_empty_str(payload, "branch", adapter="github_ci") or (
        _optional_non_empty_str(payload, "ref", adapter="github_ci")
    )
    workflow = _optional_non_empty_str(payload, "workflow", adapter="github_ci")
    run_id = payload.get("run_id")

    slot_keys: list[str] = []
    slot_updates: list[SlotUpsertRequest] = []
    _append_slot_update(
        slot_keys,
        slot_updates,
        slot_key=f"ci.{repo_slug}.last_status",
        value=raw_status,
        value_type=SlotValueType.STRING,
        req=req,
        subject_id=subject_id,
    )
    if commit_sha is not None:
        _append_slot_update(
            slot_keys,
            slot_updates,
            slot_key=f"ci.{repo_slug}.last_sha",
            value=commit_sha,
            value_type=SlotValueType.STRING,
            req=req,
            subject_id=subject_id,
        )

    summary_text = _format_summary(
        f"GitHub CI {repo_display} status={raw_status}",
        [("workflow", workflow), ("branch", branch), ("sha", commit_sha), ("run_id", run_id)],
    )
    return NormalizedEventResult(
        subject_id=subject_id,
        summary_text=summary_text,
        slot_updates=slot_updates,
        slot_keys=slot_keys,
        uri_subpath="events/ci",
    )


def _adapt_generic_event(
    req: BusinessEventRequest,
    default_subject_id: str,
) -> NormalizedEventResult:
    payload = req.payload
    subject_id = _resolve_subject_id(req, None, default_subject_id)
    raw_updates = payload.get("slot_updates")
    if not isinstance(raw_updates, dict) or not raw_updates:
        raise InvalidInputError("generic event requires a non-empty 'slot_updates' dictionary")

    slot_keys: list[str] = []
    slot_updates: list[SlotUpsertRequest] = []
    for raw_key, raw_val in raw_updates.items():
        value_type = infer_slot_value_type(raw_val)
        _append_slot_update(
            slot_keys,
            slot_updates,
            slot_key=raw_key,
            value=raw_val,
            value_type=value_type,
            req=req,
            subject_id=subject_id,
        )

    summary_override = _optional_non_empty_str(payload, "summary", adapter="generic")
    summary_text = (
        summary_override
        or f"Event {req.external_event_id} updated slots: {', '.join(slot_keys)}"
    )
    uri_subpath = _validate_uri_subpath(payload.get("uri_subpath"), default="events/generic")

    return NormalizedEventResult(
        subject_id=subject_id,
        summary_text=summary_text,
        slot_updates=slot_updates,
        slot_keys=slot_keys,
        uri_subpath=uri_subpath,
    )


def cloudevent_to_business_request(envelope: CloudEventEnvelope) -> BusinessEventRequest:
    """Convert a validated CNCF CloudEvents 1.0 envelope into a BusinessEventRequest."""
    ce_id = envelope.id.strip()
    ce_source = envelope.source.strip()
    ce_type = envelope.type.strip()
    if not ce_id or not ce_source or not ce_type:
        raise InvalidInputError("CloudEvent requires non-empty id, source, and type")
    return BusinessEventRequest(
        adapter=BusinessEventKind.CLOUDEVENTS,
        external_event_id=f"ce:{ce_source}:{ce_id}",
        subject_id=(envelope.subject.strip() if envelope.subject else None) or None,
        visibility=envelope.visibility,
        occurred_at=envelope.time,
        enqueue_narrative=envelope.enqueue_narrative,
        payload={
            "ce_id": ce_id,
            "ce_source": ce_source,
            "ce_type": ce_type,
            "ce_causationid": (
                envelope.causationid.strip() if envelope.causationid else None
            )
            or None,
            "ce_correlationid": (
                envelope.correlationid.strip() if envelope.correlationid else None
            )
            or None,
            "data": dict(envelope.data),
        },
    )


def _adapt_cloudevents_event(
    req: BusinessEventRequest,
    default_subject_id: str,
) -> NormalizedEventResult:
    payload = req.payload
    ce_id = _require_non_empty_str(payload, "ce_id", adapter="cloudevents")
    ce_source = _require_non_empty_str(payload, "ce_source", adapter="cloudevents")
    ce_type = _require_non_empty_str(payload, "ce_type", adapter="cloudevents")
    data = payload.get("data")
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise InvalidInputError("cloudevents payload 'data' must be a JSON object")

    subject_id = _resolve_subject_id(req, data.get("subject_id"), default_subject_id)
    slot_keys: list[str] = []
    slot_updates: list[SlotUpsertRequest] = []

    _append_slot_update(
        slot_keys,
        slot_updates,
        slot_key="ce.last_type",
        value=ce_type,
        value_type=SlotValueType.STRING,
        req=req,
        subject_id=subject_id,
    )
    _append_slot_update(
        slot_keys,
        slot_updates,
        slot_key="ce.last_source",
        value=ce_source,
        value_type=SlotValueType.STRING,
        req=req,
        subject_id=subject_id,
    )
    _append_slot_update(
        slot_keys,
        slot_updates,
        slot_key="ce.last_event_id",
        value=ce_id,
        value_type=SlotValueType.STRING,
        req=req,
        subject_id=subject_id,
    )

    raw_updates = data.get("slot_updates")
    if raw_updates is not None:
        if not isinstance(raw_updates, dict):
            raise InvalidInputError("cloudevents data.slot_updates must be a dictionary")
        for raw_key, raw_val in raw_updates.items():
            value_type = infer_slot_value_type(raw_val)
            _append_slot_update(
                slot_keys,
                slot_updates,
                slot_key=raw_key,
                value=raw_val,
                value_type=value_type,
                req=req,
                subject_id=subject_id,
            )

    summary_override = _optional_non_empty_str(data, "summary", adapter="cloudevents")
    if summary_override:
        summary_text = f"CloudEvent [{ce_type}] from {ce_source}: {summary_override}"
    else:
        summary_text = _format_summary(
            f"CloudEvent [{ce_type}] from {ce_source}",
            [("id", ce_id), ("subject", subject_id)],
        )

    uri_subpath = _validate_uri_subpath(data.get("uri_subpath"), default="events/cloudevents")
    return NormalizedEventResult(
        subject_id=subject_id,
        summary_text=summary_text,
        slot_updates=slot_updates,
        slot_keys=slot_keys,
        uri_subpath=uri_subpath,
    )


_EventAdapterFn = Callable[[BusinessEventRequest, str], NormalizedEventResult]

_EVENT_ADAPTERS: dict[BusinessEventKind, _EventAdapterFn] = {
    BusinessEventKind.ORDER: _adapt_order_event,
    BusinessEventKind.TICKET: _adapt_ticket_event,
    BusinessEventKind.GITHUB_CI: _adapt_github_ci_event,
    BusinessEventKind.GENERIC: _adapt_generic_event,
    BusinessEventKind.CLOUDEVENTS: _adapt_cloudevents_event,
}


def adapt_business_event(
    req: BusinessEventRequest,
    *,
    default_subject_id: str,
) -> NormalizedEventResult:
    """Normalize a BusinessEventRequest into validated slot updates and summary text."""
    if not isinstance(req.external_event_id, str) or not req.external_event_id.strip():
        raise InvalidInputError("external_event_id must be a non-empty string")
    handler = _EVENT_ADAPTERS.get(req.adapter)
    if handler is None:
        raise InvalidInputError(f"Unsupported business event adapter: {req.adapter!r}")
    return handler(req, default_subject_id)
