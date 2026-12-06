# Tasks: v12-m3-github-feishu-console-mcp

- [ ] 1. Implement pure-HTTP `GitHubSyncConnector` (`src/memohub/connectors/github_sync.py`) for Issues, PRs, and Docs with `env:<VAR>` auth, SSRF guard, SHA-256 incremental sync, and `:tombstone` deletion cascade.
- [ ] 2. Implement pure-HTTP `FeishuSyncConnector` (`src/memohub/connectors/feishu_sync.py`) for Drive/Wiki/Docx with `env:<APP_ID_VAR>`/`env:<APP_SECRET_VAR>` tenant token exchange, SSRF guard, SHA-256 incremental sync, and `:tombstone`.
- [ ] 3. Wire unified `memohub sync --provider github|feishu` CLI subcommand in `src/memohub/cli.py` and export public classes in `src/memohub/connectors/__init__.py`.
- [ ] 4. Add MCP tools #14 (`memory_read_attachment`) and #15 (`memory_connector_status`) in `src/memohub/mcp_server/server.py` and sync `packages/agent-plugin/` SKILL/README docs.
- [ ] 5. Add zero-build CSP/XSS-safe `panel-attachments` and `panel-connectors` to `src/memohub/console/static/{index.html,console.js,console.css}`.
- [ ] 6. Add comprehensive offline TDD tests (`tests/test_v12_github_feishu_connectors.py`, `tests/test_v12_console_and_mcp.py`), update MCP tool-count assertions, and pass AST thin-shell, Ruff, Pytest (`-W error`), and independent `/swarm` audit.
