"""mem:// virtual directory L0/L1/L2 renderer & Personal-mode readable Markdown projector."""

from pathlib import Path

from memohub.models import MemoryItem, UriTier, UserProfile


class UriProjector:
    """Projects DB truth into progressive mem:// tiers and optional Personal local .md files."""

    def __init__(self, export_dir: str, enable_local_md: bool = True) -> None:
        self.export_dir = Path(export_dir)
        self.enable_local_md = enable_local_md

    def render_uri_view(self, uri: str, items: list[MemoryItem], tier: UriTier) -> str:
        if tier == UriTier.L0:
            return f"# {uri} (L0 Abstract)\n\n共 {len(items)} 条有效记忆。"
        if tier == UriTier.L1:
            bullets = [
                f"- `{m.id[:8]}` ({m.fact_type.value}): {m.summary_l0 or m.text[:80]}"
                for m in items
            ]
            return f"# {uri} (L1 Overview)\n\n" + ("\n".join(bullets) or "(空)")
        blocks = [
            f"## {m.uri_path} (`{m.id}`)\n"
            f"- 有效期: {m.valid_from.isoformat()} ~ {m.valid_to or 'present'}\n"
            f"- 可见性: `{m.visibility.value}` | 置信度: {m.confidence}\n\n{m.text}\n"
            for m in items
        ]
        return f"# {uri} (L2 Details)\n\n" + ("\n".join(blocks) or "(空)")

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
