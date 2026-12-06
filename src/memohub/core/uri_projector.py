"""mem:// virtual directory L0/L1/L2 renderer & Personal-mode readable Markdown projector."""

from __future__ import annotations

import json
import os
import re
import shutil
import unicodedata
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any, TypeVar
from urllib.parse import unquote

from memohub.core.slot_service import validate_slot_key
from memohub.exceptions import InvalidInputError
from memohub.models import (
    AttachmentRecord,
    FactType,
    GraphQueryResponse,
    LinkType,
    MemoryItem,
    MemoryLayer,
    MemoryResource,
    MemorySlot,
    MemorySource,
    MemoryStatus,
    UriNode,
    UriTier,
    UserProfile,
)

_UriScopedT = TypeVar("_UriScopedT", MemoryItem, MemorySlot, MemoryResource, AttachmentRecord)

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
_WINDOWS_INVALID_CHARS = ("/", "\\", ":", "\x00", "<", ">", '"', "|", "?", "*")
_PROFILE_URI_RE = re.compile(
    r"^mem://(?:personal/[^/]+/)?(?:profile/)?(?:static|dynamic|persona)\.md\Z"
)
_MERMAID_ESCAPE_TABLE = str.maketrans(
    {
        "#": "#35;",
        '"': "#quot;",
        "[": "#91;",
        "]": "#93;",
        "(": "#40;",
        ")": "#41;",
        "{": "#123;",
        "}": "#125;",
        "<": "#60;",
        ">": "#62;",
        ";": "#59;",
        "|": "#124;",
        "`": "#96;",
        "%": "#37;",
        "\\": "#92;",
    }
)
_ALLOWED_MERMAID_LINK_TYPES = frozenset(lt.value for lt in LinkType)
_BACKTICK_RUN_RE = re.compile(r"`+")


def _safe_markdown_fence(content: str) -> str:
    """Return a backtick code fence strictly longer than any backtick run in content."""
    runs = [len(match.group(0)) for match in _BACKTICK_RUN_RE.finditer(content)]
    return "`" * max(3, (max(runs) + 1) if runs else 3)


def _escape_mermaid_label(text: str, *, max_len: int = 72) -> str:
    """Sanitize and single-pass escape text for safe embedding inside Mermaid node labels."""
    raw = str(text) if text is not None else ""
    cleaned_chars = [
        " "
        if (
            ch in ("\r", "\n", "\t")
            or ord(ch) < 32
            or ord(ch) == 127
            or unicodedata.category(ch) in {"Cc", "Cf"}
        )
        else ch
        for ch in raw
    ]
    cleaned = re.sub(r"\s+", " ", "".join(cleaned_chars)).strip()
    while cleaned.startswith("%%"):
        cleaned = cleaned[2:].lstrip()
    if max_len > 0 and len(cleaned) > max_len:
        if max_len > 3:
            cleaned = cleaned[: max_len - 3].rstrip() + "..."
        else:
            cleaned = cleaned[:max_len]
    escaped = cleaned.translate(_MERMAID_ESCAPE_TABLE)
    return escaped if escaped else "-"


def render_graph_mermaid(
    graph: GraphQueryResponse,
    *,
    node_entity_ids: dict[str, list[str]] | None = None,
) -> str:
    """Render an ACL-filtered GraphQueryResponse as an escaped deterministic flowchart LR."""
    if not graph.entities and not graph.nodes:
        return "flowchart LR\n    %% empty authorized graph\n"

    lines: list[str] = ["flowchart LR"]

    entity_alias: dict[str, str] = {}
    for ent in sorted(graph.entities, key=lambda e: (e.canonical_name, e.id)):
        if ent.id in entity_alias:
            continue
        alias = f"E{len(entity_alias) + 1}"
        entity_alias[ent.id] = alias
        lines.append(f'    {alias}["Entity: {_escape_mermaid_label(ent.name)}"]')

    node_alias: dict[str, str] = {}
    for node in sorted(graph.nodes, key=lambda n: n.id):
        if node.id in node_alias:
            continue
        alias = f"M{len(node_alias) + 1}"
        node_alias[node.id] = alias
        lines.append(f'    {alias}["{_escape_mermaid_label(node.content)}"]')

    mention_edges: set[tuple[int, int]] = set()
    seen_mem_edges: set[tuple[str, str, str]] = set()
    valid_links = [
        lnk
        for lnk in graph.links
        if lnk.from_memory_id in node_alias
        and lnk.to_memory_id in node_alias
        and lnk.link_type.value in _ALLOWED_MERMAID_LINK_TYPES
    ]
    valid_links.sort(
        key=lambda lnk: (
            int(node_alias[lnk.from_memory_id][1:]),
            int(node_alias[lnk.to_memory_id][1:]),
            lnk.link_type.value,
            lnk.id,
        )
    )
    for lnk in valid_links:
        src_a = node_alias[lnk.from_memory_id]
        dst_a = node_alias[lnk.to_memory_id]
        rel = lnk.link_type.value
        edge_key = (src_a, dst_a, rel)
        if edge_key not in seen_mem_edges:
            seen_mem_edges.add(edge_key)
            lines.append(f"    {src_a} -->|{rel}| {dst_a}")
        if lnk.entity_id and lnk.entity_id in entity_alias:
            e_num = int(entity_alias[lnk.entity_id][1:])
            mention_edges.add((e_num, int(src_a[1:])))
            mention_edges.add((e_num, int(dst_a[1:])))

    if node_entity_ids:
        for nid, eids in node_entity_ids.items():
            if nid not in node_alias:
                continue
            m_num = int(node_alias[nid][1:])
            for eid in eids:
                if eid in entity_alias:
                    e_num = int(entity_alias[eid][1:])
                    mention_edges.add((e_num, m_num))

    for e_num, m_num in sorted(mention_edges):
        lines.append(f"    E{e_num} -.->|mentions| M{m_num}")

    return "\n".join(lines) + "\n"


def _is_canonical_personal_space(space_id: str, subject_id: str) -> bool:
    """Return True only for canonical personal spaces mapped to personal/{subject_id}/."""
    return space_id in {f"personal:{subject_id}", "personal"}


