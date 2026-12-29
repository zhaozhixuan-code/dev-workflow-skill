#!/usr/bin/env python3
"""OpenSpec + Codex orchestrator middleware for Antigravity.

Maintains:
1. OpenSpec change directories (`openspec/changes/<change-id>/`) as task node records.
2. SQLite middleware (`orchestrator.db`) storing change/task -> Codex thread bindings,
   dispatch logs, coordination events, and read-only views for Codex console plugins.
3. Non-interactive `codex exec` / `codex exec resume` invocation with closed stdin,
   JSONL event streaming, structured result parsing, and automatic task sync.
"""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import sys
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Iterator

DEFAULT_MODEL = os.environ.get("OPENSPEC_CODEX_MODEL", "").strip()
DEFAULT_SANDBOX = "workspace-write"
DEFAULT_APPROVAL = "never"
DEFAULT_TIMEOUT_SEC = 600

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_root TEXT NOT NULL,
    change_id TEXT NOT NULL,
    title TEXT NOT NULL,
    goal TEXT NOT NULL DEFAULT '',
    openspec_dir TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_root, change_id)
);

CREATE TABLE IF NOT EXISTS task_nodes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_root TEXT NOT NULL,
    change_id TEXT NOT NULL,
    task_key TEXT NOT NULL,
    section TEXT NOT NULL DEFAULT '',
    title TEXT NOT NULL,
    checked INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pending',
    assigned_thread_id TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(project_root, change_id, task_key)
);

CREATE TABLE IF NOT EXISTS codex_bindings (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project_root TEXT NOT NULL,
    change_id TEXT NOT NULL,
    task_scope TEXT NOT NULL DEFAULT '*',
    codex_thread_id TEXT UNIQUE,
    purpose TEXT NOT NULL,
    role TEXT NOT NULL DEFAULT 'executor',
    model TEXT NOT NULL DEFAULT '',
    sandbox_mode TEXT NOT NULL DEFAULT 'workspace-write',
    approval_policy TEXT NOT NULL DEFAULT 'never',
    worktree_enabled INTEGER NOT NULL DEFAULT 0,
    worktree_path TEXT,
    status TEXT NOT NULL DEFAULT 'pending',
    last_summary TEXT DEFAULT '',
    last_exit_code INTEGER,
    total_runs INTEGER NOT NULL DEFAULT 0,
    total_input_tokens INTEGER NOT NULL DEFAULT 0,
    total_output_tokens INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL DEFAULT 'antigravity',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(project_root, change_id, task_scope)
);

CREATE TABLE IF NOT EXISTS dispatch_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    binding_id INTEGER NOT NULL,
    project_root TEXT NOT NULL,
    change_id TEXT NOT NULL,
    task_scope TEXT NOT NULL,
    codex_thread_id TEXT,
    run_mode TEXT NOT NULL,
    turn_index INTEGER NOT NULL,
    instruction TEXT NOT NULL,
    prompt_sent TEXT NOT NULL,
    codex_status TEXT NOT NULL DEFAULT 'running',
    codex_reply TEXT DEFAULT '',
    structured_result_json TEXT,
    blocker_reason TEXT,
    changed_files_json TEXT,
    exit_code INTEGER,
    input_tokens INTEGER DEFAULT 0,
    cached_input_tokens INTEGER DEFAULT 0,
    output_tokens INTEGER DEFAULT 0,
    reasoning_output_tokens INTEGER DEFAULT 0,
    duration_ms INTEGER DEFAULT 0,
    raw_log_path TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    FOREIGN KEY(binding_id) REFERENCES codex_bindings(id) ON DELETE CASCADE
);

CREATE TABLE IF NOT EXISTS coordination_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    binding_id INTEGER,
    run_id INTEGER,
    project_root TEXT NOT NULL,
    change_id TEXT NOT NULL,
    codex_thread_id TEXT,
    sender TEXT NOT NULL,
    event_type TEXT NOT NULL,
    summary TEXT NOT NULL,
    payload_json TEXT,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bindings_thread ON codex_bindings(codex_thread_id);
