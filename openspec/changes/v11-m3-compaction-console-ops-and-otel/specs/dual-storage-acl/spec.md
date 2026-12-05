## ADDED Requirements

### Requirement: Symmetric Scoped API Keys Table With PG16 FORCE RLS And 22-Table Zero-Residue Erasure
SQLite and PostgreSQL SHALL both apply `010_v11_scoped_keys.sql` adding `scoped_api_keys` with PostgreSQL `ENABLE ROW LEVEL SECURITY` and `FORCE ROW LEVEL SECURITY` (`22` total tenant-isolated RLS tables, `86` symmetric `StorageRepository` abstract methods). `preview_subject_erasure`, `cascade_erase_subject`, and `verify_subject_erasure_residue` SHALL cover `scoped_api_keys` rows created by the target subject so zero subject residue remains across all 22 tables.

#### Scenario: Cross-tenant scoped key lookup is blocked by PostgreSQL FORCE RLS
- **WHEN** tenant A creates a scoped API key in PostgreSQL under non-superuser `NOBYPASSRLS`
- **THEN** querying `scoped_api_keys` with `app.tenant_id` set to tenant B MUST return zero rows
- **AND** `cascade_erase_subject` for the creator MUST leave zero residue in `scoped_api_keys`.
