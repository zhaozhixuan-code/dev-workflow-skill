# Orchestrator -> Codex 控制契约

## 角色边界

1. **Orchestrator（总调度，如 Antigravity / Gemini）** 拥有方案决策权、任务拆解权、阻塞协调权和节点验收权。
2. **Codex（执行器）** 只负责按 OpenSpec 文档和本轮指令落地代码、执行允许范围内的定向验证，并自行处理 Codex 内部的写冲突调度。
3. **禁止反向调度**：提示词中明确禁止 Codex 要求总调度进行代码审查、禁止 Codex 擅自更改总方案或跨出指定 `task_scope`。

## 下发提示词结构

`scripts/orchestrator.py` 会将 `--instruction` 自动包装为以下结构发送给 Codex：

1. **Orchestration Role**：声明总调度与执行器的职责边界。
2. **OpenSpec Context**：给出 `change_id`、`task_scope`、`purpose` 以及 `proposal.md` / `design.md` / `tasks.md` 路径，要求 Codex 先读取相关节点与设计。
3. **Directive for This Turn**：本轮下发的具体方案或阻塞协调决策。
4. **Required Output Contract**：要求 Codex 在最终回复末尾输出一个 JSON 代码块，便于脚本自动解析并回写 SQLite 与 OpenSpec `tasks.md`：

```json
{
  "status": "DONE | BLOCKED | PARTIAL",
  "summary": "简明说明本轮完成结果或阻塞原因",
  "completed_tasks": ["1.1"],
  "blocked_tasks": [],
  "blocker": null,
  "changed_files": ["path/to/File.ext"],
  "verification": "实际执行的检查命令与结果，或未执行原因"
}
```

## 容错解析规则

- 存在末尾 ````json ... ```` 块时，直接解析 `status`、`summary`、`completed_tasks`、`blocked_tasks`、`blocker`、`changed_files`、`verification`。
- 未按 JSON 块格式回复时：
  - 进程退出码非 0 → 判定 `status = "error"`，绑定状态置为 `failed`。
  - 回复文本出现阻塞信号且无完成标记 → 判定 `status = "blocked"`，交由总调度协调。
  - 其余正常退出场景 → 判定 `status = "done"`；若 `completed_tasks` 为空则不自动勾选 `tasks.md`，避免误勾未完成节点。
