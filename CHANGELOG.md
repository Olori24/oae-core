# Changelog

All notable user-facing, operational, and security changes are documented here. Update this file in the same pull request as the associated implementation and tests.

## Unreleased

### Added

- Governed MCP (Model Context Protocol) stdio server (`oae-mcp`) exposing repository analysis, bounded missions, worker authorization, and persisted evidence to AI tools such as Claude Desktop, as a thin authenticated client of the OAE API with no shell/filesystem/database access. See `docs/MCP.md` and `mcp-manifest.json`.
- Reproducible locked dependency installation, CI quality gates, and structured observability safeguards.

### Changed

- Generated applications now require `SECRET_KEY` to be supplied through the environment.
