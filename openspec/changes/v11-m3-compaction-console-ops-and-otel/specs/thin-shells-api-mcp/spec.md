## ADDED Requirements

### Requirement: Thirteenth MCP Tool `memory_compact_context` And `/mcp/{space_id}` Path-Scoped Mounting
The thin MCP server shell (`src/memohub/mcp_server/server.py`) SHALL register `memory_compact_context` as its 13th tool forwarding exclusively over HTTP to `POST /v1/spaces/{space_id}/compact-context`, and its Streamable HTTP ASGI app SHALL accept `/mcp/{space_id}` path-scoped mounts that bind the request's default space and enforce Bearer or space-scoped API key authentication without violating thin-shell AST boundaries.

#### Scenario: MCP server exposes 13 tools including memory_compact_context and routes /mcp/{space_id}
- **WHEN** an MCP client connects via Streamable HTTP to `/mcp/team%3Aalpha` and calls `memory_compact_context` without an explicit `space_id`
- **THEN** the MCP thin shell MUST forward the request to `POST /v1/spaces/team%3Aalpha/compact-context`
- **AND** when a space-scoped Bearer token (`mh_sk_...`) for `team:alpha` is presented on `/mcp/team%3Abeta`, the request MUST be rejected with HTTP `403`.
