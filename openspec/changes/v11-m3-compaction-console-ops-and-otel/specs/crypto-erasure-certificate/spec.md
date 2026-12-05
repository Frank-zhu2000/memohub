## ADDED Requirements

### Requirement: Deletion Certificate Object-Storage Archiving And Verification
When `MEMOHUB_ENABLE_ARCHIVE=true`, `execute_erasure` SHALL bind a deterministic zero-PII `certificate_archive_uri` (`s3://{bucket}/{prefix}/certificates/{tenant_id}/{request_id}.json`) into the signed canonical certificate payload, upload the signed JSON envelope to object storage, and cross-verify the archived object during `POST /v1/erasure-requests/{request_id}:verify`.

#### Scenario: Signed deletion certificate is archived to S3 and tamper-checked on verify
- **WHEN** subject erasure executes with `MEMOHUB_ENABLE_ARCHIVE=true`
- **THEN** the returned `DeletionCertificate` MUST include `certificate_archive_uri` and the signed JSON object MUST exist in object storage with zero plaintext `subject_id`
- **AND** `POST /v1/erasure-requests/{request_id}:verify` MUST report `valid=true` and `archive_verified=true` when intact, and `valid=false`, `tampered=true`, `archive_verified=false` if the archived object is modified or deleted.
