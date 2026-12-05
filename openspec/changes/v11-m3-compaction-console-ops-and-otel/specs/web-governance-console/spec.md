## ADDED Requirements

### Requirement: Memory Edit, Revision Rollback, Batch Re-Extract, And Scoped Key Governance Ops
MemoHub REST API and `/console` SHALL support manual memory editing (`PATCH /v1/memories/{memory_id}`), revision rollback (`POST /v1/memories/{memory_id}:rollback`), batch `prompt_version` re-extraction (`POST /v1/spaces/{space_id}/re-extract` defaulting to `dry_run=true`), and space-scoped API key management strictly under 4-tier ACL, `WriteGuard`, `memory_revisions` audit, and CSP/zero-XSS thin-shell guarantees.

#### Scenario: Manual memory edit and rollback preserve WriteGuard, ACL, and immutable revisions
- **WHEN** an authorized user updates a memory via `PATCH /v1/memories/{memory_id}` and subsequently invokes `POST /v1/memories/{memory_id}:rollback`
- **THEN** the edit MUST sanitize PII/reject injection via `WriteGuard`, recompute embeddings, and append a `memory_revisions` entry with before/after snapshots
- **AND** rollback MUST restore the prior text and append a rollback revision without deleting audit history
- **AND** unauthorized callers attempting to edit or roll back another user's `private` memory MUST be rejected with HTTP `403`.

#### Scenario: Batch re-extract previews by default and re-extracts matching prompt_version sources
- **WHEN** a caller invokes `POST /v1/spaces/{space_id}/re-extract` with `from_prompt_version="v1"` and `dry_run=true`
- **THEN** it MUST return matched memory/source counts with zero DB mutations
- **AND** when invoked with `dry_run=false`, it MUST re-extract authorized linked L0 sources under the current `prompt_version`.
