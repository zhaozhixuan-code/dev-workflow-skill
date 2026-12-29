---
name: dev-workflow-skill
description: >-
  Distilled engineering workflow combining strict development guardrails,
  evidence-driven debugging, documentation and spreadsheet rules, Git delivery,
  CLI worker delegation (priority: Codex CLI, also supports Claude Code, Pi
  Agent, Kiro CLI), and OpenSpec + SQLite persistent orchestration. Use for
  code investigation, feature implementation, bug fixes, code review, repro
  plans, tracking docs, issue lists, handoff specs, Git delivery, or dispatching
  coding tasks to external CLI agents. Do not use for unrelated casual Q&A or
  general writing.
---

# Dev Workflow Skill

Unified personal development workflow covering **rules & guardrails**, **documentation & quality standards**, and **two external CLI agent delegation modes** (one-shot worker & OpenSpec persistent orchestration). **Codex CLI is the highest-priority worker by default**, not the only option — **Claude Code**, **Pi Agent**, **Kiro CLI**, or another user-specified CLI agent can all be used interchangeably. Current user instructions always override defaults here; never carry old permissions into new requests.

## Core Guardrails

- **Understand first**: Read business context and actual code paths before analyzing or editing. For bug fixes, locate and verify the real cause — never present a plausible path as the root cause.
- **Distinguish request types**: Explanation, investigation, repro/test plan, workflow preference, tracking doc, issue scan, handoff spec, code change, review, and Git delivery have strict boundaries. Read-only/doc requests never authorize editing business code.
- **Restricted build & external side effects**:
  - **Do not run Maven by default** (`mvn`, `mvnw`, `mvn.cmd`, `mvnw.cmd`, directly or indirectly via scripts/IDEs) unless the user explicitly authorizes Maven for this task. Honor any additional repo-level (`AGENTS.md`) or user build/test bans.
  - Within allowed bounds, run only targeted tests/checks for the affected scope.
  - External side effects (real SMS, payments, production writes) require explicit authorization with confirmed target and count; never auto-retry on ambiguous timeouts.
- **No speculative environment blame**: Do not assume DB mismatch or online/local branch mismatch as root causes or ask the user to verify those unless explicitly requested. Analyze data origin, ownership, and logic from code first.
- **Protect existing work**: Check working tree/staging status before edits or Git operations. Never overwrite, revert, or clean unrelated user modifications or untracked files.
- **Do not re-ask known facts**: Use already provided APIs, responses, and rules. Ask only for missing info that actually changes the decision, explaining what branch it distinguishes.
- **Strict local-scope discipline**: When asked to edit only copy, a field name, or one specific spot, touch nothing else (no refactoring, deleting "unused" calls, validation, or exception branches). Report out-of-scope issues separately. Before finishing, inspect every diff hunk; revert only your own over-scoped edits if needed.

## Task-Scope Routing

| Request | Allowed Scope & Output |
| --- | --- |
| Explain / locate issue | Read-only trace and evidence analysis; state conclusions or exact evidence gaps |
| Repro / test plan | Preconditions, steps, expected result, verification method (no edits or runs) |
| Dev plan / tracking doc | Read code/docs, deliver Chinese tracking doc with front-loaded progress table (no code edits) |
| Issue scan / fix list | Module-by-module audit, single main table with status and plain-language reasons (no code edits) |
| Handoff refactor spec | Verify source, write only final change, request/response diffs, and caveats (no code edits) |
| Feature / bug fix | Understand constraints & call chain, implement minimal fix; bug fix requires verified root cause |
| Code review | Report locatable issues, trigger conditions, impact, and evidence (no unsolicited fixes) |
| Git delivery | Check current branch/remote/diff, stage and deliver only authorized changes |
| Update workflow rules | Update skill/rules only; stop prior code edits |

## Detailed Reference Index

Load only the reference needed for the current task:

- **Tracking docs, handoff specs, Excel & online tables**: [references/doc-and-table-rules.md](./references/doc-and-table-rules.md)
- **Issue lists, cross-client audits, date filters & releases**: [references/issue-list-and-cross-client.md](./references/issue-list-and-cross-client.md)
- **Debugging, complexity control, comments, verification & worktrees**: [references/debugging-and-code-quality.md](./references/debugging-and-code-quality.md)
- **OpenSpec -> Worker CLI prompt & JSON output contract**: [references/codex-prompt-contract.md](./references/codex-prompt-contract.md)
- **SQLite orchestration middleware schema & views**: [references/sqlite-schema.md](./references/sqlite-schema.md)

## Execution Modes

### Mode A: Direct Execution
Use for investigation, reviews, docs, small/targeted code edits, and Git delivery. Follow the guardrails above and the relevant reference file.

### Mode B: One-Shot CLI Worker Delegation (Multi-Agent)
Use when the user asks to delegate coding, batch edits, refactoring, or scripts to an external CLI coding agent as an autonomous worker.

- **Worker selection & priority** (unless the user explicitly names one):
  1. **Codex CLI** (`codex`) — highest priority / default when available and healthy.
  2. **Claude Code** (`claude`) — fallback or parallel alternative.
  3. **Pi Agent** (`pi`) — fallback or parallel alternative.
  4. **Kiro CLI** (`kiro-cli` / `kiro`) — fallback or parallel alternative.
  - Check local availability before dispatching; if the user specifies a worker or higher-priority worker is unavailable/quota-limited/fails to run, switch cleanly to the next available CLI and note which worker executed each subtask.
