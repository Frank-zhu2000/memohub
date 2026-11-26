"""mem:// virtual directory L0/L1/L2 renderer & Personal-mode readable Markdown projector."""

from __future__ import annotations

from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import unquote

from memohub.models import MemoryItem, MemorySource, UriNode, UriTier, UserProfile


class UriProjector:
    """Projects DB truth into progressive mem:// tiers and optional Personal local .md files."""

    def __init__(self, export_dir: str, enable_local_md: bool = True) -> None:
        self.export_dir = Path(export_dir)
        self.enable_local_md = enable_local_md

    @staticmethod
    def normalize_uri(uri: str) -> str:
        """Normalize a mem:// virtual URI and reject path-traversal attempts."""
        if not isinstance(uri, str):
            raise ValueError("URI must be a string")
        raw = uri.strip()
        if "\x00" in raw:
            raise ValueError("Invalid null byte in URI")

        decoded = raw
        for _ in range(4):
            next_decoded = unquote(decoded)
            if next_decoded == decoded:
                break
            decoded = next_decoded
        if "\x00" in decoded:
            raise ValueError("Invalid null byte in URI")

        normalized_input = decoded.replace("\\", "/")
        lowered = normalized_input.lower()
        if lowered.startswith("mem://"):
            rest = normalized_input[6:]
        elif "://" in normalized_input:
            raise ValueError(f"Unsupported URI scheme in {uri!r}; expected mem://")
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
                raise ValueError(f"Path traversal '..' is not allowed in URI: {uri!r}")
            segments.append(seg)

        if not segments:
            return "mem://"
        joined = "/".join(segments)
        return f"mem://{joined}/" if had_trailing_slash else f"mem://{joined}"

    @staticmethod
    def is_profile_uri(normalized_uri: str) -> bool:
        """Return True if normalized_uri points to a virtual profile Markdown leaf."""
        return (
            normalized_uri in {"mem://profile/static.md", "mem://profile/dynamic.md"}
            or normalized_uri in {"mem://profile/persona.md", "mem://persona.md"}
            or normalized_uri.endswith("/profile/static.md")
            or normalized_uri.endswith("/profile/dynamic.md")
            or normalized_uri.endswith("/profile/persona.md")
            or normalized_uri.endswith("/persona.md")
        )

    @classmethod
    def _match_scope(cls, target_uri: str, item_uri: str) -> bool:
        if target_uri == "mem://":
            return item_uri.startswith("mem://")
        if target_uri.endswith("/"):
            return item_uri.startswith(target_uri)
        return item_uri == target_uri or item_uri.startswith(f"{target_uri}/")

    @classmethod
    def filter_items_for_uri(cls, uri: str, items: list[MemoryItem]) -> list[MemoryItem]:
        """Filter items to those strictly at or beneath normalized uri's path boundary."""
        norm_target = cls.normalize_uri(uri)
        matched: list[MemoryItem] = []
        for item in items:
            try:
                norm_item = cls.normalize_uri(item.uri_path)
            except ValueError:
                continue
            if cls._match_scope(norm_target, norm_item):
                matched.append(item)
        return matched

    @staticmethod
    def _format_dir_abstract(items: list[MemoryItem], virtual_count: int) -> str:
        if items:
            counts = Counter(m.fact_type.value for m in items)
            dist = ", ".join(f"{ft}: {cnt}" for ft, cnt in sorted(counts.items()))
            if virtual_count > 0:
                return f"共 {len(items) + virtual_count} 项 ({dist}, profile: {virtual_count})"
            return f"共 {len(items)} 条记忆 ({dist})"
        return f"用户画像视图 ({virtual_count} 个文件)"

    def list_uri_children(
        self,
        base_uri: str,
        items: list[MemoryItem],
        profile: UserProfile | None = None,
    ) -> list[UriNode]:
        """Compute immediate directory and file UriNodes under base_uri."""
        norm_base = self.normalize_uri(base_uri)
        dir_prefix = (
            norm_base
            if (norm_base == "mem://" or norm_base.endswith("/"))
            else f"{norm_base}/"
        )

        dir_items: dict[str, list[MemoryItem]] = defaultdict(list)
        dir_virtual_counts: dict[str, int] = defaultdict(int)
        file_nodes: dict[str, UriNode] = {}

        for item in items:
            try:
                norm_item = self.normalize_uri(item.uri_path)
            except ValueError:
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

        all_dir_names = sorted(set(dir_items.keys()) | set(dir_virtual_counts.keys()))
        nodes: list[UriNode] = [
            UriNode(
                uri=f"{dir_prefix}{dname}/",
                name=dname,
                kind="dir",
                item_count=len(dir_items.get(dname, ())) + dir_virtual_counts.get(dname, 0),
                abstract_l0=self._format_dir_abstract(
                    dir_items.get(dname, []), dir_virtual_counts.get(dname, 0)
                ),
            )
            for dname in all_dir_names
        ]
        nodes.extend(sorted(file_nodes.values(), key=lambda n: (n.name, n.uri)))
        return nodes

    def render_uri_view(
        self,
        uri: str,
        items: list[MemoryItem],
        tier: UriTier = UriTier.L1,
        profile: UserProfile | None = None,
        provenance_map: dict[str, list[MemorySource]] | None = None,
    ) -> str:
        norm_uri = self.normalize_uri(uri)

        if norm_uri == "mem://profile/static.md" or norm_uri.endswith("/profile/static.md"):
            if profile is None or not profile.static_facts:
                return f"# {norm_uri} (Static Profile)\n\n(空)"
            bullets = "\n".join(f"- {fact}" for fact in profile.static_facts)
            return f"# {norm_uri} (Static Profile)\n\n{bullets}"

        if norm_uri == "mem://profile/dynamic.md" or norm_uri.endswith("/profile/dynamic.md"):
            if profile is None or not profile.dynamic_context:
                return f"# {norm_uri} (Dynamic Profile)\n\n(空)"
            bullets = "\n".join(f"- {entry}" for entry in profile.dynamic_context)
            return f"# {norm_uri} (Dynamic Profile)\n\n{bullets}"

        if (
            norm_uri in {"mem://profile/persona.md", "mem://persona.md"}
            or norm_uri.endswith("/profile/persona.md")
            or norm_uri.endswith("/persona.md")
        ):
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

        if effective_tier == UriTier.L0:
            if not scoped:
                return f"# {target_uri} (L0 Abstract)\n\n共 0 条记忆。(空)"
            counts = Counter(m.fact_type.value for m in scoped)
            dist = ", ".join(f"{ft}: {cnt}" for ft, cnt in sorted(counts.items()))
            return f"# {target_uri} (L0 Abstract)\n\n共 {len(scoped)} 条记忆（{dist}）。"

        if effective_tier == UriTier.L1:
            if not scoped:
                return f"# {target_uri} (L1 Overview)\n\n(空)"
            grouped: dict[str, list[MemoryItem]] = defaultdict(list)
            for item in scoped:
                grouped[item.fact_type.value].append(item)
            sections: list[str] = []
            for ft in sorted(grouped):
                lines = [f"## {ft}"]
                for m in grouped[ft]:
                    date_str = m.valid_from.strftime("%Y-%m-%d")
                    preview = m.summary_l0.strip() or m.text.strip()[:80]
                    lines.append(f"- `{m.id[:8]}` (`{ft}`, {date_str}): {preview}")
                sections.append("\n".join(lines))
            return f"# {target_uri} (L1 Overview)\n\n" + "\n\n".join(sections)

        if not scoped:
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
            lines.append("")
            lines.append(m.text)
            blocks.append("\n".join(lines))
        return f"# {target_uri} (L2 Details)\n\n" + "\n\n".join(blocks)

    @staticmethod
    def render_profile_md(profile: UserProfile) -> str:
        """Render canonical Markdown + YAML frontmatter for a UserProfile."""
        static_md = "\n".join(f"- {s}" for s in profile.static_facts) or "- (暂无)"
        dynamic_md = "\n".join(f"- {d}" for d in profile.dynamic_context) or "- (暂无)"
        return (
            f"---\nsubject_id: {profile.subject_id}\nspace_id: {profile.space_id}\n"
            f"updated_at: {profile.updated_at.isoformat()}\nsource_of_truth: memohub_db\n---\n\n"
            f"# User Profile ({profile.subject_id})\n\n"
            f"## Static Facts\n{static_md}\n\n"
            f"## Dynamic Context\n{dynamic_md}\n"
        )

    def sync_personal_profile_md(self, profile: UserProfile) -> Path | None:
        if not self.enable_local_md:
            return None
        target = self.export_dir / "personal" / profile.subject_id / "persona.md"
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(self.render_profile_md(profile), encoding="utf-8")
        return target
