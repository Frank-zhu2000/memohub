# DESIGN.md — MemoHub Enterprise Design System

> **Single Source of Truth** governing both MemoHub web surfaces:
> 1. **External Showcase (`site/`)** — GitHub Pages enterprise product homepage & interactive architecture portal.
> 2. **Governance Console (`src/memohub/console/`)** — FastAPI zero-build 4th Thin Shell (`/console` & `/console?embed=1`).
>
> Synthesizes the **`DESIGN.md` contract paradigm** (Stripe × Vercel precision enterprise infrastructure), **anti-slop design governance** (strict structural restraint, zero template clichés), and **compositor-first native CSS motion craft**.

---

## 1. Visual Theme & Brand Posture

MemoHub is **enterprise-grade governable memory infrastructure**. Its visual voice communicates **quiet luxury, institutional calm, and architectural restraint**—never loud jargon dumps or hobbyist dark-neon hype.

- **Core Editorial Rule — Let the Layout Explain**:
  - **Avoid unnecessary secondary labels, kickers, helper paragraphs, PR badges, raw endpoint pills, and jargon footnotes.**
  - Every section carries at most one crisp heading and lets generous whitespace (`96px–120px` section rhythm), sharp typographic contrast, and clean alignment convey hierarchy.
  - Speak in plain, confident product language; surface technical identifiers only inside interactive data tables, terminals, or inspectable payloads.
- **Aesthetic Anchor**: **Stripe × Vercel Quiet Precision Enterprise**.
  - **Light-First Default**: Pure silk-white canvas (`#ffffff`), whisper-soft alabaster bands (`#f8f8f9`), deep obsidian ink (`#09090b`), and ultra-light `1px` hairlines (`#ececef`).
  - **First-Class Dark Mode**: Pure neutral obsidian (`#09090b` → `#0e0e11` → `#141418`)—**never blue-tinted slate/navy**—paired with subtle `1px` hairlines (`#202026`) and calibrated contrast.
- **Primary Action & Accent Discipline**:
  - **Primary CTA**: Monochrome obsidian (`#09090b` in light / `#fafafa` in dark). High-authority, zero visual noise.
  - **Brand Focus / Interactive Accent**: Disciplined Enterprise Cobalt-Indigo (`#2563eb` light / `#60a5fa` dark; soft tint `rgba(37, 99, 235, 0.08)`). Reserved strictly for focus rings, active navigation indicators, selected tabs, and interactive anchor cues—never decorative backgrounds.
  - **Semantic Status Palette (Strict Separation)**:
    - Verified / Compliant (`ok`): `#047857` (light) / `#34d399` (dark)
    - Pending / Attention (`warn`): `#b45309` (light) / `#fbbf24` (dark)
    - Blocked / Destructive / Tampered (`danger`): `#be123c` (light) / `#fb7185` (dark)
    - Scoped / Info (`info`): `#1d4ed8` (light) / `#60a5fa` (dark)

---

## 2. Color & Surface Token Contract

Both `site/styles.css` and `src/memohub/console/static/console.css` MUST implement this exact semantic token layer under `[data-theme="light"]` (default) and `[data-theme="dark"]`:

