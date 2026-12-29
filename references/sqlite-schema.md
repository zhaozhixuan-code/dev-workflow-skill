# SQLite 中间件与控制台数据源规范

默认数据库路径：`~/.gemini/codex-orchestrator/orchestrator.db`（可通过环境变量 `OPENSPEC_CODEX_DB` 或 CLI 参数 `--db` 覆盖）。

默认模型可通过环境变量 `OPENSPEC_CODEX_MODEL` 或 CLI 参数 `--model` 指定；未设置时留空，由 Codex CLI 使用其自身配置的默认模型。

数据库启用 `PRAGMA journal_mode=WAL;` 与 `PRAGMA busy_timeout=5000;`，支持总调度、其他只读 Agent 与控制台插件并发读取。

## 核心表结构

### 1. `changes`（OpenSpec Change 注册表）
| 字段 | 说明 |
| --- | --- |
| `id` | 自增主键 |
| `project_root` | Git 项目根目录绝对路径（正斜杠归一化） |
| `change_id` | OpenSpec change 标识，与 `(project_root, change_id)` 唯一 |
| `title` | 变更标题 |
| `goal` | 变更核心目标 |
| `openspec_dir` | `openspec/changes/<change_id>` 路径 |
| `status` | `draft` / `active` / `blocked` / `completed` / `archived` |
| `created_at` / `updated_at` | UTC ISO-8601 时间戳 |

### 2. `task_nodes`（OpenSpec `tasks.md` 节点镜像）
| 字段 | 说明 |
| --- | --- |
| `id` | 自增主键 |
| `project_root`, `change_id`, `task_key` | 唯一标识单个任务节点（如 `1.1`） |
| `section` | 所属章节标题 |
| `title` | 节点文本 |
| `checked` | `0` / `1`，与 `tasks.md` 的 `- [ ]` / `- [x]` 同步 |
| `status` | `pending` / `in_progress` / `blocked` / `done` / `skipped` |
| `assigned_thread_id` | 当前负责该节点的 `codex_thread_id`（可空） |
| `updated_at` | 更新时间 |

### 3. `codex_bindings`（Change/Tasks <-> Codex 对话绑定表）
| 字段 | 说明 |
| --- | --- |
| `id` | 自增主键 |
| `project_root`, `change_id`, `task_scope` | 联合唯一；`task_scope` 为 `"*"` 表示整单，或 `"1.1,1.2"` 表示局部节点 |
| `codex_thread_id` | Codex CLI 返回的真实 `thread_id`（UUID，可作为 `codex exec resume` 目标） |
| `purpose` | 对话用途描述（供其他 Agent 与控制台直接展示） |
| `role` | 默认 `executor` |
| `model` | 指定的模型名；为空表示沿用 Codex CLI 默认配置 |
| `sandbox_mode` | `read-only` / `workspace-write` / `danger-full-access` |
| `approval_policy` | 默认 `never` |
| `worktree_enabled` | `0` / `1` |
| `worktree_path` | Codex 实际工作目录/worktree（若可识别） |
| `status` | `pending` / `running` / `waiting_coordination` / `blocked` / `completed` / `failed` / `archived` |
| `last_summary` | 最近一次执行摘要或阻塞说明 |
| `last_exit_code` | 最近一次进程退出码 |
| `total_runs` | 累计调用轮次 |
| `total_input_tokens` / `total_output_tokens` | 累计 token 消耗 |
| `created_by` | 默认 `antigravity` |
| `created_at` / `updated_at` | 创建与更新时间 |

### 4. `dispatch_runs`（每轮调度台账）
记录每一轮下发给 Codex 的 `instruction`、完整封装提示词 `prompt_sent`、Codex 回复 `codex_reply`、结构化 JSON 结果、阻塞原因 `blocker_reason`、变更文件列表、token、耗时 `duration_ms`、退出码与原始 JSONL 日志路径 `raw_log_path`。

### 5. `coordination_events`（协调事件与沟通中间件总线）
按时间序记录事件：`change_created`、`task_synced`、`binding_created`、`task_dispatched`、`codex_completed`、`codex_partial`、`codex_blocked`、`coordination_resolved`、`note`。

## 控制台只读视图

- `v_console_bindings`：关联 `codex_bindings`、`changes` 及对应 `task_nodes` 统计（总节点数、已完成节点数），按最近更新时间倒序排列。
- `v_active_blockers`：当前处于 `blocked` 或 `waiting_coordination` 状态的绑定及其最新阻塞原因与最近一轮 `dispatch_run`。
- `v_recent_messages`：最近沟通记录，关联 `coordination_events` 与绑定用途 `purpose`。
