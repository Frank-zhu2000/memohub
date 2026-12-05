"""Contract and security hygiene tests for the MemoHub v1.0.0 OSS Showcase & Archify assets."""

from __future__ import annotations

import re
from pathlib import Path

import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
SITE_DIR = REPO_ROOT / "site"

_WINDOWS_DRIVE_PATH_RE = re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[/\\]")


def test_oss_license_and_pages_workflow_exist_and_are_valid() -> None:
    """Repository includes Apache-2.0 LICENSE and official GitHub Pages deploy workflow."""
    license_path = REPO_ROOT / "LICENSE"
    assert license_path.is_file()
    license_text = license_path.read_text(encoding="utf-8")
    assert "Apache License" in license_text
    assert "Version 2.0" in license_text

    pages_wf = REPO_ROOT / ".github" / "workflows" / "pages.yml"
    assert pages_wf.is_file()
    doc = yaml.safe_load(pages_wf.read_text(encoding="utf-8"))
    assert isinstance(doc, dict)
    assert doc["permissions"]["pages"] == "write"
    steps = doc["jobs"]["deploy"]["steps"]
    uses_list = [str(step.get("uses", "")) for step in steps]
    assert any("actions/configure-pages" in u for u in uses_list)
    assert any("actions/upload-pages-artifact" in u for u in uses_list)
    assert any("actions/deploy-pages" in u for u in uses_list)


def test_showcase_site_assets_zero_cdn_zero_xss_and_zero_drive_paths() -> None:
    """Showcase site has all Archify HTML/SVG assets, zero CDN deps, zero XSS sinks, zero paths."""
    required_files = (
        SITE_DIR / "index.html",
        SITE_DIR / "styles.css",
        SITE_DIR / "app.js",
        SITE_DIR / "diagrams" / "memohub-architecture.html",
        SITE_DIR / "diagrams" / "memohub-dataflow.html",
        SITE_DIR / "assets" / "memohub-architecture-dark.svg",
        SITE_DIR / "assets" / "memohub-architecture-light.svg",
        SITE_DIR / "assets" / "memohub-dataflow-dark.svg",
        SITE_DIR / "assets" / "memohub-dataflow-light.svg",
    )
    for path in required_files:
        assert path.is_file(), f"Missing showcase asset: {path}"
        content = path.read_text(encoding="utf-8")
        assert content.strip(), f"Empty showcase asset: {path}"
        hits = _WINDOWS_DRIVE_PATH_RE.findall(content)
        assert not hits, f"Windows drive path leaked into {path}: {hits}"

    html = (SITE_DIR / "index.html").read_text(encoding="utf-8")
    css = (SITE_DIR / "styles.css").read_text(encoding="utf-8")
    js = (SITE_DIR / "app.js").read_text(encoding="utf-8")

    for src_name, text in (("index.html", html), ("styles.css", css), ("app.js", js)):
        assert "cdn." not in text.lower(), f"External CDN found in {src_name}"
        assert "fonts.googleapis.com" not in text.lower(), f"External Google Fonts in {src_name}"
        assert "unpkg.com" not in text.lower(), f"External unpkg CDN in {src_name}"

    for unsafe_sink in (
        "innerHTML",
        "outerHTML",
        "insertAdjacentHTML",
        "document.write",
        "eval(",
        "new Function",
    ):
        assert unsafe_sink not in js, f"Unsafe DOM sink {unsafe_sink!r} found in site/app.js"

    for required_ref in (
        "diagrams/memohub-architecture.html",
        "diagrams/memohub-dataflow.html",
        "assets/memohub-architecture-dark.svg",
        "assets/memohub-architecture-light.svg",
    ):
        assert required_ref in html or required_ref in js

    for font_name in ("inter-latin-var.woff2", "jetbrains-mono-latin-var.woff2"):
        font_path = SITE_DIR / "fonts" / font_name
        assert font_path.is_file(), f"Missing self-hosted font: {font_path}"
        assert font_path.read_bytes()[:4] == b"wOF2", f"Invalid WOFF2 header: {font_path}"
        assert f"fonts/{font_name}" in css

    assert (REPO_ROOT / "DESIGN.md").is_file(), "Missing root DESIGN.md visual constitution"


