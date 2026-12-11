# Code Smell Detector Plugin

A language-agnostic, **read-only** Antigravity plugin for detecting software code smells based on the full [Refactoring.Guru Code Smells](https://refactoring.guru/refactoring/smells) taxonomy (all 23 smells across 5 categories + Other Smells), backed by a zero-dependency multi-language **LSP MCP server**.

## What's Included

- **Agent (`code-smell-detector`)**: Selectable as a main agent or delegatable as a subagent (`mainAgent: true`, `subagent: true`). Strictly read-only — it inspects code via LSP and reports prioritized findings with concrete Refactoring.Guru treatments without modifying files.
- **Skill (`code-smell-audit`)**: On-demand audit runbook and full 23-smell reference catalog (`skills/code-smell-audit/references/smells-catalog.md`).
- **MCP Server (`code-smell-detector_lsp`)**: A pure Python 3.9+ stdlib MCP bridge (`mcp/lsp_mcp_server.py`) that auto-detects languages in any workspace and spawns installed Language Server Protocol (LSP) servers on demand.

## Supported Languages (Out of the Box)

Configured in `mcp/lsp_servers.json` (auto-detected when the corresponding LSP binary is installed):

Dart, Python, TypeScript, JavaScript, Rust, Go, C, C++, Swift, Java, Kotlin, C#, Ruby, PHP, Lua, Zig, Elixir, Scala, Haskell, OCaml.

### Adding or Overriding Language Servers

Create `~/.gemini/config/lsp_servers.json` (global) or `<workspace>/.lsp_servers.json` (per-repo) using the same schema:

```json
{
  "languages": {
    "python": {
      "extensions": [".py", ".pyi"],
      "rootMarkers": ["pyproject.toml", "setup.py"],
      "servers": [
        ["basedpyright-langserver", "--stdio"],
        ["pyright-langserver", "--stdio"]
      ],
      "installHint": "pip install basedpyright"
    }
  }
}
```

## LSP Tools Exposed

| Tool | Purpose |
| --- | --- |
| `lsp_detect_environment` | Detect languages in a workspace and check installed LSP binaries |
| `lsp_file_metrics_scan` | Batch-scan a directory via `documentSymbol` to rank structural hotspots |
| `lsp_document_symbols` | Hierarchical symbol tree with line spans and method/field counts |
| `lsp_workspace_symbols` | Semantic symbol search across the workspace |
| `lsp_references` | Cross-file and in-file reference counts and usage sites |
| `lsp_definition` | Jump to definition, type definition, or concrete implementations |
| `lsp_hover` | Inferred type signatures and documentation |
| `lsp_call_hierarchy` | Incoming callers and outgoing callees |
| `lsp_type_hierarchy` | Supertypes and subtypes |
| `lsp_diagnostics` | Compiler/analyzer warnings, unused/unnecessary/deprecated tags |