class UriProjector:
    """Projects DB truth into progressive mem:// tiers and optional Personal local .md files."""

    def __init__(self, export_dir: str, enable_local_md: bool = True) -> None:
        self.export_dir = Path(export_dir)
        self.enable_local_md = enable_local_md

    @staticmethod
    def normalize_uri(uri: str) -> str:
        """Normalize a mem:// virtual URI and reject path-traversal attempts."""
        if not isinstance(uri, str):
            raise InvalidInputError("URI must be a string")
        raw = uri.strip()
        if "\x00" in raw:
            raise InvalidInputError("Invalid null byte in URI")

        decoded = raw
        for _ in range(4):
            next_decoded = unquote(decoded)
            if next_decoded == decoded:
                break
            decoded = next_decoded
        if "\x00" in decoded:
            raise InvalidInputError("Invalid null byte in URI")

        normalized_input = decoded.replace("\\", "/")
        lowered = normalized_input.lower()
        if lowered.startswith("mem://"):
            rest = normalized_input[6:]
        elif "://" in normalized_input:
            raise InvalidInputError(f"Unsupported URI scheme in {uri!r}; expected mem://")
        elif lowered.startswith("mem:"):
            rest = normalized_input[4:]
        else:
            rest = normalized_input

        had_trailing_slash = rest.endswith("/")
        segments: list[str] = []
        for seg in rest.split("/"):
            if not seg or seg == ".":
                continue
            if seg == "..":
                raise InvalidInputError(f"Path traversal '..' is not allowed in URI: {uri!r}")
            segments.append(seg)

        if not segments:
            return "mem://"
        joined = "/".join(segments)
        return f"mem://{joined}/" if had_trailing_slash else f"mem://{joined}"

    @staticmethod
    def is_profile_uri(normalized_uri: str) -> bool:
        """Return True if normalized_uri points to a virtual profile Markdown leaf."""
        return _PROFILE_URI_RE.fullmatch(normalized_uri) is not None

    @classmethod
    def is_graph_uri(cls, uri: str) -> bool:
        """Return True if uri points to a virtual graph.md Mermaid view (rejects traversal)."""
        normalized = cls.normalize_uri(uri)
        return normalized == "mem://graph.md" or normalized.endswith("/graph.md")

    @classmethod
    def is_timeline_uri(cls, uri: str) -> bool:
        """Return True if uri targets the virtual mem://timeline/ hierarchy."""
        normalized = cls.normalize_uri(uri)
        return normalized == "mem://timeline" or normalized.startswith("mem://timeline/")

    _escape_mermaid_label = staticmethod(_escape_mermaid_label)
    render_graph_mermaid = staticmethod(render_graph_mermaid)

    @classmethod
    def _match_scope(cls, target_uri: str, item_uri: str) -> bool:
        if target_uri == "mem://":
            return item_uri.startswith("mem://")
        if target_uri.endswith("/"):
            return item_uri.startswith(target_uri)
        return item_uri == target_uri or item_uri.startswith(f"{target_uri}/")

    @classmethod
    def _filter_by_uri_scope(cls, uri: str, records: list[_UriScopedT]) -> list[_UriScopedT]:
        """Filter items or slots to those strictly at or beneath normalized uri's boundary."""
        norm_target = cls.normalize_uri(uri)
        matched: list[_UriScopedT] = []
        for rec in records:
            try:
                norm_rec = cls.normalize_uri(rec.uri_path)
            except InvalidInputError:
                continue
            if cls._match_scope(norm_target, norm_rec):
                matched.append(rec)
        return matched

    @classmethod
    def filter_items_for_uri(cls, uri: str, items: list[MemoryItem]) -> list[MemoryItem]:
        """Filter items to those strictly at or beneath normalized uri's path boundary."""
        return cls._filter_by_uri_scope(uri, items)

    @classmethod
    def filter_slots_for_uri(cls, uri: str, slots: list[MemorySlot]) -> list[MemorySlot]:
        """Filter slots to those strictly at or beneath normalized uri's path boundary."""
        return cls._filter_by_uri_scope(uri, slots)

    @classmethod
    def filter_resources_for_uri(
        cls, uri: str, resources: list[MemoryResource]
    ) -> list[MemoryResource]:
        """Filter resources to those strictly at or beneath normalized uri's path boundary."""
        return cls._filter_by_uri_scope(uri, resources)

    @classmethod
    def filter_attachments_for_uri(
        cls, uri: str, attachments: list[AttachmentRecord]
    ) -> list[AttachmentRecord]:
        """Filter attachments to those strictly at or beneath normalized uri's path boundary."""
        return cls._filter_by_uri_scope(uri, attachments)

    @staticmethod
    def attachment_uri(
        space_id: str,
        subject_id: str,
        attachment_id: str,
        *,
        uri_hint: str | None = None,
    ) -> str:
        """Compute canonical mem:// virtual URI for a governed multimodal attachment."""
        clean_id = attachment_id.strip().strip("/")
        if not clean_id or "/" in clean_id or ".." in clean_id:
            raise InvalidInputError(f"Invalid attachment_id for URI: {attachment_id!r}")
        if uri_hint and uri_hint.strip():
            norm_hint = UriProjector.normalize_uri(uri_hint.strip())
            if norm_hint == "mem://":
                candidate = f"mem://attachments/{clean_id}"
            elif norm_hint.endswith("/attachments/"):
                candidate = f"{norm_hint}{clean_id}"
            elif norm_hint.endswith("/attachments"):
                candidate = f"{norm_hint}/{clean_id}"
            elif norm_hint.endswith("/"):
                candidate = f"{norm_hint}attachments/{clean_id}"
            else:
                candidate = f"{norm_hint}/attachments/{clean_id}"
            return UriProjector.normalize_uri(candidate)
        if space_id == "personal" or space_id.startswith("personal:"):
            raw_subj = space_id.split(":", 1)[1] if ":" in space_id else subject_id
            subj = raw_subj.strip("/") or subject_id.strip("/")
            if not subj:
                raise InvalidInputError("Personal attachment URI requires a non-empty subject_id")
            candidate = f"mem://personal/{subj}/attachments/{clean_id}"
        else:
            kind, _, rest = space_id.partition(":")
            kind_clean = kind.strip("/")
            if not kind_clean:
                raise InvalidInputError(f"Invalid space_id for attachment URI: {space_id!r}")
            rest_path = rest.replace(":", "/").strip("/") or "default"
            candidate = f"mem://{kind_clean}/{rest_path}/attachments/{clean_id}"
        normalized = UriProjector.normalize_uri(candidate)
        if normalized == "mem://" or normalized.endswith("/"):
            raise InvalidInputError(f"Resolved invalid attachment URI: {normalized!r}")
        return normalized

    @staticmethod
    def slot_uri(space_id: str, subject_id: str, slot_key: str) -> str:
        """Compute canonical mem:// virtual URI for a structured memory slot."""
        safe_key = validate_slot_key(slot_key)
        if space_id == "personal" or space_id.startswith("personal:"):
            raw_subj = space_id.split(":", 1)[1] if ":" in space_id else subject_id
            subj = raw_subj.strip("/") or subject_id.strip("/")
            if not subj:
                raise InvalidInputError("Personal slot URI requires a non-empty subject_id")
            candidate = f"mem://personal/{subj}/slots/{safe_key}.md"
        else:
            kind, _, rest = space_id.partition(":")
            kind_clean = kind.strip("/")
            if not kind_clean:
                raise InvalidInputError(f"Invalid space_id for slot URI: {space_id!r}")
            rest_path = rest.replace(":", "/").strip("/") or "default"
            candidate = f"mem://{kind_clean}/{rest_path}/slots/{safe_key}.md"
        normalized = UriProjector.normalize_uri(candidate)
        if normalized == "mem://" or normalized.endswith("/"):
            raise InvalidInputError(f"Resolved invalid slot URI: {normalized!r}")
        return normalized

    @staticmethod
    def _format_slot_value_preview(value: Any, max_len: int = 80) -> str:
        raw = value if (isinstance(value, str) and value) else json.dumps(value, ensure_ascii=False)
        compact = " ".join(raw.split())
        if len(compact) <= max_len:
            return compact
        return compact[: max(0, max_len - 3)] + "..."

    @staticmethod
    def _format_dir_abstract(
        items: list[MemoryItem], virtual_count: int, slot_count: int = 0
    ) -> str:
        if items:
            counts = Counter(m.fact_type.value for m in items)
            dist = ", ".join(f"{ft}: {cnt}" for ft, cnt in sorted(counts.items()))
            extra: list[str] = []
            if virtual_count > 0:
                extra.append(f"profile: {virtual_count}")
            if slot_count > 0:
                extra.append(f"slots: {slot_count}")
            if extra:
                total = len(items) + virtual_count + slot_count
                return f"共 {total} 项 ({dist}, {', '.join(extra)})"
            return f"共 {len(items)} 条记忆 ({dist})"
        if virtual_count > 0 and slot_count > 0:
            return f"用户画像与槽位视图 (profile: {virtual_count}, slots: {slot_count})"
        if slot_count > 0:
            return f"共 {slot_count} 个结构化槽位 (slots: {slot_count})"
        return f"用户画像视图 ({virtual_count} 个文件)"

    def list_uri_children(
        self,
        base_uri: str,
        items: list[MemoryItem],
        profile: UserProfile | None = None,
        slots: list[MemorySlot] | None = None,
        resources: list[MemoryResource] | None = None,
        attachments: list[AttachmentRecord] | None = None,
    ) -> list[UriNode]:
        """Compute immediate directory and file UriNodes under base_uri."""
        norm_base = self.normalize_uri(base_uri)
        dir_prefix = (
            norm_base
            if (norm_base == "mem://" or norm_base.endswith("/"))
            else f"{norm_base}/"
        )

        dir_items: dict[str, list[MemoryItem]] = defaultdict(list)
        dir_slots: dict[str, list[MemorySlot]] = defaultdict(list)
        dir_resources: dict[str, list[MemoryResource]] = defaultdict(list)
        dir_attachments: dict[str, list[AttachmentRecord]] = defaultdict(list)
        dir_virtual_counts: dict[str, int] = defaultdict(int)
        file_nodes: dict[str, UriNode] = {}
        slot_file_groups: dict[str, list[MemorySlot]] = defaultdict(list)

        for item in items:
            try:
                norm_item = self.normalize_uri(item.uri_path)
            except InvalidInputError:
                continue
            if not norm_item.startswith(dir_prefix):
                continue
            rel = norm_item[len(dir_prefix) :]
            if not rel:
                continue
            if "/" in rel:
                child_name = rel.split("/", 1)[0]
                dir_items[child_name].append(item)
            else:
                file_nodes.setdefault(
                    rel,
                    UriNode(
                        uri=f"{dir_prefix}{rel}",
                        name=rel,
                        kind="file",
                        item_count=1,
                        abstract_l0=item.summary_l0.strip() or item.text.strip()[:80],
                        memory_id=item.id,
                    ),
                )

        for slot in slots or ():
            try:
                norm_slot = self.normalize_uri(slot.uri_path)
            except InvalidInputError:
                continue
            if not norm_slot.startswith(dir_prefix):
                continue
            rel = norm_slot[len(dir_prefix) :]
            if not rel:
                continue
            if "/" in rel:
                child_name = rel.split("/", 1)[0]
                dir_slots[child_name].append(slot)
            else:
                slot_file_groups[rel].append(slot)

        for rel, group in slot_file_groups.items():
            ordered = sorted(group, key=lambda s: (s.subject_id, s.id))
            if len(ordered) == 1:
                slot = ordered[0]
                slot_abstract = (
                    f"{slot.slot_key} = {self._format_slot_value_preview(slot.value)}"
                )
                slot_node = UriNode(
                    uri=f"{dir_prefix}{rel}",
                    name=rel,
                    kind="file",
                    item_count=1,
                    abstract_l0=slot_abstract,
                    memory_id=slot.id,
                )
            else:
                previews = [
                    f"{s.subject_id}={self._format_slot_value_preview(s.value, 24)}"
                    for s in ordered[:3]
                ]
                more = f", +{len(ordered) - 3} more" if len(ordered) > 3 else ""
                slot_abstract = (
                    f"{ordered[0].slot_key} ({len(ordered)} subjects: "
                    f"{', '.join(previews)}{more})"
                )
                slot_node = UriNode(
                    uri=f"{dir_prefix}{rel}",
                    name=rel,
                    kind="file",
                    item_count=len(ordered),
                    abstract_l0=slot_abstract,
                    memory_id=None,
                )
            existing_node = file_nodes.get(rel)
            if existing_node is not None:
                file_nodes[rel] = UriNode(
                    uri=existing_node.uri,
                    name=rel,
                    kind="file",
                    item_count=existing_node.item_count + slot_node.item_count,
                    abstract_l0=f"{existing_node.abstract_l0} | {slot_node.abstract_l0}",
                    memory_id=None,
                )
            else:
                file_nodes[rel] = slot_node

        if profile is not None and (profile.static_facts or profile.dynamic_context):
            subj = profile.subject_id.strip("/")
            if subj:
                virtual_leaves = (
                    (
                        f"mem://personal/{subj}/profile/static.md",
                        f"静态画像 ({len(profile.static_facts)} 条)",
                    ),
                    (
                        f"mem://personal/{subj}/profile/dynamic.md",
                        f"动态上下文 ({len(profile.dynamic_context)} 条)",
                    ),
                    (
                        f"mem://personal/{subj}/profile/persona.md",
                        (
                            f"完整用户画像 ({len(profile.static_facts)} 静态 / "
                            f"{len(profile.dynamic_context)} 动态)"
                        ),
                    ),
                )
                for v_uri, v_abstract in virtual_leaves:
                    if not v_uri.startswith(dir_prefix):
                        continue
                    rel = v_uri[len(dir_prefix) :]
                    if not rel:
                        continue
                    if "/" in rel:
                        child_name = rel.split("/", 1)[0]
                        dir_virtual_counts[child_name] += 1
                    else:
                        file_nodes.setdefault(
                            rel,
                            UriNode(
                                uri=v_uri,
                                name=rel,
                                kind="file",
                                item_count=1,
                                abstract_l0=v_abstract,
                                memory_id=None,
                            ),
                        )

        for res in resources or ():
            try:
                norm_res = self.normalize_uri(res.uri_path)
            except InvalidInputError:
                continue
            if not norm_res.startswith(dir_prefix):
                continue
            rel = norm_res[len(dir_prefix) :]
            if not rel:
                continue
            if "/" in rel:
                child_name = rel.split("/", 1)[0]
                dir_resources[child_name].append(res)
            else:
                file_nodes.setdefault(
                    rel,
                    UriNode(
                        uri=f"{dir_prefix}{rel}",
                        name=rel,
                        kind="file",
                        item_count=max(1, res.chunk_count),
                        abstract_l0=res.summary_l0.strip() or res.title or rel,
                        memory_id=res.id,
                    ),
                )

        for att in attachments or ():
            try:
                norm_att = self.normalize_uri(att.uri_path)
            except InvalidInputError:
                continue
            if not norm_att.startswith(dir_prefix):
                continue
            rel = norm_att[len(dir_prefix) :]
            if not rel:
                continue
            if "/" in rel:
                child_name = rel.split("/", 1)[0]
                dir_attachments[child_name].append(att)
            else:
                att_summary = att.summary_l0.strip() or att.parse_status.value
                file_nodes.setdefault(
                    rel,
                    UriNode(
                        uri=f"{dir_prefix}{rel}",
                        name=rel,
                        kind="file",
                        item_count=1,
                        abstract_l0=f"[{att.modality.value}] {att.filename}: {att_summary}",
                        memory_id=att.id,
                    ),
                )

        all_dir_names = sorted(
            set(dir_items.keys())
            | set(dir_virtual_counts.keys())
            | set(dir_slots.keys())
            | set(dir_resources.keys())
            | set(dir_attachments.keys())
        )
        nodes: list[UriNode] = []
        for dname in all_dir_names:
            d_items = dir_items.get(dname, [])
            d_slots = dir_slots.get(dname, [])
            d_res = dir_resources.get(dname, [])
            d_att = dir_attachments.get(dname, [])
            d_virt = dir_virtual_counts.get(dname, 0)
            parts: list[str] = []
            if d_items or d_slots or d_virt:
                parts.append(self._format_dir_abstract(d_items, d_virt, len(d_slots)))
            if d_res:
                parts.append(f"{len(d_res)} 个文档资源")
            if d_att:
                parts.append(f"{len(d_att)} 个附件")
            abstract = " | ".join(parts) if parts else "空目录"
            nodes.append(
                UriNode(
                    uri=f"{dir_prefix}{dname}/",
                    name=dname,
                    kind="dir",
                    item_count=len(d_items) + d_virt + len(d_slots) + len(d_res) + len(d_att),
                    abstract_l0=abstract,
                )
            )
        nodes.extend(sorted(file_nodes.values(), key=lambda n: (n.name, n.uri)))
        return nodes

    def render_uri_view(
        self,
        uri: str,
        items: list[MemoryItem],
        tier: UriTier = UriTier.L1,
        profile: UserProfile | None = None,
        provenance_map: dict[str, list[MemorySource]] | None = None,
        slots: list[MemorySlot] | None = None,
        resources: list[MemoryResource] | None = None,
        attachments: list[AttachmentRecord] | None = None,
    ) -> str:
        norm_uri = self.normalize_uri(uri)

        if self.is_profile_uri(norm_uri):
            leaf = norm_uri.rsplit("/", 1)[-1]
            if leaf == "static.md":
                if profile is None or not profile.static_facts:
                    return f"# {norm_uri} (Static Profile)\n\n(空)"
                bullets = "\n".join(f"- {fact}" for fact in profile.static_facts)
                return f"# {norm_uri} (Static Profile)\n\n{bullets}"
            if leaf == "dynamic.md":
                if profile is None or not profile.dynamic_context:
                    return f"# {norm_uri} (Dynamic Profile)\n\n(空)"
                bullets = "\n".join(f"- {entry}" for entry in profile.dynamic_context)
                return f"# {norm_uri} (Dynamic Profile)\n\n{bullets}"
            if profile is None:
                return f"# {norm_uri} (Persona Profile)\n\n(空)"
            return self.render_profile_md(profile)

        effective_tier = tier
        target_uri = norm_uri
        if norm_uri == "mem://.abstract.md" or norm_uri.endswith("/.abstract.md"):
            effective_tier = UriTier.L0
            target_uri = (
                "mem://"
                if norm_uri == "mem://.abstract.md"
                else norm_uri[: -len(".abstract.md")]
            )
        elif norm_uri == "mem://.overview.md" or norm_uri.endswith("/.overview.md"):
            effective_tier = UriTier.L1
            target_uri = (
                "mem://"
                if norm_uri == "mem://.overview.md"
                else norm_uri[: -len(".overview.md")]
            )

        scoped = self.filter_items_for_uri(target_uri, items)
        scoped_slots = self.filter_slots_for_uri(target_uri, slots or [])
        scoped_resources = self.filter_resources_for_uri(target_uri, resources or [])
        scoped_attachments = self.filter_attachments_for_uri(target_uri, attachments or [])

        if effective_tier == UriTier.L0:
            return self._render_l0_abstract(
                target_uri, scoped, scoped_slots, scoped_resources, scoped_attachments
            )

        if effective_tier == UriTier.L1:
            return self._render_l1_overview(
                target_uri, scoped, scoped_slots, scoped_resources, scoped_attachments
            )

        if not scoped and not scoped_slots and not scoped_resources and not scoped_attachments:
            return f"# {target_uri} (L2 Details)\n\n(空)"

        prov_lookup = provenance_map or {}
        blocks: list[str] = []
        for m in scoped:
            valid_to_str = m.valid_to.isoformat() if m.valid_to is not None else "present"
            lines = [
                f"## {m.uri_path} (`{m.id}`)",
                f"- 有效期: {m.valid_from.isoformat()} ~ {valid_to_str}",
                (
                    f"- 属性: fact_type=`{m.fact_type.value}` | "
                    f"visibility=`{m.visibility.value}` | "
                    f"confidence={m.confidence} | proof_count={m.proof_count}"
                ),
            ]
            sources = prov_lookup.get(m.id, [])
            if sources:
                lines.append("- 溯源 (L0 Sources):")
                for src in sources:
                    compact = " ".join(src.content.split())
                    preview = compact[:117] + "..." if len(compact) > 120 else compact
                    lines.append(f"  - `{src.id}` ({src.occurred_at.isoformat()}): {preview}")
            elif m.source_ids:
                sid_list = ", ".join(f"`{sid}`" for sid in m.source_ids)
                lines.append(f"- 溯源 (L0 Sources): {sid_list}")
            if m.layer == MemoryLayer.L2_OBSERVATION:
                raw_parents = m.attrs.get("parent_memory_ids")
                if isinstance(raw_parents, list) and raw_parents:
                    parent_list = ", ".join(
                        f"`{pid}`" for pid in raw_parents if isinstance(pid, str)
                    )
                    if parent_list:
                        lines.append(f"- 派生父记忆 (Parents): {parent_list}")
            lines.append("")
            lines.append(m.text)
            if bool(m.attrs.get("offloaded")) and sources:
                primary_sid = m.attrs.get("offload_source_id")
                ordered_sources = sorted(
                    sources,
                    key=lambda s: (0 if s.id == primary_sid else 1, s.occurred_at, s.id),
                )
                for src in ordered_sources:
                    fence = _safe_markdown_fence(src.content)
                    lines.extend(
                        [
                            "",
                            f"### Offloaded Source Content (`{src.id}`)",
                            f"{fence}text",
                            src.content,
                            fence,
                        ]
                    )
            blocks.append("\n".join(lines))

        for s in scoped_slots:
            valid_to_str = s.valid_to.isoformat() if s.valid_to is not None else "present"
            val_json = json.dumps(s.value, ensure_ascii=False, indent=2)
            slot_lines = [
                f"## {s.uri_path} (`{s.id}` | `{s.slot_key}`)",
                (
                    f"- 主体/版本: subject_id=`{s.subject_id}` | "
                    f"version={s.version} | status=`{s.status.value}`"
                ),
                f"- 有效期: {s.valid_from.isoformat()} ~ {valid_to_str}",
                (
                    f"- 属性: value_type=`{s.value_type.value}` | "
                    f"visibility=`{s.visibility.value}` | "
                    f"updated_by=`{s.updated_by}`"
                ),
                (
                    f"- 溯源 (source_id): `{s.source_id}`"
                    if s.source_id
                    else "- 溯源 (source_id): (none)"
                ),
                "",
                "```json",
                val_json,
                "```",
            ]
            blocks.append("\n".join(slot_lines))

        for res in scoped_resources:
            tags_str = ", ".join(f"`{t}`" for t in res.tags) if res.tags else "(none)"
            fence = _safe_markdown_fence(res.content)
            res_lines = [
                f"## {res.uri_path} (`{res.id}` | {res.title})",
                (
                    f"- 属性: visibility=`{res.visibility.value}` | "
                    f"media_type=`{res.media_type}` | lines={res.line_count} | "
                    f"chunks={res.chunk_count}"
                ),
                f"- 标签 (tags): {tags_str}",
                "",
                f"{fence}markdown",
                res.content,
                fence,
            ]
            blocks.append("\n".join(res_lines))

        for att in scoped_attachments:
            tags_str = ", ".join(f"`{t}`" for t in att.tags) if att.tags else "(none)"
            body_text = att.extracted_text or "(pending / empty)"
            fence = _safe_markdown_fence(body_text)
            att_lines = [
                f"## {att.uri_path} (`{att.id}` | {att.filename})",
                (
                    f"- 属性: modality=`{att.modality.value}` | media_type=`{att.media_type}` | "
                    f"byte_size={att.byte_size} | visibility=`{att.visibility.value}` | "
                    f"parse_status=`{att.parse_status.value}`"
                ),
                (
                    f"- 解析: provider=`{att.parser_provider or '-'}` | "
                    f"ingest_mode=`{att.ingest_mode}` | encrypted={att.encrypted} | "
                    f"pii_redacted={att.pii_redacted}"
                ),
                (
                    f"- 关联: resource_id=`{att.resource_id or '-'}` | "
                    f"source_id=`{att.source_id or '-'}` | tags={tags_str}"
                ),
                "",
                f"{fence}markdown",
                body_text,
                fence,
            ]
            blocks.append("\n".join(att_lines))
        return f"# {target_uri} (L2 Details)\n\n" + "\n\n".join(blocks)

    @staticmethod
    def _render_l0_abstract(
        target_uri: str,
        items: list[MemoryItem],
        slots: list[MemorySlot] | None = None,
        resources: list[MemoryResource] | None = None,
        attachments: list[AttachmentRecord] | None = None,
    ) -> str:
        slot_list = slots or []
        res_list = resources or []
        att_list = attachments or []
        if not items and not slot_list and not res_list and not att_list:
            return f"# {target_uri} (L0 Abstract)\n\n共 0 条记忆。(空)"
        if not items and not slot_list and not res_list and att_list:
            if len(att_list) == 1:
                a = att_list[0]
                return (
                    f"# {target_uri} (L0 Abstract)\n\n"
                    f"**{a.filename}** (`{a.modality.value}`, `{a.media_type}`, "
                    f"{a.byte_size} bytes, status=`{a.parse_status.value}`): "
                    f"{a.summary_l0 or a.filename}"
                )
            lines = [
                f"- `{a.id}` [{a.modality.value}] {a.filename} ({a.parse_status.value}): "
                f"{a.summary_l0 or a.filename}"
                for a in att_list[:20]
            ]
            return (
                f"# {target_uri} (L0 Abstract)\n\n共 {len(att_list)} 个多模态附件。\n\n"
                + "\n".join(lines)
            )
        if not items and not slot_list and res_list and not att_list:
            if len(res_list) == 1:
                r = res_list[0]
                return (
                    f"# {target_uri} (L0 Abstract)\n\n"
                    f"**{r.title}**: {r.summary_l0 or r.title} "
                    f"({r.line_count} lines, {r.chunk_count} chunks)"
                )
            lines = [f"- `{r.id}` {r.title}: {r.summary_l0}" for r in res_list[:20]]
            return (
                f"# {target_uri} (L0 Abstract)\n\n共 {len(res_list)} 个文档资源。\n\n"
                + "\n".join(lines)
            )
        if items and not slot_list and not res_list and not att_list:
            counts = Counter(m.fact_type.value for m in items)
            dist = ", ".join(f"{ft}: {cnt}" for ft, cnt in sorted(counts.items()))
            return f"# {target_uri} (L0 Abstract)\n\n共 {len(items)} 条记忆（{dist}）。"
        if not items and slot_list and not res_list and not att_list:
            return (
                f"# {target_uri} (L0 Abstract)\n\n"
                f"共 {len(slot_list)} 个结构化槽位（slots: {len(slot_list)}）。"
            )
        parts: list[str] = []
        if items:
            counts = Counter(m.fact_type.value for m in items)
            dist = ", ".join(f"{ft}: {cnt}" for ft, cnt in sorted(counts.items()))
            parts.append(f"共 {len(items)} 条记忆（{dist}）")
        if slot_list:
            parts.append(f"共 {len(slot_list)} 个结构化槽位（slots: {len(slot_list)}）")
        if res_list:
            parts.append(f"共 {len(res_list)} 个文档资源")
        if att_list:
            parts.append(f"共 {len(att_list)} 个多模态附件")
        return f"# {target_uri} (L0 Abstract)\n\n" + "，".join(parts) + "。"

    @staticmethod
    def _render_l1_overview(
        target_uri: str,
        items: list[MemoryItem],
        slots: list[MemorySlot] | None = None,
        resources: list[MemoryResource] | None = None,
        attachments: list[AttachmentRecord] | None = None,
    ) -> str:
        slot_list = slots or []
        res_list = resources or []
        att_list = attachments or []
        if not items and not slot_list and not res_list and not att_list:
            return f"# {target_uri} (L1 Overview)\n\n(空)"
        grouped: dict[str, list[MemoryItem]] = defaultdict(list)
        for item in items:
            grouped[item.fact_type.value].append(item)
        sections: list[str] = []
        for ft in sorted(grouped):
            lines = [f"## {ft}"]
            for m in grouped[ft]:
                date_str = m.valid_from.strftime("%Y-%m-%d")
                if bool(m.attrs.get("offloaded")):
                    preview = m.text.strip() or m.summary_l0.strip()
                else:
                    preview = m.summary_l0.strip() or m.text.strip()[:80]
                lines.append(f"- `{m.id[:8]}` (`{ft}`, {date_str}): {preview}")
            sections.append("\n".join(lines))
        if slot_list:
            slot_lines = ["## slots"]
            for s in slot_list:
                date_str = s.valid_from.strftime("%Y-%m-%d")
                val_preview = UriProjector._format_slot_value_preview(s.value, 80)
                slot_lines.append(
                    f"- `{s.id[:8]}` (`{s.slot_key}`, subject={s.subject_id}, "
                    f"v{s.version}, {date_str}): {val_preview}"
                )
            sections.append("\n".join(slot_lines))
        if res_list:
            res_lines = ["## resources"]
            for r in res_list:
                date_str = r.created_at.strftime("%Y-%m-%d")
                res_lines.append(
                    f"### {r.title} (`{r.id}`, {date_str}, {r.line_count} lines)"
                )
                res_lines.append(r.outline_l1 or f"- {r.summary_l0}")
            sections.append("\n".join(res_lines))
        if att_list:
            att_lines = ["## attachments"]
            for a in att_list:
                date_str = a.created_at.strftime("%Y-%m-%d")
                att_lines.append(
                    f"- `{a.id}` ({a.modality.value}, `{a.media_type}`, {a.byte_size}B, "
                    f"status=`{a.parse_status.value}`, pii_redacted={a.pii_redacted}, "
                    f"{date_str}): {a.filename} — {a.summary_l0 or '(pending)'}"
                )
            sections.append("\n".join(att_lines))
        return f"# {target_uri} (L1 Overview)\n\n" + "\n\n".join(sections)

    @classmethod
    def list_timeline_children(
        cls,
        uri: str,
        items: list[MemoryItem],
        resources: list[MemoryResource],
    ) -> list[UriNode]:
        """List YYYY-MM-DD timeline date buckets or per-date memory/resource entries."""
        norm = cls.normalize_uri(uri).rstrip("/")
        if norm == "mem://timeline":
            by_date_items: dict[str, list[MemoryItem]] = defaultdict(list)
            by_date_res: dict[str, list[MemoryResource]] = defaultdict(list)
            for m in items:
                by_date_items[m.valid_from.strftime("%Y-%m-%d")].append(m)
            for r in resources:
                by_date_res[r.created_at.strftime("%Y-%m-%d")].append(r)
            all_dates = sorted(set(by_date_items) | set(by_date_res), reverse=True)
            nodes: list[UriNode] = []
            for d in all_dates:
                mc = len(by_date_items.get(d, ()))
                rc = len(by_date_res.get(d, ()))
                parts: list[str] = []
                if mc:
                    parts.append(f"{mc} 条记忆")
                if rc:
                    parts.append(f"{rc} 个资源")
                nodes.append(
                    UriNode(
                        uri=f"mem://timeline/{d}/",
                        name=d,
                        kind="dir",
                        item_count=mc + rc,
                        abstract_l0=" / ".join(parts),
                    )
                )
            return nodes

        suffix = norm[len("mem://timeline/") :]
        if "/" in suffix:
            return []
        date_str = suffix
        day_nodes: list[UriNode] = []
        for m in items:
            if m.valid_from.strftime("%Y-%m-%d") == date_str:
                day_nodes.append(
                    UriNode(
                        uri=f"mem://timeline/{date_str}/{m.id}.md",
                        name=f"{m.id}.md",
                        kind="file",
                        item_count=1,
                        abstract_l0=m.summary_l0.strip() or m.text.strip()[:80],
                        memory_id=m.id,
                    )
                )
        for r in resources:
            if r.created_at.strftime("%Y-%m-%d") == date_str:
                day_nodes.append(
                    UriNode(
                        uri=f"mem://timeline/{date_str}/{r.id}.md",
                        name=f"{r.id}.md",
                        kind="file",
                        item_count=max(1, r.chunk_count),
                        abstract_l0=r.summary_l0.strip() or r.title,
                        memory_id=r.id,
                    )
                )
        day_nodes.sort(key=lambda n: n.name)
        return day_nodes

    @classmethod
    def render_timeline_view(
        cls,
        uri: str,
        items: list[MemoryItem],
        resources: list[MemoryResource],
        tier: UriTier = UriTier.L1,
    ) -> str:
        """Render progressive L0/L1/L2 view for mem://timeline/ root, date, or entry."""
        norm = cls.normalize_uri(uri).rstrip("/")
        rel = norm[len("mem://timeline") :].lstrip("/")
        if not rel:
            filtered_items = list(items)
            filtered_res = list(resources)
        else:
            parts = rel.split("/")
            date_str = parts[0]
            filtered_items = [
                m for m in items if m.valid_from.strftime("%Y-%m-%d") == date_str
            ]
            filtered_res = [
                r for r in resources if r.created_at.strftime("%Y-%m-%d") == date_str
            ]
            if len(parts) >= 2:
                entry_id = parts[1].removesuffix(".md")
                filtered_items = [m for m in filtered_items if m.id == entry_id]
                filtered_res = [r for r in filtered_res if r.id == entry_id]

        if tier == UriTier.L0:
            return cls._render_l0_abstract(norm, filtered_items, [], filtered_res)
        if tier == UriTier.L1:
            return cls._render_l1_overview(norm, filtered_items, [], filtered_res)
        if not filtered_items and not filtered_res:
            return f"# {norm} (L2 Details)\n\n(空)"
        blocks: list[str] = []
        for m in filtered_items:
            blocks.append(
                f"## {m.uri_path} (`{m.id}` | {m.valid_from.isoformat()})\n\n{m.text}"
            )
        for r in filtered_res:
            blocks.append(
                f"## {r.uri_path} (`{r.id}` | {r.title} | {r.created_at.isoformat()})\n\n"
                f"{r.content}"
            )
        return f"# {norm} (L2 Details)\n\n" + "\n\n".join(blocks)

    @staticmethod
    def render_profile_md(
        profile: UserProfile,
        *,
        profile_template: dict[str, Any] | None = None,
    ) -> str:
        """Render canonical Markdown + YAML frontmatter for a UserProfile."""
        static_md = "\n".join(f"- {s}" for s in profile.static_facts) or "- (暂无)"
        dynamic_md = "\n".join(f"- {d}" for d in profile.dynamic_context) or "- (暂无)"
        template_block = ""
        if isinstance(profile_template, dict):
            raw_sections = profile_template.get("sections")
            if isinstance(raw_sections, list) and raw_sections:
                sec_lines: list[str] = ["\n## Template Sections"]
                for sec in raw_sections:
                    if not isinstance(sec, dict):
                        continue
                    key = str(sec.get("key", "")).strip()
                    title = str(sec.get("title", "")).strip() or key
                    if not title:
                        continue
                    key_lower = key.lower()
                    matched = [
                        fact
                        for fact in (*profile.static_facts, *profile.dynamic_context)
                        if key_lower
                        and (
                            key_lower in fact.lower()
                            or title.lower() in fact.lower()
                        )
                    ]
                    sec_lines.append(f"\n### {title}")
                    if matched:
                        sec_lines.extend(f"- {m}" for m in matched)
                    else:
                        sec_lines.append("- (暂无)")
                if len(sec_lines) > 1:
                    template_block = "\n".join(sec_lines) + "\n"
        return (
            f"---\nsubject_id: {profile.subject_id}\nspace_id: {profile.space_id}\n"
            f"updated_at: {profile.updated_at.isoformat()}\nsource_of_truth: memohub_db\n---\n\n"
            f"# User Profile ({profile.subject_id})\n\n"
            f"## Static Facts\n{static_md}\n\n"
            f"## Dynamic Context\n{dynamic_md}\n"
            f"{template_block}"
        )

    @staticmethod
    def _render_profile_section_md(
        profile: UserProfile, section_title: str, uri_leaf: str, entries: list[str]
    ) -> str:
        bullets = "\n".join(f"- {entry}" for entry in entries) or "- (暂无)"
        return (
            f"---\nsubject_id: {profile.subject_id}\nspace_id: {profile.space_id}\n"
            f"updated_at: {profile.updated_at.isoformat()}\nsource_of_truth: memohub_db\n---\n\n"
            f"# mem://personal/{profile.subject_id}/profile/{uri_leaf} ({section_title})\n\n"
            f"{bullets}\n"
        )

    @staticmethod
    def render_fact_type_md(
        fact_type: FactType,
        items: list[MemoryItem],
        subject_id: str,
        space_id: str,
    ) -> str:
        """Render canonical category Markdown + YAML frontmatter for active facts."""
        lines = [
            "---",
            f"subject_id: {subject_id}",
            f"space_id: {space_id}",
            f"fact_type: {fact_type.value}",
            "source_of_truth: memohub_db",
            "---",
            "",
            f"# Memories: {fact_type.value} ({subject_id})",
        ]
        for m in items:
            sources_str = ", ".join(m.source_ids) if m.source_ids else "(none)"
            lines.extend(
                [
                    "",
                    f"## {m.id}",
                    f"- uri_path: {m.uri_path}",
                    f"- valid_from: {m.valid_from.isoformat()}",
                    f"- confidence: {m.confidence}",
                    f"- proof_count: {m.proof_count}",
                    f"- source_ids: {sources_str}",
                    "",
                    m.text,
                ]
            )
        lines.append("")
        return "\n".join(lines)

    @staticmethod
    def render_observation_md(item: MemoryItem) -> str:
        """Render canonical Markdown + YAML frontmatter for an active L2_observation."""
        bucket_scope = str(item.attrs.get("bucket_scope") or "")
        fingerprint = str(item.attrs.get("consolidation_fingerprint") or "")
        raw_parents = item.attrs.get("parent_memory_ids")
        parent_ids = (
            [str(pid) for pid in raw_parents if isinstance(pid, str) and pid]
            if isinstance(raw_parents, list)
            else []
        )
        parents_str = ", ".join(parent_ids) if parent_ids else "(none)"
        sources_str = ", ".join(item.source_ids) if item.source_ids else "(none)"
        lines = [
            "---",
            f"id: {item.id}",
            f"subject_id: {item.user_id}",
            f"space_id: {item.space_id}",
            f"layer: {item.layer.value}",
            f"visibility: {item.visibility.value}",
            f"uri_path: {item.uri_path}",
            f"bucket_scope: {bucket_scope}",
            f"consolidation_fingerprint: {fingerprint}",
            f"recorded_at: {item.recorded_at.isoformat()}",
            f"confidence: {item.confidence}",
            f"proof_count: {item.proof_count}",
            "source_of_truth: memohub_db",
            "---",
            "",
            f"# Observation: {item.id}",
            "",
            f"- summary_l0: {item.summary_l0.strip() or item.text.strip()[:80]}",
            f"- parent_memory_ids: {parents_str}",
            f"- source_ids: {sources_str}",
            "",
            item.text,
            "",
        ]
        return "\n".join(lines)

    @staticmethod
    def render_ref_md(source: MemorySource, summary_item: MemoryItem) -> str:
        """Render canonical UTF-8 Markdown + YAML frontmatter for an offloaded L0 reference."""
        fence = _safe_markdown_fence(source.content)
        lines = [
            "---",
            f"source_id: {source.id}",
            f"memory_id: {summary_item.id}",
            f"subject_id: {summary_item.user_id}",
            f"space_id: {summary_item.space_id}",
            f"visibility: {summary_item.visibility.value}",
            f"kind: {source.kind}",
            f"uri_path: {summary_item.uri_path}",
            f"occurred_at: {source.occurred_at.isoformat()}",
            f"pii_redacted: {str(source.pii_redacted).lower()}",
            f"offload_chars: {len(source.content)}",
            f"offload_lines: {len(source.content.splitlines())}",
            "source_of_truth: memohub_db",
            "---",
            "",
            f"# Offloaded Reference: {source.id}",
            "",
            "## Summary",
            summary_item.text,
            "",
            "## Content",
            f"{fence}text",
            source.content,
            fence,
            "",
        ]
        return "\n".join(lines)

    @staticmethod
    def render_slot_markdown(slot: MemorySlot) -> str:
        """Render canonical Markdown + YAML frontmatter for an active structured slot."""
        valid_to_str = slot.valid_to.isoformat() if slot.valid_to is not None else "null"
        source_id_str = slot.source_id if slot.source_id else "null"
        value_json = json.dumps(slot.value, ensure_ascii=False, indent=2)
        lines = [
            "---",
            f"subject_id: {slot.subject_id}",
            f"space_id: {slot.space_id}",
            f"slot_key: {slot.slot_key}",
            f"value_type: {slot.value_type.value}",
            f"visibility: {slot.visibility.value}",
            f"version: {slot.version}",
            f"valid_from: {slot.valid_from.isoformat()}",
            f"valid_to: {valid_to_str}",
            f"status: {slot.status.value}",
            f"updated_by: {slot.updated_by}",
            f"source_id: {source_id_str}",
            f"uri_path: {slot.uri_path}",
            "source_of_truth: memohub_db",
            "---",
            "",
            f"# Slot: {slot.slot_key}",
            "",
            f"- space_id: {slot.space_id}",
            f"- subject_id: {slot.subject_id}",
            f"- value_type: {slot.value_type.value}",
            f"- visibility: {slot.visibility.value}",
            f"- version: {slot.version}",
            f"- valid_from: {slot.valid_from.isoformat()}",
            f"- valid_to: {valid_to_str}",
            f"- updated_by: {slot.updated_by}",
            f"- source_id: {slot.source_id or '(none)'}",
            "",
            "```json",
            value_json,
            "```",
            "",
        ]
        return "\n".join(lines)

    def _safe_personal_dir(self, subject_id: str) -> Path:
        """Validate subject_id against path traversal and return safe personal projection dir."""
        if not isinstance(subject_id, str) or not subject_id or not subject_id.strip():
            raise InvalidInputError("Invalid subject_id: must be a non-empty string")
        stem = subject_id.split(".", 1)[0].upper()
        if (
            subject_id in {".", ".."}
            or ".." in subject_id
            or any(ch in subject_id for ch in _WINDOWS_INVALID_CHARS)
            or any(ord(ch) < 32 for ch in subject_id)
            or subject_id.endswith((".", " "))
            or subject_id.startswith(" ")
            or stem in _WINDOWS_RESERVED_NAMES
        ):
            raise InvalidInputError(f"Unsafe subject_id for local filesystem path: {subject_id!r}")
        base_dir = (self.export_dir / "personal").resolve()
        candidate = (base_dir / subject_id).resolve()
        if candidate == base_dir or candidate.parent != base_dir:
            raise InvalidInputError(f"Resolved path escapes personal export root: {subject_id!r}")
        return candidate

    @staticmethod
    def _atomic_write_text(path: Path, content: str) -> None:
        """Write UTF-8 text atomically via a unique sibling temp file and os.replace."""
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(content, encoding="utf-8", newline="\n")
            os.replace(tmp, path)
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise

    def _write_personal_profile_files(
        self, personal_dir: Path, profile: UserProfile
    ) -> list[Path]:
        persona_path = personal_dir / "persona.md"
        static_path = personal_dir / "profile" / "static.md"
        dynamic_path = personal_dir / "profile" / "dynamic.md"
        self._atomic_write_text(persona_path, self.render_profile_md(profile))
        self._atomic_write_text(
            static_path,
            self._render_profile_section_md(
                profile, "Static Profile", "static.md", profile.static_facts
            ),
        )
        self._atomic_write_text(
            dynamic_path,
            self._render_profile_section_md(
                profile, "Dynamic Profile", "dynamic.md", profile.dynamic_context
            ),
        )
        return [persona_path, static_path, dynamic_path]

    def sync_personal_profile_md(self, profile: UserProfile) -> Path | None:
        if not self.enable_local_md:
            return None
        personal_dir = self._safe_personal_dir(profile.subject_id)
        written = self._write_personal_profile_files(personal_dir, profile)
        return written[0]

    def sync_personal_slots(
        self,
        subject_id: str,
        space_id: str,
        slots: list[MemorySlot],
    ) -> list[Path]:
        """Atomically project Personal active structured slots to slots/{slot_key}.md."""
        if not self.enable_local_md:
            return []
        personal_dir = self._safe_personal_dir(subject_id)
        slots_dir = (personal_dir / "slots").resolve()
        if slots_dir.parent != personal_dir:
            raise InvalidInputError(f"Resolved slots dir escapes personal dir: {subject_id!r}")

        active_slots = [
            s
            for s in slots
            if s.status == MemoryStatus.ACTIVE
            and s.valid_to is None
            and s.subject_id == subject_id
            and s.space_id == space_id
        ]
        written: list[Path] = []
        active_files: set[str] = set()
        for slot in active_slots:
            safe_key = validate_slot_key(slot.slot_key)
            slot_path = (slots_dir / f"{safe_key}.md").resolve()
            if slot_path.parent != slots_dir:
                raise InvalidInputError(
                    f"Slot path escapes personal slots dir: {slot.slot_key!r}"
                )
            self._atomic_write_text(slot_path, self.render_slot_markdown(slot))
            active_files.add(slot_path.name)
            written.append(slot_path)

        if slots_dir.is_dir():
            for existing in slots_dir.glob("*.md"):
                if existing.name not in active_files:
                    existing.unlink(missing_ok=True)
        return sorted(written)

    @staticmethod
    def _validate_safe_filename_stem(raw_id: str) -> str:
        if not isinstance(raw_id, str) or not raw_id.strip():
            raise InvalidInputError("Invalid observation id: must be a non-empty string")
        cleaned = raw_id.strip()
        stem = cleaned.split(".", 1)[0].upper()
        if (
            cleaned in {".", ".."}
            or ".." in cleaned
            or any(ch in cleaned for ch in _WINDOWS_INVALID_CHARS)
            or any(ord(ch) < 32 for ch in cleaned)
            or cleaned.endswith((".", " "))
            or cleaned.startswith(" ")
            or stem in _WINDOWS_RESERVED_NAMES
        ):
            raise InvalidInputError(f"Unsafe observation id for local filesystem path: {raw_id!r}")
        return cleaned

    def sync_personal_observations_md(
        self,
        space_id: str,
        user_id: str,
        observations: list[MemoryItem],
    ) -> list[Path]:
        """Atomically project Personal L2_observations to personal/{user_id}/observations/."""
        if not self.enable_local_md:
            return []
        personal_dir = self._safe_personal_dir(user_id)
        obs_dir = (personal_dir / "observations").resolve()
        if obs_dir.parent != personal_dir:
            raise InvalidInputError(f"Resolved observations dir escapes personal dir: {user_id!r}")

        active_obs = [
            m
            for m in observations
            if m.layer == MemoryLayer.L2_OBSERVATION
            and m.status == MemoryStatus.ACTIVE
            and m.valid_to is None
            and m.space_id == space_id
            and m.user_id == user_id
        ]
        written: list[Path] = []
        active_files: set[str] = set()
        for obs in active_obs:
            safe_id = self._validate_safe_filename_stem(obs.id)
            obs_path = (obs_dir / f"{safe_id}.md").resolve()
            if obs_path.parent != obs_dir:
                raise InvalidInputError(
                    f"Observation path escapes personal observations dir: {obs.id!r}"
                )
            self._atomic_write_text(obs_path, self.render_observation_md(obs))
            active_files.add(obs_path.name)
            written.append(obs_path)

        if obs_dir.is_dir():
            for existing in obs_dir.glob("*.md"):
                if existing.name not in active_files:
                    existing.unlink(missing_ok=True)
        return sorted(written)

    def sync_personal_refs_md(
        self,
        space_id: str,
        user_id: str,
        ref_pairs: list[tuple[MemoryItem, MemorySource]],
    ) -> list[Path]:
        """Atomically project Personal offloaded refs to personal/{user_id}/refs/{source_id}.md."""
        if not self.enable_local_md:
            return []
        personal_dir = self._safe_personal_dir(user_id)
        refs_dir = (personal_dir / "refs").resolve()
        if refs_dir.parent != personal_dir:
            raise InvalidInputError(f"Resolved refs dir escapes personal dir: {user_id!r}")

        active_pairs = [
            (item, src)
            for item, src in ref_pairs
            if item.status == MemoryStatus.ACTIVE
            and item.valid_to is None
            and item.space_id == space_id
            and item.user_id == user_id
            and src.deleted_at is None
            and src.space_id == space_id
        ]
        written: list[Path] = []
        active_files: set[str] = set()
        for item, src in active_pairs:
            safe_id = self._validate_safe_filename_stem(src.id)
            ref_path = (refs_dir / f"{safe_id}.md").resolve()
            if ref_path.parent != refs_dir:
                raise InvalidInputError(f"Reference path escapes personal refs dir: {src.id!r}")
            self._atomic_write_text(ref_path, self.render_ref_md(src, item))
            active_files.add(ref_path.name)
            written.append(ref_path)

        if refs_dir.is_dir():
            for existing in refs_dir.glob("*.md"):
                if existing.name not in active_files:
                    existing.unlink(missing_ok=True)
        return sorted(written)

    def sync_personal_workspace(
        self,
        profile: UserProfile | None,
        items: list[MemoryItem],
        subject_id: str,
        space_id: str,
        slots: list[MemorySlot] | None = None,
        ref_pairs: list[tuple[MemoryItem, MemorySource]] | None = None,
    ) -> list[Path]:
        """Atomically project Personal profile + active L0/L1/category memories to local .md."""
        if not self.enable_local_md:
            return []
        personal_dir = self._safe_personal_dir(subject_id)
        active_items = [
            m for m in items if m.status == MemoryStatus.ACTIVE and m.valid_to is None
        ]
        active_facts = [m for m in active_items if m.layer != MemoryLayer.L2_OBSERVATION]
        active_observations = [m for m in active_items if m.layer == MemoryLayer.L2_OBSERVATION]
        written: list[Path] = []

        effective_profile = profile
        if effective_profile is None and (
            active_items or (personal_dir / "persona.md").is_file()
        ):
            effective_profile = UserProfile(
                tenant_id="local",
                space_id=space_id,
                subject_id=subject_id,
            )
        if effective_profile is not None:
            written.extend(self._write_personal_profile_files(personal_dir, effective_profile))

        memories_dir = personal_dir / "memories"
        mem_base_uri = f"mem://personal/{subject_id}/memories/"
        abstract_path = memories_dir / ".abstract.md"
        overview_path = memories_dir / ".overview.md"
        self._atomic_write_text(
            abstract_path, self._render_l0_abstract(mem_base_uri, active_facts)
        )
        self._atomic_write_text(
            overview_path, self._render_l1_overview(mem_base_uri, active_facts)
        )
        written.extend([abstract_path, overview_path])

        grouped: dict[FactType, list[MemoryItem]] = defaultdict(list)
        for item in active_facts:
            grouped[item.fact_type].append(item)

        active_category_files: set[str] = set()
        for ft in sorted(grouped, key=lambda f: f.value):
            filename = f"{ft.value}.md"
            active_category_files.add(filename)
            cat_path = memories_dir / filename
            self._atomic_write_text(
                cat_path,
                self.render_fact_type_md(ft, grouped[ft], subject_id, space_id),
            )
            written.append(cat_path)

        preserved = {".abstract.md", ".overview.md"} | active_category_files
        if memories_dir.is_dir():
            for existing in memories_dir.glob("*.md"):
                if existing.name not in preserved:
                    existing.unlink(missing_ok=True)

        if active_observations or (personal_dir / "observations").is_dir():
            written.extend(
                self.sync_personal_observations_md(space_id, subject_id, active_observations)
            )

        if slots is not None:
            written.extend(self.sync_personal_slots(subject_id, space_id, slots))

        if ref_pairs is not None and (ref_pairs or (personal_dir / "refs").is_dir()):
            written.extend(self.sync_personal_refs_md(space_id, subject_id, ref_pairs))

        return sorted(written)

    def parse_personal_profile_md(
        self, subject_id: str
    ) -> tuple[dict[str, str], list[str], list[str]]:
        """Parse and validate Personal persona.md YAML frontmatter and static/dynamic bullets."""
        personal_dir = self._safe_personal_dir(subject_id)
        persona_path = personal_dir / "persona.md"
        if not persona_path.is_file():
            raise InvalidInputError(
                f"Personal profile Markdown not found for subject {subject_id!r}"
            )

        raw_text = persona_path.read_text(encoding="utf-8").lstrip("\ufeff").replace("\r\n", "\n")
        lines = raw_text.split("\n")
        if not lines or lines[0].strip() != "---":
            raise InvalidInputError(
                "Missing YAML frontmatter opening delimiter '---' in persona.md"
            )

        close_idx: int | None = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                close_idx = idx
                break
        if close_idx is None:
            raise InvalidInputError(
                "Missing YAML frontmatter closing delimiter '---' in persona.md"
            )

        frontmatter: dict[str, str] = {}
        for line in lines[1:close_idx]:
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            key, sep, val = stripped.partition(":")
            if not sep:
                raise InvalidInputError(f"Invalid YAML frontmatter line: {line!r}")
            k = key.strip()
            v = val.strip()
            if len(v) >= 2 and ((v[0] == v[-1] == '"') or (v[0] == v[-1] == "'")):
                v = v[1:-1]
            frontmatter[k] = v

        if frontmatter.get("source_of_truth") != "memohub_db":
            raise InvalidInputError("Frontmatter must declare 'source_of_truth: memohub_db'")
        if not frontmatter.get("subject_id") or not frontmatter.get("space_id"):
            raise InvalidInputError(
                "Frontmatter must declare non-empty 'subject_id' and 'space_id'"
            )

        static_facts: list[str] = []
        dynamic_context: list[str] = []
        seen_static = False
        seen_dynamic = False
        current_section: str | None = None

        for line in lines[close_idx + 1 :]:
            stripped = line.strip()
            if stripped == "## Static Facts":
                if seen_static:
                    raise InvalidInputError("Duplicate '## Static Facts' heading in persona.md")
                seen_static = True
                current_section = "static"
                continue
            if stripped == "## Dynamic Context":
                if seen_dynamic:
                    raise InvalidInputError("Duplicate '## Dynamic Context' heading in persona.md")
                seen_dynamic = True
                current_section = "dynamic"
                continue
            if stripped.startswith("#"):
                current_section = None
                continue
            if current_section is None or not stripped:
                continue
            if stripped.startswith("- "):
                bullet = stripped[2:].strip()
                if bullet and bullet != "(暂无)":
                    if current_section == "static":
                        static_facts.append(bullet)
                    else:
                        dynamic_context.append(bullet)

        if not seen_static or not seen_dynamic:
            raise InvalidInputError(
                "persona.md must contain both '## Static Facts' and '## Dynamic Context' headings"
            )
        return frontmatter, static_facts, dynamic_context

    def erase_personal_projection(self, subject_id: str) -> int:
        """Delete personal/{subject_id}/ projection directory tree and return removed file count."""
        personal_dir = self._safe_personal_dir(subject_id)
        if not personal_dir.exists():
            return 0
        if personal_dir.is_file():
            personal_dir.unlink()
            return 1
        file_count = sum(1 for p in personal_dir.rglob("*") if p.is_file())
        shutil.rmtree(personal_dir)
        return file_count
