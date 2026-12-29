# dev-workflow-skill

A distilled, open-source engineering workflow skill for AI coding agents (Antigravity / Gemini / Codex), merging three practical workflows into one cohesive package:

1. **Core Engineering Guardrails** — Scope discipline, evidence-driven debugging, complexity control, business-focused code comments, clean Git delivery, and strict documentation/spreadsheet conventions.
2. **One-Shot Multi-CLI Worker Delegation** — Prioritizes **Codex CLI** by default, while also supporting **Claude Code**, **Pi Agent**, and **Kiro CLI** with explicit safety checks, diff verification, and rework cycles.
3. **OpenSpec + Persistent Session Orchestration** — Resumable sessions bound to `openspec/changes/<change-id>/` task nodes and tracked in SQLite (`scripts/orchestrator.py`, currently automated for Codex CLI and sharing a common contract across other worker CLIs).

## Repository Structure

```text
dev-workflow-skill/
├── SKILL.md                               # Main distilled workflow & routing entrypoint
├── agents/
│   └── openai.yaml                        # Skill interface metadata
├── references/
│   ├── doc-and-table-rules.md             # Tracking docs, handoff specs & spreadsheet rules
│   ├── issue-list-and-cross-client.md     # Issue scan tables, cross-client audits & releases
│   ├── debugging-and-code-quality.md      # Root-cause tracing, comments, verification & worktrees
│   ├── codex-prompt-contract.md           # Orchestrator -> Worker CLI JSON output contract
│   └── sqlite-schema.md                   # SQLite middleware tables & read-only views
└── scripts/
    ├── orchestrator.py                    # OpenSpec + Codex orchestration CLI
    └── test_orchestrator.py               # Unit tests
```

## Installation

### Antigravity / Gemini CLI
Copy or clone this repository into your skills directory:

```bash
git clone https://github.com/zhaozhixuan-code/dev-workflow-skill.git ~/.gemini/config/skills/dev-workflow-skill
```

On Windows PowerShell:

```powershell
git clone https://github.com/zhaozhixuan-code/dev-workflow-skill.git "$HOME\.gemini\config\skills\dev-workflow-skill"
```

### Configuration (Optional)
All environment-specific settings are configurable via environment variables or CLI flags:

| Variable | Description | Default |
| --- | --- | --- |
| `OPENSPEC_CODEX_DB` | SQLite middleware database path | `~/.gemini/codex-orchestrator/orchestrator.db` |
| `OPENSPEC_CODEX_MODEL` | Default model passed to Codex `-m` | Unset (uses Codex CLI's configured default) |

## Testing the Orchestrator Script

```bash
python scripts/test_orchestrator.py -v
```

Requires Python 3.10+ (standard library only, no third-party dependencies).

## Author

Created and distilled by **zhaozhixuan** ([zhaozhixuan-code](https://github.com/zhaozhixuan-code)).

## License

[MIT](./LICENSE)
