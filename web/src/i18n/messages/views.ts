/**
 * Copy for the Design / Matrix / Waterfall views plus the shared atoms in
 * `components/ui.tsx`, `components/Artifacts.tsx` and `App.tsx`.
 * Chinese keys map to EN; English keys map to ZH.
 */
export const EN: Record<string, string> = {
  "事件浏览": "Event browser",
  "运行事件": "Run events",
  "已读取至事件 #{n}": "Loaded through event #{n}",
  "搜索运行事件": "Search run events",
  "搜索事件号、任务、Agent 或关键词": "Search by event number, task, agent, or keyword",
  "事件范围": "Event scope",
  "关键事件": "Key events",
  "全部事件": "All events",
  "筛选任务": "Filter by task",
  "全部任务": "All tasks",
  "筛选 Agent": "Filter by agent",
  "全部 Agent": "All agents",
  "筛选阶段": "Filter by stage",
  "全部阶段": "All stages",
  "筛选事件类型": "Filter by event type",
  "全部类型": "All types",
  "正在读取完整历史…": "Loading full event history…",
  "暂时显示快照中的最近 {n} 条事件。": "Showing the latest {n} events from the snapshot for now.",
  "匹配 {found} 条 · 已读取 {total} 条": "{found} matching · {total} loaded",
  "当前已读取的记录中没有匹配事件。": "No matching events in the loaded history.",
  "事件类型未显示": "Event type omitted",
  "事件证据": "Event evidence",
  "打开任务": "Open task",
  "在复盘中查看": "View in replay",
  "复制事件证据": "Copy event evidence",
  "已复制事件证据": "Event evidence copied",
  "无法复制事件证据": "Could not copy event evidence",
  "事件分页": "Event pages",
  "运行已创建": "Run created",
  "需求规格已保存": "Goal specification saved",
  "设计规格已保存": "Design specification saved",
  "任务计划已保存": "Task plan saved",
  "Agent 泳道记录": "Agent swimlane record",
  "预留模型调用": "Model call reserved",
  "模型调用已结算": "Model call settled",
  "任务执行已开始": "Task execution started",
  // ── DesignView ─────────────────────────────────────────────────────────
  "架构规格": "Design specs",
  "等待规格": "Awaiting spec",
  "当前运行尚未生成 GoalSpec / DesignSpec。先新建编排提交需求，或批准当前关口后继续推进。":
    "This run has not produced a GoalSpec / DesignSpec yet. Issue an Oracle first, or approve the current gate to continue.",

  // ── MatrixView ─────────────────────────────────────────────────────────
  "需求追踪矩阵": "Traceability matrix",
  "需求验证状态汇总": "Requirement verification summary",
  "✓ 已验证 {count}": "✓ Verified {count}",
  "▶ 验证中 {count}": "▶ Verifying {count}",
  "✕ 失败 {count}": "✕ Failed {count}",
  "⚠ 人工接受 {count}": "⚠ Human-accepted {count}",
  "◷ 待验证 {count}": "◷ Pending {count}",
  "需求、设计模块、任务与验收结果四级追踪表":
    "Four-level trace: requirement → design module → task → verification",
  "需求编号": "Requirement ID",
  "来源与需求描述": "Source and requirement",
  "设计模块": "Design module",
  "承接任务": "Owning task",
  "验收状态与证据": "Verification status and evidence",

  // ── WaterfallView ──────────────────────────────────────────────────────
  "模型用量": "Model usage",
  "已结算调用": "Settled calls",
  "总 Token": "Total tokens",
  "缓存命中率": "Cache hit rate",
  "暂无输入记录": "No input recorded",
  "预留调用": "Reserved calls",
  "结果未知的调用": "Calls with unknown outcomes",
  "Token 分布": "Token breakdown",
  "输入": "Input",
  "输出": "Output",
  "缓存读取": "Cache read",
  "缓存写入": "Cache write",
  "推理": "Reasoning",
  "推理（输出明细）": "Reasoning (output breakdown)",
  "调用结算记录": "Call settlements",
  "已读取至事件 {n}，核对 {count} / {used} 条结算": "Through event #{n} · {count} / {used} settlements recorded",
  "未能读取调用记录。": "Could not load call settlements.",
  "正在读取调用记录…": "Loading call settlements…",
  "这次运行暂无调用结算记录。": "No call settlements are recorded for this run.",
  "全部执行者": "All executors",
  "来源未显示": "Source omitted",
  "调用结果": "Call outcome",
  "结果未知": "Unknown outcome",
  "已结算": "Settled",
  "Turn 瀑布": "Turn waterfall",
  "{count} turns": "{count} turns",
  "当前运行尚无已记录的执行回合。": "This run has no recorded execution turn yet.",
  "事件节点": "Event node",
  "{count} steps": "{count} steps",

  // ── backend verification vocabulary (`web/projection.py` matrix rows) ──
  "通过": "Passed",
  "未验证": "Unverified",
  "有验收条件失败": "An acceptance criterion failed",
  "所有验收条件均已通过": "All acceptance criteria passed",
  "缺少可核验的逐条验收结果": "No itemised acceptance result to verify against",
  "尚未分配执行任务": "No execution task assigned yet",
  "命令门禁 + Argus 独立复核通过": "Command gate and independent Argus review passed",
  "正在隔离沙盒中执行或待复核": "Running in the isolated sandbox, or awaiting review",
  "人工接受风险：{reason}": "Risk accepted: {reason}",
  "前置任务待完成：{deps}": "Prerequisite tasks pending: {deps}",
  "{taskId} 验证未通过": "{taskId} failed verification",
  "验收命令退出码 {code}，详见执行日志":
    "Acceptance command exited with code {code} — see the execution log",

  // ── Artifacts.tsx ──────────────────────────────────────────────────────
  "隔离沙盒产物": "Sandbox artifacts",
  "完整性清单": "Integrity manifest",
  "（暂无 MANIFEST.md）": "(no MANIFEST.md yet)",
  "Argus 独立复核": "Argus independent review",
  "冷启动审查": "Cold-start review",
  "（暂无复核记录）": "(no review record yet)",
  "检查日志 · {id}": "Check log · {id}",
  "此版本的执行文件不可用": "The execution file for this version is unavailable",

  // ── ui.tsx atoms ───────────────────────────────────────────────────────
  "数据表": "Data table",
  "（无输出）": "(no output)",
  "（暂无终端输出）": "(no terminal output)",
  "回执": "Receipt",
  "模型 {calls} 次 · {input} in / {output} out":
    "Model · {calls} calls · {input} in / {output} out",
  "补丁 +{added}/−{removed} · 门禁 {passed}/{total}":
    "Patch +{added}/−{removed} · gates {passed}/{total}",
  "（该任务暂无 diff.patch 记录）": "(no diff.patch recorded for this task)",

  // ── App.tsx shell ──────────────────────────────────────────────────────
  "调整检查器宽度": "Resize inspector",
  "{run} · 最近事件 #{seq}": "{run} · latest event #{seq}",
};

export const ZH: Record<string, string> = {
  "{count} turns": "{count} 个回合",
  "{count} steps": "{count} 步",
  "Turn receipt": "回合回执",
  "idle": "空闲",
  "live": "运行中",
  "{state} · {count} tools": "{state} · {count} 个工具",
};
