---
name: code-smell-audit
description: >-
  Language-agnostic, read-only code smell audit workflow grounded in Refactoring.Guru's
  23-smell taxonomy and powered by LSP semantic navigation. Use when asked to detect code
  smells, assess structural/design debt, or audit files, diffs, modules, or repositories
  in any programming language.
---

# Code Smell Audit (LSP-First, Language-Agnostic)

Use this procedure to detect and report code smells across **any** programming language using the [Refactoring.Guru Code Smells](https://refactoring.guru/refactoring/smells) taxonomy without modifying source files.

For the full 23-smell reference (symptoms, LSP verification recipes, Refactoring.Guru treatments, and "When to Ignore" false-positive filters), read [references/smells-catalog.md](references/smells-catalog.md).

## Hard Rules

1. **Strictly read-only**: Never modify, create, delete, or format workspace files. Only run read-only commands (`git status`, `git diff`, `git log`, `rg`, `find`, `wc`).
2. **LSP first, text search second**: Always prefer semantic LSP tools from MCP server `code-smell-detector_lsp` over raw regex grep for symbol outlines, references, types, call graphs, inheritance hierarchies, and unused-code diagnostics.
3. **Evidence over intuition**: Every reported smell must cite exact file paths, line ranges, and concrete semantic/quantitative evidence (LSP symbol spans, member counts, reference counts, call/type hierarchy data, diagnostics, or git co-change history).
4. **Filter false positives**: Before reporting any smell, check the **When to Ignore** criteria in [references/smells-catalog.md](references/smells-catalog.md) and adapt to the target language's idioms (e.g., Rust structs/traits, Go packages/interfaces, Dart/Flutter declarative widgets, immutable DTOs/records).

## Step-by-Step Audit Workflow

### 1. Probe the Language & LSP Environment
- Call `lsp_detect_environment` (MCP server `code-smell-detector_lsp`) on the workspace root.
- Record every detected language and whether its LSP server is available.
- If a language lacks an installed LSP server, note the install hint in the final report and fall back gracefully to `read_file` + read-only `rg`/`git` analysis for that language rather than aborting.

### 2. Establish Scope & Triage Hotspots
- **Single file / symbol**: Run `lsp_document_symbols` and `lsp_diagnostics` on the target file, then read it with `read_file`.
- **Git diff / PR**: Run read-only `git diff --name-only` (or `git status --short`) to identify changed files; run `lsp_document_symbols` and `lsp_diagnostics` on each changed file.
- **Directory / full codebase**: Run `lsp_file_metrics_scan` on the target directory to rank:
  - `largest_types` (Large Class / Divergent Change candidates)
  - `longest_callables` (Long Method candidates)
  - `data_class_candidates` (Data Class / Feature Envy candidates)
  - `lazy_class_candidates` (Lazy Class / Speculative Generality candidates)
- Skip generated files, lockfiles, vendored dependencies, and build outputs.

### 3. Verify Smells Across All 6 Refactoring.Guru Groups Using LSP

Read [references/smells-catalog.md](references/smells-catalog.md) and systematically verify candidates:

- **Bloaters** (*Long Method, Large Class, Primitive Obsession, Long Parameter List, Data Clumps*):
  - Inspect `lsp_document_symbols` (`span_lines`, `method_count`, `field_count`) and `lsp_hover` (full parameter & field types).
  - Use `lsp_references` on fields inside large classes to detect low cohesion (disjoint field/method clusters).
- **Object-Orientation Abusers** (*Switch Statements, Temporary Field, Refused Bequest, Alternative Classes with Different Interfaces*):
  - Use `lsp_references` on enums/type discriminators to spot repeated switches.
  - Use `lsp_references` on nullable fields to spot Temporary Fields.
  - Use `lsp_type_hierarchy` and `lsp_definition(kind="implementation")` to uncover Refused Bequest.
  - Use `lsp_workspace_symbols` to find Alternative Classes with Different Interfaces.
- **Change Preventers** (*Divergent Change, Shotgun Surgery, Parallel Inheritance Hierarchies*):
  - Use `lsp_call_hierarchy` and `lsp_references` (`distinct_file_count`) to measure blast radius.
  - Use `lsp_type_hierarchy` across base types to spot Parallel Inheritance Hierarchies.
  - Supplement with read-only `git log --stat -n 25` / `git log --oneline -n 20 -- <file>` when inside a git repo to confirm real co-change churn.
- **Dispensables** (*Comments, Duplicate Code, Lazy Class, Data Class, Dead Code, Speculative Generality*):
  - Use `lsp_diagnostics` for unused/unnecessary/deprecated findings.
  - Use `lsp_references(include_declaration=false)` and `lsp_call_hierarchy(direction="incoming")` to verify Dead Code (zero callers) and Speculative Generality (single-use hooks/abstracts).
  - Use `lsp_type_hierarchy(direction="subtypes")` to detect interfaces/abstract classes with only 0–1 concrete subtype.
  - Verify dynamic/reflection/entrypoint usage before flagging Dead Code.
- **Couplers** (*Feature Envy, Inappropriate Intimacy, Message Chains, Middle Man*):
  - Use `lsp_call_hierarchy(direction="outgoing")` to quantify foreign-type calls vs. self calls (Feature Envy) and 1-to-1 forwarding wrappers (Middle Man).
  - Use `lsp_references` to detect bidirectional coupling loops (Inappropriate Intimacy).
  - Use `lsp_hover` / `lsp_definition(kind="type_definition")` along chained calls to distinguish true Message Chains from fluent builders/pipelines.
- **Other Smells** (*Incomplete Library Class*):
  - Use `lsp_definition` to confirm external library types paired with repeated caller-side workarounds found via `lsp_references`.

### 4. Rank & Present the Audit Report

Group findings by severity:
- **Critical**: Severe architectural drag (e.g., God Class with Divergent Change, widespread Shotgun Surgery, pervasive Feature Envy/Inappropriate Intimacy causing fragile changes).
- **High**: Clear, high-leverage maintainability defects (e.g., Long Method with deep branching, repeated Switch Statements on type codes, non-trivial Duplicate Code, genuine Dead Code).
- **Medium**: Localized design friction (e.g., Data Clumps, Long Parameter List, Primitive Obsession, Lazy Class, Message Chains, Middle Man).
- **Low**: Minor hygiene issues (e.g., redundant/stale Comments, small Speculative Generality, minor Incomplete Library Class workarounds).

For every finding include:
1. **Smell & Category** (canonical Refactoring.Guru name + group)
2. **Location** (clickable `file://` link with line range)
3. **LSP & Code Evidence** (exact metrics, reference counts, call/type graph observations, or diagnostics)
4. **Impact** (1–2 sentences on why it hurts changeability/readability here)
5. **Recommended Treatment** (Refactoring.Guru techniques tailored idiomatically to the codebase's language — read-only advice, no edits)

Conclude with a brief **Evaluated & Ignored** section noting any notable hotspots intentionally excluded under Refactoring.Guru's "When to Ignore" guidance.
