# Dudu 实机工程测试实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让当前运行版 Dudu 的飞书聊天、派工、原生执行、反馈与调整流程达到设计方案中的实机验收条件。

**Architecture:** 保留现有 Suparagent 底座和员工原生执行。先建立可信的回归与故障证据，再针对已证实的根因修改；外部飞书能力不得阻断无关的主流程。

**Tech Stack:** Python 3.14、FastAPI、SQLAlchemy、SQLite、Codex App Server、飞书网关、Next.js/React。

**Spec:** `docs/superpowers/specs/2026-11-30-live-engineering-loop-design.md`。用户已于本轮确认“按方案实施”，并要求补充老板使用体验方面的考虑。

## Global Constraints

- 基准提交 `f5db32c6ef36782815868c6045905e4674ab7e33`，以当前运行版本为基础。
- 保留员工现有原生环境、工具和权限，不恢复逐次审批以满足过时测试。
- 在独立于部署目录的现有工作副本 `C:/Users/lihan/Documents/ChatGPT/duduopc/dudu-opc` 修改；分支 `fix/live-engineering-loop-20261130`。
- 二狗不扩展业务功能；已有联系人、收件箱和文档行为纳入交叉回归。
- 测试使用临时 SQLite 与 CI 的一次性加密测试值；实机检查不修改原有业务工单。
- 每项独立修改单独提交；只有回归通过的提交才更新实机，保留回退版本。

## Review Focus

- 普通聊天遇到二狗未配置或专属能力故障，仍能到达大嘴并回复：归任务 3 的故障隔离测试。
- 执行中补充与完成后续办不能混为同一种重派：归任务 4 的实机方向调整场景。
- 同一员工忙时收到新任务，原消息不能丢失或无限重试：归任务 4 的并发与排队场景。
- 已自动允许的派工不应重新要求审批，也不能破坏恢复与审计：归任务 1。
- 员工异常必须可追到具体请求；老板收到可理解的状态：归任务 2、4。

## 任务 1：校正回归契约并完成代码基线

**Files:** `backend/tests/feishu/test_dispatch_recovery.py`，以及扩大基线实际发现的测试文件。

**Interfaces:** 消费 `TeamBridge.handle(path)` 的真实结果、`Approval` 与 `Event` 记录、`feature_tasks.session_for(...)` 的供应商解析。测试要验证派工只发生一次与结果归属，不能只盯旧审批行是否被消耗。

- [ ] 保存团队/飞书扩大回归结果，按产品、过时测试、环境三类记录每个失败。
- [ ] 对四个审批行断言失败核对 `79777aa` 前后行为，对三个 `synthetic` 模型失败核对测试的原生员工开关与供应商设置。
- [ ] 修正过时夹具及断言，保留真实原生启动和审批路径的独立覆盖；产品缺陷另立可复现用例，不以改断言掩盖。
- [ ] 执行 `pytest tests/feishu/test_dispatch_recovery.py tests/team/test_collaboration.py -q`，确认新旧允许路径和恢复均被覆盖。
- [ ] 独立提交，记录准确通过/失败数量。

## 任务 2：修复已查明的续办契约及异常定位缺口

**Files:** `backend/app/team/mcp_server.py`、`backend/app/team/prompt.py`、`backend/app/team/bridge.py`；测试归 `backend/tests/team/` 的相应契约与桥接文件。

**Interfaces:** `PROGRESS_REVIEW` 的 JSON Schema 与 `progress_review.review(db, previous, supplied)` 一致；`TeamBridge.handle(path)` 保持既有响应格式，但未预期异常有包含 turn/tool 标识的本机堆栈记录。

- [ ] 先写并运行失败用例：最小合法续办说明 `{"decision":"continue"}` 被模型工具契约接受；提供过期回合仍由执行器拒绝。
- [ ] 对齐工具定义与提示词，不改变员工执行能力及既有防止无进展重派的行为。
- [ ] 故障注入到真实桥接执行的下游，确认目前只有 `team_error` 而缺失诊断记录；新增测试应因此失败。
- [ ] 增加异常日志并验证响应仍可被模型读取，不增加新审批。
- [ ] 分别运行对应局部测试及团队交叉回归，每个独立修复单独提交。

## 任务 3：检查并隔离二狗能力对主流程的影响

**Files:** 首先检查 `backend/app/feishu/ingress.py`、`worker.py`、`employee_assignment.py`、`backend/app/team/feishu_assignment.py`；测试扩展 `test_steward_conversation_routing.py`、`test_feishu_dispatch_scope.py`。

**Interfaces:** 已绑定的大嘴普通会话保留老板原文、引用与附件；专属飞书资源准备通过既有 `feishu_assignment.resolve(...)` 返回任务能力，纯本地任务无需成功加载无关的联系人/文档配置。

- [ ] 写交叉场景：普通问候、纯本地派工、文档命令、旧任务引用，分别配合未配置二狗和专属设置读取失败。
- [ ] 先运行验证；只有复现的错误才改实现。若入口或能力装配耦合确认为根因，按职责提取小函数/模块，保持现有显式命令兼容。
- [ ] 检查员工实际工具清单和原生参数前后无收束。
- [ ] 运行飞书、团队与员工资源交叉回归；独立提交。

## 任务 4：实机循环与老板使用体验验收

**Files:** 测试证据保存在本轮忽略目录；新增问题的产品测试文件及修改位置在复现后写入本计划的后续迭代条目。

**Interfaces:** 飞书真实输入 → 网关事件 → 大嘴回合 → 工单/员工原生会话 → 文件/结果 → 飞书原消息下汇报。每个阶段用真实编号关联。

- [ ] 先完成聊天、Jensen 简单文件任务、查进度、完成后修改的基线场景，观察所有阶段并记录耗时。
- [ ] 扩展执行中调整、连续消息、两个员工、取消与改派、问题回复、部分失败和长答复附件。
- [ ] 出现新故障，保存证据、建立单一根因假设和失败测试，把具体实现任务追加到计划，再修复和回归。
- [ ] 记录老板体验缺口：重复通知、无结果回传、问题上抛、交付不可用、跨天任务关联与恢复。优先修主流程；新增独立产品功能作为建议，不混入本轮修复。
- [ ] 更新实机前核对无非测试任务执行，记录当前提交/配置及回退方式，部署已验证提交。
- [ ] 重启后重跑主流程；核心场景连续两轮通过，原生能力与二狗兼容检查通过。
- [ ] 完整后端、前端及相关 Windows 检查后作一次独立整体审阅；只在设计停止条件满足时结束。

## 初始验证记录

- 主流程精选：70 passed、7 failed，共 77 项；失败均在 `test_dispatch_recovery.py`，待任务 1 分类。
- 新工作副本前端：502 passed、3 文件因未安装依赖无法启动。
- 当前实机目录前端：509 passed、0 failed，证明上述 3 项为工作副本依赖问题。
- 团队/飞书扩大回归正在运行，未完成前不作通过结论。

## 实施记录

- Ruling: 沿用已经与实机分开的工作副本并建立修复分支，不再创建第二层 worktree。理由：用户确认的方案已明确工作目录，部署目录保持独立；若判断错误，影响是需要搬迁未部署改动，不影响实机数据。
- Ruling: 在本会话逐项实施，结束时做独立整体审阅。理由：改动依赖同一套状态与实机证据，不拆成并行实现；风险是作者盲点，由回归与最终独立审阅补足。