CREATE INDEX IF NOT EXISTS idx_bindings_change ON codex_bindings(project_root, change_id);
CREATE INDEX IF NOT EXISTS idx_runs_binding ON dispatch_runs(binding_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_events_change ON coordination_events(project_root, change_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_tasks_change ON task_nodes(project_root, change_id, id);

DROP VIEW IF EXISTS v_console_bindings;
CREATE VIEW v_console_bindings AS
SELECT
    b.id AS binding_id,
    b.project_root,
    b.change_id,
    c.title AS change_title,
    c.goal AS change_goal,
    c.status AS change_status,
    c.openspec_dir,
    b.task_scope,
    b.codex_thread_id,
    b.purpose,
    b.role,
    b.model,
    b.sandbox_mode,
    b.worktree_enabled,
    b.worktree_path,
    b.status AS binding_status,
    b.last_summary,
    b.last_exit_code,
    b.total_runs,
    b.total_input_tokens,
    b.total_output_tokens,
    COALESCE(t.total_tasks, 0) AS total_tasks,
    COALESCE(t.done_tasks, 0) AS done_tasks,
    COALESCE(t.blocked_tasks, 0) AS blocked_tasks,
    b.created_at,
    b.updated_at
FROM codex_bindings b
LEFT JOIN changes c
    ON c.project_root = b.project_root AND c.change_id = b.change_id
LEFT JOIN (
    SELECT
        project_root,
        change_id,
        COUNT(*) AS total_tasks,
        SUM(CASE WHEN checked = 1 THEN 1 ELSE 0 END) AS done_tasks,
        SUM(CASE WHEN status = 'blocked' THEN 1 ELSE 0 END) AS blocked_tasks
    FROM task_nodes
    GROUP BY project_root, change_id
) t
    ON t.project_root = b.project_root AND t.change_id = b.change_id
ORDER BY b.updated_at DESC, b.id DESC;

DROP VIEW IF EXISTS v_active_blockers;
CREATE VIEW v_active_blockers AS
SELECT
    b.id AS binding_id,
    b.project_root,
    b.change_id,
    b.task_scope,
    b.codex_thread_id,
    b.purpose,
    b.status AS binding_status,
    b.last_summary,
    r.id AS last_run_id,
    r.blocker_reason,
    r.finished_at AS blocked_at
FROM codex_bindings b
LEFT JOIN dispatch_runs r
    ON r.id = (
        SELECT dr.id FROM dispatch_runs dr
        WHERE dr.binding_id = b.id
        ORDER BY dr.id DESC LIMIT 1
    )
WHERE b.status IN ('blocked', 'waiting_coordination', 'failed')
ORDER BY b.updated_at DESC;

DROP VIEW IF EXISTS v_recent_messages;
CREATE VIEW v_recent_messages AS
SELECT
    e.id AS event_id,
    e.project_root,
    e.change_id,
    e.codex_thread_id,
    b.task_scope,
    b.purpose,
    e.sender,
    e.event_type,
    e.summary,
    e.payload_json,
    e.created_at
FROM coordination_events e
LEFT JOIN codex_bindings b ON b.id = e.binding_id
ORDER BY e.id DESC;
"""

TASK_LINE_RE = re.compile(r"^(\s*-\s+\[)([ xX])(\]\s+)(.+?)\s*$")
TASK_KEY_RE = re.compile(r"^(?:\[)?([A-Za-z]?\d+(?:\.\d+)*)(?:\])?(?:[:：.\-\s]+)(.+)$")
HEADING_RE = re.compile(r"^\s{0,3}#{1,6}\s+(.+?)\s*$")
FENCED_JSON_RE = re.compile(r"```json\s*(\{.*?\})\s*```", re.DOTALL | re.IGNORECASE)


def utc_now() -> str:
    """Return current UTC ISO-8601 timestamp with second precision."""
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def default_db_path() -> Path:
    """Resolve the default SQLite DB path for global orchestrator state."""
    env_db = os.environ.get("OPENSPEC_CODEX_DB", "").strip()
    if env_db:
        return Path(env_db).expanduser().resolve()
    return Path.home() / ".gemini" / "codex-orchestrator" / "orchestrator.db"


def normalize_path(path_str: str | Path) -> str:
    """Normalize filesystem paths to forward-slash strings for consistent DB keys."""
    resolved = Path(path_str).expanduser().resolve()
    return resolved.as_posix().rstrip("/")


def detect_project_root(explicit_root: str | None = None) -> str:
    """Resolve project root via explicit argument or `git rev-parse --show-toplevel`."""
    if explicit_root:
        return normalize_path(explicit_root)
    proc = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode == 0 and proc.stdout.strip():
        return normalize_path(proc.stdout.strip())
    return normalize_path(os.getcwd())


def find_codex_binary(explicit_bin: str | None = None) -> str:
    """Locate codex executable reliably on Windows or POSIX."""
    candidates: list[str] = []
    if explicit_bin:
        candidates.append(explicit_bin)
    env_bin = os.environ.get("CODEX_APP_RUNTIME_CLI_PATH", "").strip()
    if env_bin:
        candidates.append(env_bin)
    which_bin = shutil.which("codex")
    if which_bin:
        candidates.append(which_bin)
    local_app = Path.home() / "AppData" / "Local" / "OpenAI" / "Codex" / "bin"
    if local_app.exists():
        for exe in sorted(local_app.glob("*/codex.exe"), reverse=True):
            candidates.append(str(exe))
    for item in candidates:
        if item and Path(item).exists():
            return str(Path(item))
    raise FileNotFoundError(
        "Unable to locate codex executable. Pass --codex-bin or set CODEX_APP_RUNTIME_CLI_PATH."
    )


@contextmanager
def open_db(db_path: Path) -> Iterator[sqlite3.Connection]:
    """Open SQLite connection with WAL mode, ensure schema exists, and always close."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(str(db_path), timeout=10.0)
    try:
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL;")
        con.execute("PRAGMA busy_timeout=5000;")
        con.executescript(SCHEMA_SQL)
        con.commit()
        yield con
    finally:
        con.close()


def log_event(
    con: sqlite3.Connection,
    *,
    project_root: str,
    change_id: str,
    sender: str,
    event_type: str,
    summary: str,
    binding_id: int | None = None,
    run_id: int | None = None,
    codex_thread_id: str | None = None,
    payload: dict[str, Any] | None = None,
) -> None:
    """Append an event row to coordination_events."""
    con.execute(
        """
        INSERT INTO coordination_events (
            binding_id, run_id, project_root, change_id, codex_thread_id,
            sender, event_type, summary, payload_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            binding_id,
            run_id,
            project_root,
            change_id,
            codex_thread_id,
            sender,
            event_type,
            summary,
            json.dumps(payload, ensure_ascii=False) if payload is not None else None,
            utc_now(),
        ),
    )


def parse_tasks_markdown(tasks_text: str) -> list[dict[str, Any]]:
    """Extract task items from OpenSpec tasks.md content."""
    section = ""
    items: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    auto_idx = 1
    for raw_line in tasks_text.splitlines():
        h_match = HEADING_RE.match(raw_line)
        if h_match:
            section = h_match.group(1).strip()
            continue
        t_match = TASK_LINE_RE.match(raw_line)
        if not t_match:
            continue
        checked = t_match.group(2).lower() == "x"
        body = t_match.group(4).strip()
        k_match = TASK_KEY_RE.match(body)
        if k_match:
            key = k_match.group(1).strip()
            title = k_match.group(2).strip()
        else:
            key = f"T{auto_idx}"
            title = body
            auto_idx += 1
        while key in seen_keys:
            key = f"{key}_{auto_idx}"
            auto_idx += 1
        seen_keys.add(key)
        items.append(
            {
                "task_key": key,
                "section": section,
                "title": title,
                "checked": 1 if checked else 0,
            }
        )
    return items


def update_tasks_markdown(
    tasks_file: Path,
    *,
    mark_done: set[str] | None = None,
    mark_pending: set[str] | None = None,
) -> list[str]:
    """Toggle checkbox states in tasks.md for specified task keys; returns changed keys."""
    if not tasks_file.exists():
        return []
    mark_done = {k.strip() for k in (mark_done or set()) if k.strip()}
    mark_pending = {k.strip() for k in (mark_pending or set()) if k.strip()}
    if not mark_done and not mark_pending:
        return []

    lines = tasks_file.read_text(encoding="utf-8").splitlines(keepends=True)
    changed_keys: list[str] = []
    auto_idx = 1
    new_lines: list[str] = []
    for line in lines:
        stripped = line.rstrip("\r\n")
        eol = line[len(stripped) :]
        t_match = TASK_LINE_RE.match(stripped)
        if not t_match:
            new_lines.append(line)
            continue
        prefix, mark_char, mid, body = t_match.groups()
        k_match = TASK_KEY_RE.match(body.strip())
        if k_match:
            key = k_match.group(1).strip()
        else:
            key = f"T{auto_idx}"
            auto_idx += 1

        target_mark = mark_char
        if "*" in mark_done or key in mark_done:
            target_mark = "x"
        elif "*" in mark_pending or key in mark_pending:
            target_mark = " "

        if target_mark.lower() != mark_char.lower():
            changed_keys.append(key)
        new_lines.append(f"{prefix}{target_mark}{mid}{body}{eol}")

    if changed_keys:
        tasks_file.write_text("".join(new_lines), encoding="utf-8")
    return changed_keys


def sync_change_tasks(
    con: sqlite3.Connection,
    *,
    project_root: str,
    change_id: str,
    openspec_dir: Path,
    assigned_thread_id: str | None = None,
    task_scope: str = "*",
) -> list[dict[str, Any]]:
    """Parse tasks.md and upsert task_nodes in SQLite."""
    tasks_file = openspec_dir / "tasks.md"
    if not tasks_file.exists():
        return []
    parsed = parse_tasks_markdown(tasks_file.read_text(encoding="utf-8"))
    now = utc_now()
    scope_keys = {k.strip() for k in task_scope.split(",") if k.strip()} if task_scope != "*" else None

    for item in parsed:
        existing = con.execute(
            "SELECT status, assigned_thread_id FROM task_nodes WHERE project_root=? AND change_id=? AND task_key=?",
            (project_root, change_id, item["task_key"]),
        ).fetchone()
        if item["checked"]:
            status = "done"
        elif existing and existing["status"] in ("in_progress", "blocked", "skipped"):
            status = existing["status"]
        else:
            status = "pending"

        thread_id = existing["assigned_thread_id"] if existing else None
        if assigned_thread_id and (scope_keys is None or item["task_key"] in scope_keys):
            thread_id = assigned_thread_id

        con.execute(
            """
            INSERT INTO task_nodes (
                project_root, change_id, task_key, section, title,
                checked, status, assigned_thread_id, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(project_root, change_id, task_key) DO UPDATE SET
                section=excluded.section,
                title=excluded.title,
                checked=excluded.checked,
                status=excluded.status,
                assigned_thread_id=COALESCE(excluded.assigned_thread_id, task_nodes.assigned_thread_id),
                updated_at=excluded.updated_at
            """,
            (
                project_root,
                change_id,
                item["task_key"],
                item["section"],
                item["title"],
                item["checked"],
                status,
                thread_id,
                now,
            ),
        )
    return parsed


def ensure_change_row(
    con: sqlite3.Connection,
    *,
    project_root: str,
    change_id: str,
    openspec_dir: Path,
    title: str | None = None,
    goal: str | None = None,
    status: str | None = None,
) -> sqlite3.Row:
    """Ensure a row exists in `changes` table."""
    row = con.execute(
        "SELECT * FROM changes WHERE project_root=? AND change_id=?",
        (project_root, change_id),
    ).fetchone()
    now = utc_now()
    if row is None:
        con.execute(
            """
            INSERT INTO changes (
                project_root, change_id, title, goal, openspec_dir, status, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                project_root,
                change_id,
                title or change_id,
                goal or "",
                normalize_path(openspec_dir),
                status or "active",
                now,
                now,
            ),
        )
    else:
        con.execute(
            """
            UPDATE changes SET
                title=COALESCE(?, title),
                goal=CASE WHEN ? IS NOT NULL AND ? != '' THEN ? ELSE goal END,
                openspec_dir=?,
                status=COALESCE(?, status),
                updated_at=?
            WHERE id=?
            """,
            (title, goal, goal, goal, normalize_path(openspec_dir), status, now, row["id"]),
        )
    return con.execute(
        "SELECT * FROM changes WHERE project_root=? AND change_id=?",
        (project_root, change_id),
    ).fetchone()


def build_codex_prompt(
    *,
    change_id: str,
    task_scope: str,
    purpose: str,
    openspec_dir: Path,
    instruction: str,
    is_resume: bool,
) -> str:
    """Wrap Antigravity's directive into a clear orchestration contract for Codex."""
    scope_desc = "all tasks in this OpenSpec change" if task_scope == "*" else f"tasks [{task_scope}]"
    turn_type = "FOLLOW-UP / COORDINATION DIRECTIVE" if is_resume else "INITIAL EXECUTION ASSIGNMENT"
    proposal_path = normalize_path(openspec_dir / "proposal.md")
    design_path = normalize_path(openspec_dir / "design.md")
    tasks_path = normalize_path(openspec_dir / "tasks.md")

    return (
        f"[ANTIGRAVITY ORCHESTRATOR -> CODEX EXECUTOR | {turn_type}]\n"
        f"Change ID: {change_id}\n"
        f"Assigned Scope: {scope_desc}\n"
        f"Binding Purpose: {purpose}\n\n"
        "Operating Rules:\n"
        "1. Antigravity (Gemini) is the sole orchestrator and owns architecture decisions, "
        "task scheduling, blocker resolution, and acceptance.\n"
        "2. You (Codex) are the implementation executor. Handle implementation and Codex-internal "
        "write-conflict scheduling only. Do NOT ask Antigravity to review your code or take over orchestration.\n"
        "3. Read the relevant OpenSpec files and repository rules (such as AGENTS.md) before editing:\n"
        f"   - proposal: {proposal_path}\n"
        f"   - design:   {design_path}\n"
        f"   - tasks:    {tasks_path}\n"
        "4. Stay strictly within your assigned scope. If you hit missing requirements, conflicting specs, "
        "unauthorized commands/environments, or cross-scope dependencies, STOP and report status=\"BLOCKED\" "
        "so Antigravity can coordinate.\n\n"
        "Directive for This Turn:\n"
        f"{instruction.strip()}\n\n"
        "Required Final Output Contract:\n"
        "At the very end of your response, include ONE fenced ```json block matching this schema:\n"
        "```json\n"
        "{\n"
        '  "status": "DONE | BLOCKED | PARTIAL",\n'
        '  "summary": "Concise summary of outcome or blocker",\n'
        '  "completed_tasks": ["1.1"],\n'
        '  "blocked_tasks": [],\n'
        '  "blocker": null,\n'
        '  "changed_files": ["relative/path"],\n'
        '  "verification": "Checks/commands actually run and observed results, or why not run"\n'
        "}\n"
        "```\n"
    )


def parse_structured_reply(reply_text: str, exit_code: int) -> dict[str, Any]:
    """Parse Codex's structured JSON block with graceful fallback."""
    matches = FENCED_JSON_RE.findall(reply_text or "")
    parsed: dict[str, Any] | None = None
    for raw in reversed(matches):
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict) and "status" in obj:
                parsed = obj
                break
        except json.JSONDecodeError:
            continue

    if parsed is None and reply_text:
        stripped = reply_text.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                obj = json.loads(stripped)
                if isinstance(obj, dict) and "status" in obj:
                    parsed = obj
            except json.JSONDecodeError:
                pass

    if parsed is not None:
        raw_status = str(parsed.get("status", "")).strip().upper()
        if raw_status not in {"DONE", "BLOCKED", "PARTIAL"}:
            raw_status = "PARTIAL" if exit_code == 0 else "ERROR"
        return {
            "status": raw_status,
            "summary": str(parsed.get("summary") or "").strip(),
            "completed_tasks": [str(x).strip() for x in (parsed.get("completed_tasks") or []) if str(x).strip()],
            "blocked_tasks": [str(x).strip() for x in (parsed.get("blocked_tasks") or []) if str(x).strip()],
            "blocker": parsed.get("blocker"),
            "changed_files": [str(x).strip() for x in (parsed.get("changed_files") or []) if str(x).strip()],
            "verification": str(parsed.get("verification") or "").strip(),
            "raw_parsed": parsed,
        }

    if exit_code != 0:
        return {
            "status": "ERROR",
            "summary": f"Codex exited with code {exit_code} without structured JSON status.",
            "completed_tasks": [],
            "blocked_tasks": [],
            "blocker": f"Process exit code {exit_code}",
            "changed_files": [],
            "verification": "",
            "raw_parsed": None,
        }

    first_line = (reply_text or "").strip().splitlines()[0] if (reply_text or "").strip() else "Completed."
    return {
        "status": "DONE",
        "summary": first_line[:300],
        "completed_tasks": [],
        "blocked_tasks": [],
        "blocker": None,
        "changed_files": [],
        "verification": "",
        "raw_parsed": None,
    }


def execute_codex_cli(
    *,
    codex_bin: str,
    project_root: str,
    model: str,
    sandbox_mode: str,
    approval_policy: str,
    prompt: str,
    resume_thread_id: str | None,
    worktree: bool,
    ephemeral: bool,
    timeout_sec: int,
    raw_log_path: Path,
    on_thread_started: Any = None,
) -> dict[str, Any]:
    """Run codex exec / exec resume with DEVNULL stdin and parse JSONL events."""
    raw_log_path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(delete=False, suffix=".txt") as tmp:
        last_msg_path = Path(tmp.name)

    if resume_thread_id:
        cmd = [
            codex_bin,
            "-a",
            approval_policy,
            "exec",
            "resume",
            resume_thread_id,
        ]
        if model:
            cmd.extend(["-m", model])
        cmd.extend([
            "-c",
            f'sandbox_mode="{sandbox_mode}"',
            "--json",
            "-o",
            str(last_msg_path),
        ])
        if worktree:
            cmd.append("--worktree")
        if ephemeral:
            cmd.append("--ephemeral")
        cmd.append(prompt)
    else:
        cmd = [
            codex_bin,
            "-a",
            approval_policy,
            "exec",
        ]
        if model:
            cmd.extend(["-m", model])
        cmd.extend([
            "-s",
            sandbox_mode,
            "-C",
            project_root,
            "--json",
            "-o",
            str(last_msg_path),
        ])
        if worktree:
            cmd.append("--worktree")
        if ephemeral:
            cmd.append("--ephemeral")
        cmd.append(prompt)

    started_mono = time.monotonic()
    thread_id = resume_thread_id
    agent_messages: list[str] = []
    usage: dict[str, int] = {
        "input_tokens": 0,
        "cached_input_tokens": 0,
        "output_tokens": 0,
        "reasoning_output_tokens": 0,
    }
    raw_lines: list[str] = []
    timed_out = False

    env = os.environ.copy()
    env["PYTHONIOENCODING"] = "utf-8"

    proc = subprocess.Popen(
        cmd,
        cwd=project_root,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
    )

    def _reader() -> None:
        nonlocal thread_id
        assert proc.stdout is not None
        for line in proc.stdout:
            raw_lines.append(line)
            s = line.strip()
            if not s.startswith("{"):
                continue
            try:
                evt = json.loads(s)
            except json.JSONDecodeError:
                continue
            etype = evt.get("type")
            if etype == "thread.started" and evt.get("thread_id"):
                thread_id = str(evt["thread_id"])
                if on_thread_started:
                    on_thread_started(thread_id)
            elif etype == "item.completed":
                item = evt.get("item") or {}
                if item.get("type") == "agent_message" and item.get("text"):
                    agent_messages.append(str(item["text"]))
            elif etype == "turn.completed":
                u = evt.get("usage") or {}
                for k in usage:
                    if isinstance(u.get(k), int):
                        usage[k] = u[k]

    reader_thread = threading.Thread(target=_reader, daemon=True)
    reader_thread.start()

    try:
        exit_code = proc.wait(timeout=timeout_sec)
    except subprocess.TimeoutExpired:
        timed_out = True
        proc.kill()
        exit_code = -1

    reader_thread.join(timeout=5.0)
    duration_ms = int((time.monotonic() - started_mono) * 1000)

    raw_log_path.write_text("".join(raw_lines), encoding="utf-8")

    last_msg_text = ""
    if last_msg_path.exists():
        last_msg_text = last_msg_path.read_text(encoding="utf-8", errors="replace").strip()
        try:
            last_msg_path.unlink()
        except OSError:
            pass

    reply_text = last_msg_text or ("\n\n".join(agent_messages).strip())
    if timed_out and not reply_text:
        reply_text = f"Codex timed out after {timeout_sec}s."

    return {
        "thread_id": thread_id,
        "exit_code": exit_code,
        "timed_out": timed_out,
        "reply_text": reply_text,
        "usage": usage,
        "duration_ms": duration_ms,
        "raw_log_path": normalize_path(raw_log_path),
    }


def cmd_init_db(args: argparse.Namespace) -> dict[str, Any]:
    db_path = Path(args.db).expanduser().resolve() if args.db else default_db_path()
    with open_db(db_path) as con:
        tables = [
            r[0]
            for r in con.execute(
                "SELECT name FROM sqlite_master WHERE type IN ('table','view') ORDER BY type, name"
            ).fetchall()
        ]
    return {"ok": True, "db_path": normalize_path(db_path), "objects": tables}


def cmd_init_change(args: argparse.Namespace) -> dict[str, Any]:
    db_path = Path(args.db).expanduser().resolve() if args.db else default_db_path()
    project_root = detect_project_root(args.project_root)
    openspec_dir = Path(project_root) / "openspec" / "changes" / args.change_id
    (openspec_dir / "specs").mkdir(parents=True, exist_ok=True)

    proposal_file = openspec_dir / "proposal.md"
    design_file = openspec_dir / "design.md"
    tasks_file = openspec_dir / "tasks.md"

    title = args.title or args.change_id
    goal = args.goal or ""

    if args.force or not proposal_file.exists():
        proposal_file.write_text(
            f"# Proposal: {title}\n\n"
            f"- Change ID: `{args.change_id}`\n"
            f"- Orchestrator: Antigravity (Gemini)\n"
            f"- Executor: Codex ({DEFAULT_MODEL or 'configured default'})\n\n"
            f"## Goal\n{goal or 'TODO: 补充变更目标与业务背景。'}\n\n"
            "## Scope & Constraints\n- TODO: 明确修改边界与不允许触碰的模块/命令。\n",
            encoding="utf-8",
        )
    if args.force or not design_file.exists():
        design_file.write_text(
            f"# Design: {title}\n\n"
            "## Architecture & Affected Modules\n- TODO: 列出受影响模块、接口契约与数据流。\n\n"
            "## Risks & Verification Plan\n- TODO: 列出风险点与允许执行的定向验证方式。\n",
            encoding="utf-8",
        )
    if args.force or not tasks_file.exists():
        tasks_file.write_text(
            f"# Tasks: {title}\n\n"
            "## 1. Implementation\n"
            "- [ ] 1.1 TODO: 拆解具体可执行任务节点\n",
            encoding="utf-8",
        )

    with open_db(db_path) as con:
        change_row = ensure_change_row(
            con,
            project_root=project_root,
            change_id=args.change_id,
            openspec_dir=openspec_dir,
            title=title,
            goal=goal,
            status="active",
        )
        tasks = sync_change_tasks(
            con,
            project_root=project_root,
            change_id=args.change_id,
            openspec_dir=openspec_dir,
        )
        log_event(
            con,
            project_root=project_root,
            change_id=args.change_id,
            sender="antigravity",
            event_type="change_created",
            summary=f"Initialized OpenSpec change '{args.change_id}' ({len(tasks)} task nodes).",
            payload={"openspec_dir": normalize_path(openspec_dir), "title": title},
        )
        con.commit()

    return {
        "ok": True,
        "project_root": project_root,
        "change_id": args.change_id,
        "openspec_dir": normalize_path(openspec_dir),
        "db_path": normalize_path(db_path),
        "change_status": change_row["status"],
        "tasks_count": len(tasks),
    }


def cmd_sync_tasks(args: argparse.Namespace) -> dict[str, Any]:
    db_path = Path(args.db).expanduser().resolve() if args.db else default_db_path()
    project_root = detect_project_root(args.project_root)
    openspec_dir = Path(project_root) / "openspec" / "changes" / args.change_id
    tasks_file = openspec_dir / "tasks.md"
    if not tasks_file.exists():
        raise FileNotFoundError(f"tasks.md not found: {tasks_file}")

    mark_done = set(args.mark_done.split(",")) if args.mark_done else set()
    mark_pending = set(args.mark_pending.split(",")) if args.mark_pending else set()
    toggled = update_tasks_markdown(tasks_file, mark_done=mark_done, mark_pending=mark_pending)

    with open_db(db_path) as con:
        ensure_change_row(
            con,
            project_root=project_root,
            change_id=args.change_id,
            openspec_dir=openspec_dir,
        )
        tasks = sync_change_tasks(
            con,
            project_root=project_root,
            change_id=args.change_id,
            openspec_dir=openspec_dir,
        )
        done_count = sum(1 for t in tasks if t["checked"] == 1)
        if tasks and done_count == len(tasks):
            con.execute(
                "UPDATE changes SET status='completed', updated_at=? WHERE project_root=? AND change_id=?",
                (utc_now(), project_root, args.change_id),
            )
        log_event(
            con,
            project_root=project_root,
            change_id=args.change_id,
            sender="antigravity",
            event_type="task_synced",
            summary=f"Synced tasks.md ({done_count}/{len(tasks)} done).",
            payload={"toggled": toggled},
        )
        con.commit()

    return {
        "ok": True,
        "project_root": project_root,
        "change_id": args.change_id,
        "total_tasks": len(tasks),
        "done_tasks": sum(1 for t in tasks if t["checked"] == 1),
        "toggled": toggled,
        "tasks": tasks,
    }


def cmd_bind(args: argparse.Namespace) -> dict[str, Any]:
    db_path = Path(args.db).expanduser().resolve() if args.db else default_db_path()
    project_root = detect_project_root(args.project_root)
    openspec_dir = Path(project_root) / "openspec" / "changes" / args.change_id
    now = utc_now()

    with open_db(db_path) as con:
        ensure_change_row(
            con,
            project_root=project_root,
            change_id=args.change_id,
            openspec_dir=openspec_dir,
        )
        existing = con.execute(
            "SELECT * FROM codex_bindings WHERE project_root=? AND change_id=? AND task_scope=?",
            (project_root, args.change_id, args.task_scope),
        ).fetchone()
        if existing is None:
            cur = con.execute(
                """
                INSERT INTO codex_bindings (
                    project_root, change_id, task_scope, codex_thread_id, purpose,
                    model, sandbox_mode, approval_policy, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_root,
                    args.change_id,
                    args.task_scope,
                    args.thread_id,
                    args.purpose,
                    args.model,
                    args.sandbox,
                    args.approval,
                    args.status,
                    now,
                    now,
                ),
            )
            binding_id = cur.lastrowid
        else:
            binding_id = existing["id"]
            con.execute(
                """
                UPDATE codex_bindings SET
                    codex_thread_id=?,
                    purpose=COALESCE(?, purpose),
                    model=?,
                    sandbox_mode=?,
                    approval_policy=?,
                    status=?,
                    updated_at=?
                WHERE id=?
                """,
                (
                    args.thread_id,
                    args.purpose,
                    args.model,
                    args.sandbox,
                    args.approval,
                    args.status,
                    now,
                    binding_id,
                ),
            )

        sync_change_tasks(
            con,
            project_root=project_root,
            change_id=args.change_id,
            openspec_dir=openspec_dir,
            assigned_thread_id=args.thread_id,
            task_scope=args.task_scope,
        )
        log_event(
            con,
            binding_id=binding_id,
            project_root=project_root,
            change_id=args.change_id,
            codex_thread_id=args.thread_id,
            sender="antigravity",
            event_type="binding_created",
            summary=f"Bound {args.change_id} [{args.task_scope}] -> thread {args.thread_id}: {args.purpose}",
        )
        con.commit()

    return {
        "ok": True,
        "binding_id": binding_id,
        "project_root": project_root,
        "change_id": args.change_id,
        "task_scope": args.task_scope,
        "codex_thread_id": args.thread_id,
        "purpose": args.purpose,
    }


def _read_instruction(args: argparse.Namespace) -> str:
    if getattr(args, "instruction_file", None):
        return Path(args.instruction_file).expanduser().read_text(encoding="utf-8")
    if getattr(args, "instruction", None):
        return args.instruction
    raise ValueError("Either --instruction or --instruction-file is required.")


def cmd_dispatch(args: argparse.Namespace) -> dict[str, Any]:
    db_path = Path(args.db).expanduser().resolve() if args.db else default_db_path()
    project_root = detect_project_root(args.project_root)
    openspec_dir = Path(project_root) / "openspec" / "changes" / args.change_id
    instruction = _read_instruction(args)
    codex_bin = find_codex_binary(args.codex_bin)
    now = utc_now()

    with open_db(db_path) as con:
        ensure_change_row(
            con,
            project_root=project_root,
            change_id=args.change_id,
            openspec_dir=openspec_dir,
            status="active",
        )
        sync_change_tasks(
            con,
            project_root=project_root,
            change_id=args.change_id,
            openspec_dir=openspec_dir,
        )
        binding = con.execute(
            "SELECT * FROM codex_bindings WHERE project_root=? AND change_id=? AND task_scope=?",
            (project_root, args.change_id, args.task_scope),
        ).fetchone()

        default_purpose = (
            args.purpose
            or (binding["purpose"] if binding else None)
            or f"Execute OpenSpec change {args.change_id} ({args.task_scope})"
        )

        if binding is None:
            cur = con.execute(
                """
                INSERT INTO codex_bindings (
                    project_root, change_id, task_scope, purpose, model, sandbox_mode,
                    approval_policy, worktree_enabled, status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'running', ?, ?)
                """,
                (
                    project_root,
                    args.change_id,
                    args.task_scope,
                    default_purpose,
                    args.model,
                    args.sandbox,
                    args.approval,
                    1 if args.worktree else 0,
                    now,
                    now,
                ),
            )
            binding_id = int(cur.lastrowid)
            resume_thread_id = None
            turn_index = 1
        else:
            binding_id = int(binding["id"])
            resume_thread_id = None if args.new_session else binding["codex_thread_id"]
            turn_index = int(binding["total_runs"]) + 1
            con.execute(
                """
                UPDATE codex_bindings SET
                    purpose=?,
                    model=?,
                    sandbox_mode=?,
                    approval_policy=?,
                    worktree_enabled=?,
                    status='running',
                    updated_at=?
                WHERE id=?
                """,
                (
                    default_purpose,
                    args.model,
                    args.sandbox,
                    args.approval,
                    1 if args.worktree else binding["worktree_enabled"],
                    now,
                    binding_id,
                ),
            )

        run_mode = "resume" if resume_thread_id else "exec"
        prompt_sent = build_codex_prompt(
            change_id=args.change_id,
            task_scope=args.task_scope,
            purpose=default_purpose,
            openspec_dir=openspec_dir,
            instruction=instruction,
            is_resume=bool(resume_thread_id),
        )

        run_cur = con.execute(
            """
            INSERT INTO dispatch_runs (
                binding_id, project_root, change_id, task_scope, codex_thread_id,
                run_mode, turn_index, instruction, prompt_sent, codex_status, started_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'running', ?)
            """,
            (
                binding_id,
                project_root,
                args.change_id,
                args.task_scope,
                resume_thread_id,
                run_mode,
                turn_index,
                instruction,
                prompt_sent,
                now,
            ),
        )
        run_id = int(run_cur.lastrowid)

        if args.task_scope != "*":
            for tk in [k.strip() for k in args.task_scope.split(",") if k.strip()]:
                con.execute(
                    """
                    UPDATE task_nodes SET status='in_progress', updated_at=?
                    WHERE project_root=? AND change_id=? AND task_key=? AND checked=0
                    """,
                    (now, project_root, args.change_id, tk),
                )

        log_event(
            con,
            binding_id=binding_id,
            run_id=run_id,
            project_root=project_root,
            change_id=args.change_id,
            codex_thread_id=resume_thread_id,
            sender="antigravity",
            event_type="task_dispatched",
            summary=f"Turn {turn_index} ({run_mode}) dispatched for {args.change_id} [{args.task_scope}].",
            payload={"instruction": instruction, "model": args.model, "sandbox": args.sandbox},
        )
        con.commit()

    def _on_thread_started(new_tid: str) -> None:
        if args.ephemeral:
            return
        with open_db(db_path) as live_con:
            t_now = utc_now()
            live_con.execute(
                "UPDATE codex_bindings SET codex_thread_id=?, updated_at=? WHERE id=?",
                (new_tid, t_now, binding_id),
            )
            live_con.execute(
                "UPDATE dispatch_runs SET codex_thread_id=? WHERE id=?",
                (new_tid, run_id),
            )
            live_con.execute(
                "UPDATE coordination_events SET codex_thread_id=? WHERE run_id=?",
                (new_tid, run_id),
            )
            sync_change_tasks(
                live_con,
                project_root=project_root,
                change_id=args.change_id,
                openspec_dir=openspec_dir,
                assigned_thread_id=new_tid,
                task_scope=args.task_scope,
            )
            live_con.commit()

    raw_log_path = db_path.parent / "logs" / f"run_{run_id}_{args.change_id}.jsonl"
    exec_result = execute_codex_cli(
        codex_bin=codex_bin,
        project_root=project_root,
        model=args.model,
        sandbox_mode=args.sandbox,
        approval_policy=args.approval,
        prompt=prompt_sent,
        resume_thread_id=resume_thread_id,
        worktree=args.worktree,
        ephemeral=args.ephemeral,
        timeout_sec=args.timeout,
        raw_log_path=raw_log_path,
        on_thread_started=_on_thread_started,
    )

    parsed = parse_structured_reply(exec_result["reply_text"], exec_result["exit_code"])
    status_upper = parsed["status"]
    if status_upper == "DONE":
        binding_status = "completed"
        run_status = "done"
        event_type = "codex_completed"
    elif status_upper == "BLOCKED":
        binding_status = "blocked"
        run_status = "blocked"
        event_type = "codex_blocked"
    elif status_upper == "PARTIAL":
        binding_status = "waiting_coordination"
        run_status = "partial"
        event_type = "codex_partial"
    else:
        binding_status = "failed"
        run_status = "error"
        event_type = "codex_blocked"

    final_thread_id = None if args.ephemeral else exec_result["thread_id"]
    finished_at = utc_now()
    usage = exec_result["usage"]

    toggled_tasks: list[str] = []
    if not args.no_auto_sync_tasks and parsed["completed_tasks"]:
        tasks_file = openspec_dir / "tasks.md"
        toggled_tasks = update_tasks_markdown(tasks_file, mark_done=set(parsed["completed_tasks"]))

    with open_db(db_path) as con:
        con.execute(
            """
            UPDATE dispatch_runs SET
                codex_thread_id=COALESCE(?, codex_thread_id),
                codex_status=?,
                codex_reply=?,
                structured_result_json=?,
                blocker_reason=?,
                changed_files_json=?,
                exit_code=?,
                input_tokens=?,
                cached_input_tokens=?,
                output_tokens=?,
                reasoning_output_tokens=?,
                duration_ms=?,
                raw_log_path=?,
                finished_at=?
            WHERE id=?
            """,
            (
                final_thread_id,
                run_status,
                exec_result["reply_text"],
                json.dumps(parsed["raw_parsed"], ensure_ascii=False)
                if parsed["raw_parsed"] is not None
                else None,
                str(parsed["blocker"]) if parsed["blocker"] else None,
                json.dumps(parsed["changed_files"], ensure_ascii=False),
                exec_result["exit_code"],
                usage["input_tokens"],
                usage["cached_input_tokens"],
                usage["output_tokens"],
                usage["reasoning_output_tokens"],
                exec_result["duration_ms"],
                exec_result["raw_log_path"],
                finished_at,
                run_id,
            ),
        )
        con.execute(
            """
            UPDATE codex_bindings SET
                codex_thread_id=COALESCE(?, codex_thread_id),
                status=?,
                last_summary=?,
                last_exit_code=?,
                total_runs=total_runs + 1,
                total_input_tokens=total_input_tokens + ?,
                total_output_tokens=total_output_tokens + ?,
                updated_at=?
            WHERE id=?
            """,
            (
                final_thread_id,
                binding_status,
                parsed["summary"],
                exec_result["exit_code"],
                usage["input_tokens"],
                usage["output_tokens"],
                finished_at,
                binding_id,
            ),
        )

        synced_tasks = sync_change_tasks(
            con,
            project_root=project_root,
            change_id=args.change_id,
            openspec_dir=openspec_dir,
            assigned_thread_id=final_thread_id,
            task_scope=args.task_scope,
        )

        if parsed["blocked_tasks"]:
            for btk in parsed["blocked_tasks"]:
                con.execute(
                    """
                    UPDATE task_nodes SET status='blocked', updated_at=?
                    WHERE project_root=? AND change_id=? AND task_key=?
                    """,
                    (finished_at, project_root, args.change_id, btk),
                )

        if binding_status == "blocked":
            con.execute(
                "UPDATE changes SET status='blocked', updated_at=? WHERE project_root=? AND change_id=?",
                (finished_at, project_root, args.change_id),
            )
        elif synced_tasks and all(t["checked"] == 1 for t in synced_tasks):
            con.execute(
                "UPDATE changes SET status='completed', updated_at=? WHERE project_root=? AND change_id=?",
                (finished_at, project_root, args.change_id),
            )
        else:
            con.execute(
                "UPDATE changes SET status='active', updated_at=? WHERE project_root=? AND change_id=?",
                (finished_at, project_root, args.change_id),
            )

        log_event(
            con,
            binding_id=binding_id,
            run_id=run_id,
            project_root=project_root,
            change_id=args.change_id,
            codex_thread_id=final_thread_id,
            sender="codex",
            event_type=event_type,
            summary=parsed["summary"] or f"Codex finished with status {status_upper}.",
            payload={
                "status": status_upper,
                "blocker": parsed["blocker"],
                "completed_tasks": parsed["completed_tasks"],
                "blocked_tasks": parsed["blocked_tasks"],
                "changed_files": parsed["changed_files"],
                "verification": parsed["verification"],
                "exit_code": exec_result["exit_code"],
            },
        )
        con.commit()

    return {
        "ok": exec_result["exit_code"] == 0,
        "binding_id": binding_id,
        "run_id": run_id,
        "run_mode": run_mode,
        "turn_index": turn_index,
        "project_root": project_root,
        "change_id": args.change_id,
        "task_scope": args.task_scope,
        "codex_thread_id": final_thread_id,
        "binding_status": binding_status,
        "codex_status": status_upper,
        "summary": parsed["summary"],
        "blocker": parsed["blocker"],
        "completed_tasks": parsed["completed_tasks"],
        "blocked_tasks": parsed["blocked_tasks"],
        "toggled_tasks": toggled_tasks,
        "changed_files": parsed["changed_files"],
        "verification": parsed["verification"],
        "exit_code": exec_result["exit_code"],
        "duration_ms": exec_result["duration_ms"],
        "usage": usage,
        "raw_log_path": exec_result["raw_log_path"],
        "reply_text": exec_result["reply_text"],
    }


def cmd_resolve_blocker(args: argparse.Namespace) -> dict[str, Any]:
    db_path = Path(args.db).expanduser().resolve() if args.db else default_db_path()
    project_root = detect_project_root(args.project_root)
    now = utc_now()

    with open_db(db_path) as con:
        binding = con.execute(
            "SELECT * FROM codex_bindings WHERE project_root=? AND change_id=? AND task_scope=?",
            (project_root, args.change_id, args.task_scope),
        ).fetchone()
        if binding is None:
            raise ValueError(
                f"No binding found for project={project_root}, change={args.change_id}, task_scope={args.task_scope}"
            )
        con.execute(
            "UPDATE codex_bindings SET status='waiting_coordination', updated_at=? WHERE id=?",
            (now, binding["id"]),
        )
        con.execute(
            "UPDATE changes SET status='active', updated_at=? WHERE project_root=? AND change_id=?",
            (now, project_root, args.change_id),
        )
        con.execute(
            """
            UPDATE task_nodes SET status='pending', updated_at=?
            WHERE project_root=? AND change_id=? AND status='blocked'
            """,
            (now, project_root, args.change_id),
        )
        log_event(
            con,
            binding_id=binding["id"],
            project_root=project_root,
            change_id=args.change_id,
            codex_thread_id=binding["codex_thread_id"],
            sender="antigravity",
            event_type="coordination_resolved",
            summary=f"Blocker coordinated: {args.resolution}",
            payload={"resolution": args.resolution},
        )
        con.commit()

    if not args.dispatch:
        return {
            "ok": True,
            "binding_id": binding["id"],
            "codex_thread_id": binding["codex_thread_id"],
            "resolution_recorded": args.resolution,
            "dispatched": False,
        }

    dispatch_args = argparse.Namespace(
        db=args.db,
        project_root=project_root,
        change_id=args.change_id,
        task_scope=args.task_scope,
        purpose=None,
        instruction=f"Antigravity coordination decision for previous blocker:\n{args.resolution}\n\nProceed with the assigned tasks.",
        instruction_file=None,
        model=args.model,
        sandbox=args.sandbox,
        approval=args.approval,
        worktree=False,
        ephemeral=False,
        new_session=False,
        no_auto_sync_tasks=False,
        timeout=args.timeout,
        codex_bin=args.codex_bin,
    )
    return cmd_dispatch(dispatch_args)


def cmd_status(args: argparse.Namespace) -> dict[str, Any]:
    db_path = Path(args.db).expanduser().resolve() if args.db else default_db_path()
    with open_db(db_path) as con:
        clauses: list[str] = []
        params: list[Any] = []
        if args.thread_id:
            clauses.append("codex_thread_id = ?")
            params.append(args.thread_id)
        if args.change_id:
            clauses.append("change_id = ?")
            params.append(args.change_id)
        if args.project_root:
            clauses.append("project_root = ?")
            params.append(normalize_path(args.project_root))

        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        bindings = [
            dict(r)
            for r in con.execute(f"SELECT * FROM v_console_bindings {where}", params).fetchall()
        ]

        tasks: list[dict[str, Any]] = []
        if args.change_id:
            t_clauses = ["change_id = ?"]
            t_params: list[Any] = [args.change_id]
            if args.project_root:
                t_clauses.append("project_root = ?")
                t_params.append(normalize_path(args.project_root))
            tasks = [
                dict(r)
                for r in con.execute(
                    f"SELECT * FROM task_nodes WHERE {' AND '.join(t_clauses)} ORDER BY id",
                    t_params,
                ).fetchall()
            ]
        elif args.thread_id and bindings:
            b0 = bindings[0]
            tasks = [
                dict(r)
                for r in con.execute(
                    "SELECT * FROM task_nodes WHERE project_root=? AND change_id=? ORDER BY id",
                    (b0["project_root"], b0["change_id"]),
                ).fetchall()
            ]

    return {
        "ok": True,
        "db_path": normalize_path(db_path),
        "bindings": bindings,
        "tasks": tasks,
    }


def cmd_history(args: argparse.Namespace) -> dict[str, Any]:
    db_path = Path(args.db).expanduser().resolve() if args.db else default_db_path()
    with open_db(db_path) as con:
        clauses: list[str] = []
        params: list[Any] = []
        if args.thread_id:
            clauses.append("codex_thread_id = ?")
            params.append(args.thread_id)
        if args.change_id:
            clauses.append("change_id = ?")
            params.append(args.change_id)
        if args.project_root:
            clauses.append("project_root = ?")
            params.append(normalize_path(args.project_root))
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        runs = [
            dict(r)
            for r in con.execute(
                f"SELECT * FROM dispatch_runs {where} ORDER BY id DESC LIMIT ?",
                (*params, args.limit),
            ).fetchall()
        ]
        events = [
            dict(r)
            for r in con.execute(
                f"SELECT * FROM coordination_events {where} ORDER BY id DESC LIMIT ?",
                (*params, args.limit),
            ).fetchall()
        ]
    return {"ok": True, "runs": runs, "events": events}


def cmd_console_snapshot(args: argparse.Namespace) -> dict[str, Any]:
    db_path = Path(args.db).expanduser().resolve() if args.db else default_db_path()
    with open_db(db_path) as con:
        changes = [
            dict(r)
            for r in con.execute("SELECT * FROM changes ORDER BY updated_at DESC, id DESC").fetchall()
        ]
        bindings = [dict(r) for r in con.execute("SELECT * FROM v_console_bindings").fetchall()]
        blockers = [dict(r) for r in con.execute("SELECT * FROM v_active_blockers").fetchall()]
        recent_messages = [
            dict(r)
            for r in con.execute("SELECT * FROM v_recent_messages LIMIT ?", (args.limit,)).fetchall()
        ]
    return {
        "ok": True,
        "db_path": normalize_path(db_path),
        "generated_at": utc_now(),
        "changes": changes,
        "bindings": bindings,
        "active_blockers": blockers,
        "recent_messages": recent_messages,
    }


def build_parser() -> argparse.ArgumentParser:
    root_common = argparse.ArgumentParser(add_help=False)
    root_common.add_argument("--db", dest="db_pre", default=None, help="Override SQLite DB path")
    root_common.add_argument("--json", dest="json_pre", action="store_true", default=False, help="Output result as formatted JSON")

    sub_common = argparse.ArgumentParser(add_help=False)
    sub_common.add_argument("--db", dest="db_post", default=None, help="Override SQLite DB path")
    sub_common.add_argument("--json", dest="json_post", action="store_true", default=False, help="Output result as formatted JSON")

    parser = argparse.ArgumentParser(
        description="Antigravity -> OpenSpec + Codex Orchestrator",
        parents=[root_common],
    )

    sub = parser.add_subparsers(dest="command", required=True)

    p_init_db = sub.add_parser("init-db", parents=[sub_common], help="Initialize SQLite middleware schema")
    p_init_db.set_defaults(func=cmd_init_db)

    p_init_ch = sub.add_parser("init-change", parents=[sub_common], help="Scaffold OpenSpec change and register in SQLite")
    p_init_ch.add_argument("--project-root", help="Git repo root path")
    p_init_ch.add_argument("--change-id", required=True, help="OpenSpec change ID")
    p_init_ch.add_argument("--title", help="Human-readable change title")
    p_init_ch.add_argument("--goal", help="Change goal summary")
    p_init_ch.add_argument("--force", action="store_true", help="Overwrite existing OpenSpec markdown files")
    p_init_ch.set_defaults(func=cmd_init_change)

    p_sync = sub.add_parser("sync-tasks", parents=[sub_common], help="Sync OpenSpec tasks.md <-> SQLite task_nodes")
    p_sync.add_argument("--project-root", help="Git repo root path")
    p_sync.add_argument("--change-id", required=True, help="OpenSpec change ID")
    p_sync.add_argument("--mark-done", help="Comma-separated task keys to mark [x]")
    p_sync.add_argument("--mark-pending", help="Comma-separated task keys to mark [ ]")
    p_sync.set_defaults(func=cmd_sync_tasks)

    p_bind = sub.add_parser("bind", parents=[sub_common], help="Manually bind a Codex thread_id to a change/task_scope")
    p_bind.add_argument("--project-root", help="Git repo root path")
    p_bind.add_argument("--change-id", required=True)
    p_bind.add_argument("--task-scope", default="*")
    p_bind.add_argument("--thread-id", required=True)
    p_bind.add_argument("--purpose", required=True)
    p_bind.add_argument("--model", default=DEFAULT_MODEL)
    p_bind.add_argument("--sandbox", default=DEFAULT_SANDBOX)
    p_bind.add_argument("--approval", default=DEFAULT_APPROVAL)
    p_bind.add_argument("--status", default="waiting_coordination")
    p_bind.set_defaults(func=cmd_bind)

    p_disp = sub.add_parser("dispatch", parents=[sub_common], help="Start or resume a bound Codex thread for a change/tasks")
    p_disp.add_argument("--project-root", help="Git repo root path")
    p_disp.add_argument("--change-id", required=True)
    p_disp.add_argument("--task-scope", default="*", help="'*' for whole change, or comma-separated keys like '1.1,1.2'")
    p_disp.add_argument("--purpose", help="Purpose stored in SQLite for other agents and console")
    p_disp.add_argument("--instruction", help="Directive / plan text from Antigravity")
    p_disp.add_argument("--instruction-file", help="Read directive from file")
    p_disp.add_argument("--model", default=DEFAULT_MODEL)
    p_disp.add_argument("--sandbox", default=DEFAULT_SANDBOX, choices=["read-only", "workspace-write", "danger-full-access"])
    p_disp.add_argument("--approval", default=DEFAULT_APPROVAL, choices=["never", "on-request"])
    p_disp.add_argument("--worktree", action="store_true", help="Run Codex inside a managed Git worktree")
    p_disp.add_argument("--ephemeral", action="store_true", help="Do not persist Codex session (testing only)")
    p_disp.add_argument("--new-session", action="store_true", help="Force a brand-new Codex thread even if bound")
    p_disp.add_argument("--no-auto-sync-tasks", action="store_true", help="Do not auto-check tasks.md on completed_tasks")
    p_disp.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SEC)
    p_disp.add_argument("--codex-bin", help="Explicit path to codex.exe")
    p_disp.set_defaults(func=cmd_dispatch)

    p_res = sub.add_parser("resolve-blocker", parents=[sub_common], help="Record Antigravity blocker resolution and optionally resume Codex")
    p_res.add_argument("--project-root", help="Git repo root path")
    p_res.add_argument("--change-id", required=True)
    p_res.add_argument("--task-scope", default="*")
    p_res.add_argument("--resolution", required=True, help="Antigravity coordination decision")
    p_res.add_argument("--dispatch", action="store_true", help="Immediately resume bound Codex thread with resolution")
    p_res.add_argument("--model", default=DEFAULT_MODEL)
    p_res.add_argument("--sandbox", default=DEFAULT_SANDBOX, choices=["read-only", "workspace-write", "danger-full-access"])
    p_res.add_argument("--approval", default=DEFAULT_APPROVAL, choices=["never", "on-request"])
    p_res.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT_SEC)
    p_res.add_argument("--codex-bin", help="Explicit path to codex.exe")
    p_res.set_defaults(func=cmd_resolve_blocker)

    p_st = sub.add_parser("status", parents=[sub_common], help="Query bindings and task nodes by change_id or thread_id")
    p_st.add_argument("--project-root", help="Optional filter by project root")
    p_st.add_argument("--change-id", help="Optional filter by change_id")
    p_st.add_argument("--thread-id", help="Optional filter by codex_thread_id")
    p_st.set_defaults(func=cmd_status)

    p_hist = sub.add_parser("history", parents=[sub_common], help="Query dispatch runs and coordination events")
    p_hist.add_argument("--project-root", help="Optional filter by project root")
    p_hist.add_argument("--change-id", help="Optional filter by change_id")
    p_hist.add_argument("--thread-id", help="Optional filter by codex_thread_id")
    p_hist.add_argument("--limit", type=int, default=20)
    p_hist.set_defaults(func=cmd_history)

    p_snap = sub.add_parser("console-snapshot", parents=[sub_common], help="Export SQLite views for Codex console plugin")
    p_snap.add_argument("--limit", type=int, default=50)
    p_snap.set_defaults(func=cmd_console_snapshot)

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = build_parser()
    args = parser.parse_args(argv)
    args.db = args.db_post or args.db_pre
    args.json = bool(args.json_post or args.json_pre)
    try:
        result = args.func(args)
    except Exception as exc:  # noqa: BLE001
        err_payload = {"ok": False, "error": str(exc)}
        if args.json:
            print(json.dumps(err_payload, ensure_ascii=False, indent=2))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("ok", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