| Role | Light Mode (`default`) | Dark Mode | Usage |
| :--- | :--- | :--- | :--- |
| `--bg` | `#ffffff` | `#09090b` | Primary page canvas |
| `--bg-subtle` | `#fafafa` | `#0f0f12` | Alternating bands, sidebar, console workspace canvas |
| `--surface` | `#ffffff` | `#111114` | Primary cards, preview panes, tables, dialogs |
| `--surface-muted` | `#f4f4f5` | `#18181b` | Input wells, code surfaces, table headers, recessed tracks |
| `--surface-hover` | `#f1f2f4` | `#1f1f24` | Subtle interactive row/button hover |
| `--border` | `#e4e4e7` | `#242429` | Primary 1px hairline structural rules & dividers |
| `--border-strong` | `#d4d4d8` | `#34343c` | Interactive input borders, emphasized frame edges |
| `--ink` | `#09090b` | `#f4f4f5` | Primary headings & data values |
| `--ink-secondary` | `#3f3f46` | `#b4b4bc` | Body copy & key descriptions |
| `--ink-muted` | `#71717a` | `#84848f` | Metadata labels, timestamps, subtle HTTP method notes |
| `--primary` | `#09090b` | `#f4f4f5` | Primary CTA background |
| `--primary-ink` | `#ffffff` | `#09090b` | Primary CTA foreground text |
| `--primary-hover` | `#27272a` | `#e4e4e7` | Primary CTA hover |
| `--accent` | `#2563eb` | `#60a5fa` | Active nav bar, focus ring, interactive link/tab highlight |
| `--accent-soft` | `rgba(37, 99, 235, 0.08)` | `rgba(96, 165, 250, 0.14)` | Selected tab tint, focus halo |
| `--code-bg` | `#0c0c0f` | `#060608` | Terminal / shell command canvas (always dark ink-safe) |
| `--code-ink` | `#e4e4e7` | `#e4e4e7` | Terminal text |

---

## 3. Typography & Self-Hosted Font Stack

Zero external font CDNs (`fonts.googleapis.com` is strictly prohibited). Both surfaces self-host identical SIL OFL-1.1 Latin variable subsets (~80 KB total):
- `inter-latin-var.woff2` (`Inter`, weights `400..700`, Latin subset — SIL OFL 1.1)
- `jetbrains-mono-latin-var.woff2` (`JetBrains Mono`, weights `400..800`, Latin subset — SIL OFL 1.1)
- CJK gracefully falls back to high-legibility native sans (`"PingFang SC"`, `"Hiragino Sans GB"`, `"Microsoft YaHei"`, `"Noto Sans CJK SC"`).

### Font Families & Numeric Precision
- `--font-sans`: `"Inter", -apple-system, BlinkMacSystemFont, "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif`
- `--font-mono`: `"JetBrains Mono", ui-monospace, SFMono-Regular, Menlo, Consolas, monospace`
- **Tabular Numerals**: Apply `font-variant-numeric: tabular-nums` to EVERY metric, latency value, token count, USD cost, quota meter, table numeric column, and benchmark score so figures align vertically without horizontal jitter.

### Type Scale & Hierarchy
- **Showcase Display H1**: `clamp(2.35rem, 4.2vw, 3.4rem)`, weight `600`, line-height `1.08`, letter-spacing `-0.035em`, `text-wrap: balance`.
- **Showcase Section H2**: `clamp(1.6rem, 2.5vw, 2.1rem)`, weight `600`, line-height `1.2`, letter-spacing `-0.028em`.
- **Console Page Title H2**: `18px`, weight `600`, letter-spacing `-0.02em`.
- **Card / Panel Title H3**: `14px` (console) / `16px` (showcase), weight `600`, letter-spacing `-0.015em`.
- **Body**: `15px–16px` (showcase, line-height `1.62`), `13px–14px` (console, line-height `1.5`).
- **Micro Labels / Section Eyebrows**: `11px–12px`, `--font-mono`, weight `500`, uppercase tracking `0.06em`, `--ink-muted` (plain text with subtle rule or single indicator dot—never pill stacks).

---

## 4. Layout Rhythm, Hairline Grids & Surface Hierarchy

- **1px Structural Grid Grammar (Vercel-inspired)**:
  - Use `1px solid var(--border)` grid lines, hairline section dividers, and shared-border architectural tables/matrices (`gap: 1px; background: var(--border)` inside a clean bordered container) instead of floating rounded boxes separated by wide empty gutters.
- **Controlled Radii**:
  - Compact controls (inputs, buttons, badges): `6px`
  - Standard panels / cards / tables: `8px`
  - Hero product frame / interactive stage: `10px` (never exaggerated `20px` bubbly consumer cards).
