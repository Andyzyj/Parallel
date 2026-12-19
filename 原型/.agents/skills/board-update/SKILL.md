---
name: board-update
description: 仅当用户明确要给离线演示看板生成手工导入文件时使用。本机 Parallel 自动同步无需调用。
---

# 上报看板更新

从当前任务已确认的事实提炼一行变化和一条下一步。仅在用户确有决策要做时填写 `--question`。使用看板已有的脱敏项目、任务和会话别名，新建时给它们分配稳定别名。同一任务可以关联多个会话，每个会话归属一个任务。摘要里只保留看板需要的信息，省略私密聊天、凭据、真实路径和会话 ID。

每次变化使用全局唯一的 `--event-id`。重试导入时复用原 JSON，重新生成时用 `--at` 复用原时间，并保留原事件 ID 和内容。`todo` 和 `doing` 要填下一步。`done` 可省略下一步，并须省略 `--question`。记录已归属的会话结束时，用 `--kind session_end`，只传事件、项目、任务、会话别名、摘要和可选时间。任务状态由进展更新设置。

在原型目录用 Python 3 运行 [report.py](scripts/report.py)。导入单条更新时，将输出保存为 JSON，在看板点「导入更新」选择文件。

本机联动时，从目标会话右侧的详情按钮进入「可选 · 手动补充一条进展」，复用其中的项目、任务和会话别名。换成真实进展，删除不需要的参数。首次更新用于建立归属。联动版只接收与当前本机项目及会话同时匹配的记录，记录保留在当前标签页。

以下示例仅供离线 HTML 演示。

```bash
python3 .agents/skills/board-update/scripts/report.py \
  --event-id ao-001 \
  --project-id atlas-site --project 'Atlas 展厅' \
  --task-id home --task '搭建线上展厅' \
  --session-id ao-cloud --session '展厅云端预览' \
  --status doing --summary '云端预览已打通' \
  --next '检查移动端字号' --question '是否替换旧版？' > board-update.json
```

需要连续接收更新时，用 `--inbox .` 将同一行 JSON 追加到原型目录的 `board-updates.jsonl`，或指定专门用于收件的现有本地目录。在支持本地文件访问的桌面版 Chrome 中打开「本地收件箱」，选择或拖入该文件。看板在页面打开且连接期间读取，断开或刷新后停止。