- **Role split**: The worker CLI executes implementation; the orchestrator (you) decomposes tasks, verifies `git diff` / files / allowed tests, and reports verified facts (never parrot worker self-reports unverified).
- **Invocation & safety rules**:
  - **Codex CLI (Windows stdin rule)**: Always close stdin, otherwise `codex exec` hangs at `Reading additional input from stdin...`:
    ```powershell
    cmd /c "codex exec --skip-git-repo-check ""<prompt>"" < NUL 2>&1"
    ```
    Default Codex sandbox may be `read-only`; add `--sandbox workspace-write` (or `-s workspace-write`) and `-C <workdir>` when file writes are needed. Avoid `danger-full-access`. For long prompts, redirect from a file (`cmd /c "codex exec - < prompt.txt"`). Use `--output-last-message <file>` or `--json` for inspection.
  - **Claude Code / Pi Agent / Kiro CLI**: Confirm the installed binary name and non-interactive/print/approval flags via `<cli> --help` in the current environment before dispatching (do not assume undocumented flags). Close stdin or feed the prompt from a file for long prompts, pin the target working directory, and use the least-permissive write/sandbox mode allowed for the task.
  - Pass repo rules (e.g., Maven ban, branch rules, scope limits) explicitly in every worker prompt.
  - Run long tasks asynchronously without buffering pipes (avoid `| Select-Object -Last`).
- **5-step loop**:
  1. Decompose into clear, verifiable subtasks (goal, file scope, acceptance, prohibitions).
  2. Select the worker (explicit user choice > priority order above) and dispatch (parallelize only non-conflicting tasks).
  3. Inspect actual diff, files, and allowed verification results yourself.
  4. Send targeted follow-up fixes to the same worker (or fall back to another available CLI if blocked/quota-limited) with a sensible retry cap; escalate honestly if still blocked.
  5. Deliver final summary: task breakdown, worker used per task, changes, verification, rework notes, and remaining risks.

### Mode C: OpenSpec + Persistent Session Orchestration
Use for multi-step changes that need persistent resumable sessions, OpenSpec task tracking (`openspec/changes/<change-id>/`), and SQLite audit logs.

Script: [scripts/orchestrator.py](./scripts/orchestrator.py)

> The bundled `scripts/orchestrator.py` currently automates the **Codex CLI** backend (highest-priority persistent runner). When delegating to **Claude Code**, **Pi Agent**, or **Kiro CLI**, reuse the same OpenSpec `proposal.md` / `design.md` / `tasks.md` layout and [prompt/JSON output contract](./references/codex-prompt-contract.md) via Mode B (or add a backend adapter if needed).

Configuration via environment variables (all optional):
- `OPENSPEC_CODEX_DB`: override SQLite path (default `~/.gemini/codex-orchestrator/orchestrator.db`)
- `OPENSPEC_CODEX_MODEL`: default model passed to Codex `-m` (if unset, Codex uses its own configured default; `--model` overrides per call)

Common commands (replace `<skill_dir>` with this skill's installed directory):

```powershell
# 1. Initialize OpenSpec change directory (proposal.md, design.md, tasks.md)
python "<skill_dir>\scripts\orchestrator.py" init-change `
  --change-id "<change-id>" `
  --title "<title>" `
  --goal "<one-line goal>"

# 2. Sync tasks.md nodes into SQLite
python "<skill_dir>\scripts\orchestrator.py" sync-tasks --change-id "<change-id>"

# 3. Start or automatically resume a persistent Codex thread
python "<skill_dir>\scripts\orchestrator.py" dispatch `
  --change-id "<change-id>" `
  --task-scope "1.1,1.2" `
  --purpose "<short purpose>" `
  --instruction "<directive including repo constraints such as no Maven>"

# 4. Record blocker resolution and resume the bound Codex thread
python "<skill_dir>\scripts\orchestrator.py" resolve-blocker `
  --change-id "<change-id>" `
  --task-scope "1.1,1.2" `
  --resolution "<decision>" `
  --dispatch

# 5. Query status, history, or console snapshot
python "<skill_dir>\scripts\orchestrator.py" status --change-id "<change-id>" --json
python "<skill_dir>\scripts\orchestrator.py" status --thread-id "<codex_thread_id>" --json
python "<skill_dir>\scripts\orchestrator.py" history --change-id "<change-id>" --json
python "<skill_dir>\scripts\orchestrator.py" console-snapshot --json
```

Notes:
- `orchestrator.py` automatically closes `stdin` (`DEVNULL`), handles UTF-8 streaming JSONL logs, persists `codex_thread_id` immediately on `thread.started`, auto-resumes bound threads, and checks off `tasks.md` when `completed_tasks` is reported (use `--no-auto-sync-tasks` to disable).
- Use `--worktree` when running parallel write tasks to isolate Git changes.
- Verify script changes with: `python "<skill_dir>\scripts\test_orchestrator.py" -v`

## Git Delivery & Communication

- **Git delivery**: Re-check current local branch, remote, diff, and staged files. Stage only task-related paths (split mixed files). Never push, merge, or run default builds/tests without authorization. Clearly report commit status, push status, sync state, and remaining local changes.
- **Communication**: Lead with conclusion, then key evidence and impact. Keep passing checks brief; expand details on failures, blockers, or diffs. Label unverified items as "待验证 / unverified" — never claim passing or deployed without evidence. Provide clickable file paths and relevant line numbers where available.