def test_readme_links_in_repo_archify_svgs_with_zero_broken_parent_links() -> None:
    """Bilingual READMEs, companion guides, adaptive SVGs, and console captures stay intact."""
    for doc_name in ("README.md", "README_EN.md", "INSTALL.md", "CONTRIBUTING.md"):
        doc_path = REPO_ROOT / doc_name
        assert doc_path.is_file(), f"Missing root documentation file: {doc_name}"
        text = doc_path.read_text(encoding="utf-8")
        assert text.strip(), f"Empty documentation file: {doc_name}"
        assert "../design/" not in text, f"{doc_name} must not contain broken parent links"
        hits = _WINDOWS_DRIVE_PATH_RE.findall(text)
        assert not hits, f"Windows drive path leaked into {doc_name}: {hits}"

    for lang in ("cn", "en"):
        for theme in ("light", "dark"):
            for kind in ("hero", "capabilities"):
                svg = REPO_ROOT / "docs" / "images" / "readme" / f"{kind}-{lang}-{theme}.svg"
                assert svg.is_file(), f"Missing README SVG: {svg}"
                svg_text = svg.read_text(encoding="utf-8")
                assert svg_text.startswith("<svg "), f"Invalid SVG root in {svg}"
                assert not _WINDOWS_DRIVE_PATH_RE.findall(svg_text)

    for panel in ("explore", "reviews", "erasure", "quotas", "slots-acl", "graph"):
        for theme in ("light", "dark"):
            png = SITE_DIR / "assets" / "console" / f"console-{panel}-{theme}.png"
            assert png.is_file(), f"Missing console screenshot: {png}"
            assert png.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n", f"Invalid PNG header: {png}"

    readme_zh = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    readme_en = (REPO_ROOT / "README_EN.md").read_text(encoding="utf-8")
    for readme_text in (readme_zh, readme_en):
        for expected in (
            "site/assets/memohub-architecture-dark.svg",
            "site/assets/memohub-architecture-light.svg",
            "site/assets/memohub-dataflow-dark.svg",
            "site/assets/memohub-dataflow-light.svg",
            "https://frank-zhu2000.github.io/memohub/",
            "INSTALL.md",
            "CONTRIBUTING.md",
            "site/assets/console/console-explore-light.png",
            "site/assets/console/console-explore-dark.png",
            "site/assets/console/console-erasure-light.png",
            "site/assets/console/console-erasure-dark.png",
        ):
            assert expected in readme_text, f"README missing expected link: {expected}"

    assert "README_EN.md" in readme_zh
    assert "README.md" in readme_en

    # Verify all relative markdown/HTML local file targets resolve inside the repository
    local_ref_re = re.compile(r"""(?:src|srcset|href)=["'](\.?/[^"'#?]+)["']|\]\((\./[^)#?]+)\)""")
    for doc_name, text in (("README.md", readme_zh), ("README_EN.md", readme_en)):
        for match in local_ref_re.finditer(text):
            rel = match.group(1) or match.group(2)
            assert rel is not None
            target = (REPO_ROOT / rel.lstrip("./")).resolve()
            assert target.exists(), f"Broken local asset/doc reference {rel!r} in {doc_name}"

    site_html = (SITE_DIR / "index.html").read_text(encoding="utf-8")
    site_js = (SITE_DIR / "app.js").read_text(encoding="utf-8")
    for token in (
        "console-tour",
        "eco-grid",
        'data-snippet="agent"',
        "assets/console/console-explore-light.png",
        "assets/console/console-quotas-dark.png",
    ):
        assert token in site_html or token in site_js, (
            f"site/ missing upgraded showcase token: {token}"
        )