- **Elevation Restraint**:
  - Default resting cards use **0 shadow** (defined purely by `1px solid var(--border)` and subtle surface-step contrast).
  - Reserve soft hairline elevation (`0 1px 2px rgba(9, 9, 11, 0.04), 0 8px 24px -12px rgba(9, 9, 11, 0.08)`) exclusively for elevated interactive focal frames (Hero live preview frame, Console connection popover/drawer, floating modals).
- **Console Ergonomics (`/console`)**:
  - Top chrome is a compact `52px` bar showing Brand + **Connection Context Pill** (`tenant · space · roles · health dot`) + quick theme toggle.
  - The 8-field identity/auth inputs (`Bearer Token`, `X-Tenant-Id`, `X-User-Id`, `X-Agent-Id`, `X-Roles`, `Space ID`, `Subject ID`, `Ping /health`) live inside a **collapsible Context Drawer** directly below the header (toggled by the top pill, auto-hinted if `401` occurs)—preserving 100% of existing DOM IDs while removing Postman clutter from the primary workspace.
  - Left sidebar (`232px`) groups the 6 modules into 3 clear enterprise domains:
    1. **Data & Cognition** (`01 空间与检索`, `04 实体关系轻图`)
    2. **Policy & Access** (`02 团队审批队列`, `03 槽位与四档 ACL`)
    3. **Compliance & FinOps** (`05 被遗忘权与证书`, `06 配额与成本看板`)

---

## 5. Native CSS Motion Craft (`emilkowalski` Principles)

Zero JS animation libraries. Every transition runs on the browser compositor (`transform`, `opacity`, `border-color`, `background-color`, `color`):

- **Easing Curve**: `--ease-out: cubic-bezier(0.22, 1, 0.36, 1)` (snappy start, silent zero-bounce settle).
- **Durations**:
  - Micro-feedback (hover, focus, border, copy state): `140ms`
  - Structural state change (tab switch, drawer open, panel reveal): `200ms`
- **Tactile Press**: Buttons apply `transform: scale(0.985)` on `:active` (never bouncy `translateY(-4px)` hover lifts).
- **Reduced Motion**: Always include `@media (prefers-reduced-motion: reduce)` disabling transitions and animations cleanly.

---

## 6. Anti-Slop Audit Checklist (Hard Prohibitions)

Before any UI change is accepted, verify **zero violations**:

1. **NO Blue-Navy AI Dark Slop** (`#090b10` / `#0f172a` slate-blue dark canvases). Dark mode uses pure neutral charcoal/obsidian (`#09090b` / `#111114`).
2. **NO Hero Radial Glows / Ambient Blobs / Gradient Text** (no cyan/purple radial spotlights behind headlines or gradient-clipped `<h1>` spans).
3. **NO Eyebrow Pill Soup** (never stack multiple rounded badge pills above the main `<h1>`; use at most one quiet hairline status line with a single status dot).
4. **NO Uniform KPI Card Strips** (replace 6-box KPI card rows with a single architectural hairline metric ledger separated by 1px vertical rules).
5. **NO Card-in-Card Nesting** (avoid putting bordered boxes inside bordered boxes inside bordered boxes).
6. **NO Split Identity Between `site/` and `/console`** (exact same palette, fonts, radii, focus rings, and status semantics across both surfaces).
7. **NO Security / Thin-Shell Regression**:
   - Zero external URLs/CDNs (`https?://` forbidden in `/console` static assets; `cdn.`/`fonts.googleapis.com`/`unpkg.com` forbidden in `site/`).
   - Zero unsafe DOM sinks (`innerHTML`, `outerHTML`, `insertAdjacentHTML`, `document.write`, `eval`, `new Function`).
   - `/console` strictly uses `sessionStorage` only (no `localStorage`), strict CSP, and stdlib+FastAPI-only router imports.
