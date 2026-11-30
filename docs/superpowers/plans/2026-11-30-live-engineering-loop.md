# Dudu 实机工程测试实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 让当前运行版 Dudu 的飞书聊天、派工、原生执行、反馈与调整流程达到设计方案中的实机验收条件。

**Architecture:** 保留现有 Suparagent 底座和员工原生执行。先建立可信的回归与故障证据，再针对已证实的根因修改；外部飞书能力不得阻断无关的主流程。

**Tech Stack:** Python 3.14、FastAPI、SQLAlchemy、SQLite、Codex App Server、飞书网关、Next.js/React。

**Spec:** `docs/superpowers/specs/2026-11-30-live-engineering-loop-design.md`。用户已于本轮确认“按方案实施”，并要求补充老板使用体验方面的考虑。

## 当前状态（2026-11-30 23:52）

工程循环仍在进行，尚未达到停止条件。下方按时间保留的记录包含旧状态，以本节及末尾的新记录为准。

- 产品修复、测试夹具与独立提交已完成至 `89dcd77`；远端修复分支此前为 `4a893b1`，后续提交准备推送。草稿 PR #2 未合并。
- 实机为 `2a90004`，健康正常；最新只读检查无活动工单或运行回合。尚未部署负向工单引用修复 `1ed6748`。
- CI run `46452074745`（头 `4a893b1`）：SQLite 全量 5722 passed、65 skipped、6 warnings、16 subtests passed。PostgreSQL 全量 5640 passed、3 failed、144 skipped、6 warnings、16 subtests passed。
- PostgreSQL 三项失败均来自本轮新增的 SQLite 第二写入者测试：错误打开了 SQLite 文件而主会话实际在 PostgreSQL。`89dcd77` 仅将这三个并发子场景限定到 SQLite；普通派工、基线和回执路径继续验证两种数据库。对应 SQLite 两模块 8 passed，新的 PostgreSQL CI 尚待执行。
- 安装版 Codex 的组合回归为 722 passed、1 failed、2 skipped。唯一失败发生在员工原生进程启动，原异常先前未保留，原因仍未知；单独重跑通过，含前序飞书模块的 224 项也通过。`66be1fe` 增加有界的测试诊断，不改解析路径、权限或重试；独立复核 1 passed。
- 实机已有 C01、C03、C05、C06、C07、C08 证据；C02、C04 的故障及修复见下方。C09 及后续尚未发送；当前截图为 Windows 登录画面，已请用户解锁。
- 待完成：新 CI、第二次独立审阅、未覆盖的实机场景及核心连续两轮、最终版本空闲重启与回归。Windows 历史全量失败仍单列，不能用 Linux CI 代替 Windows 全量通过声明。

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

## 任务 5：老板可见的派工原文与大嘴补充

**新增用户要求：** 大嘴不能越权指定员工工具与环境；允许语言补充，补充与实际传达内容必须让老板看到。

**Files:** `backend/app/services/assignment_context.py`、`backend/app/team/jobs.py`、`backend/app/team/prompt.py`、`backend/app/feishu/lead_chat.py`；扩展 `backend/tests/team/test_scoped_steward_dispatch.py`、`backend/tests/feishu/test_lead_chat.py`。

**Interfaces:** 以记录的老板 `original_text` 与实际工单 `brief` / 员工输入为依据生成派工说明，不另让模型重述。原文与补充明确标识。飞书回执使用真实已提交的工单数据。

- [ ] 审阅现有 `employee_input`、`owner_request` 与派工回执，确定补充和实际执行参数的来源。
- [ ] 先写失败测试：派工后老板能看到实际原文和补充；长文有完整版本；多个员工的传达不混淆。
- [ ] 先写失败测试：老板未要求只读、指定工具或收紧环境时，大嘴的自拟参数/补充不改变员工现有执行能力；老板明确要求保留。
- [ ] 实现可核对的派工说明与必要的参数纠正，保持员工自主执行；运行相关局部及交叉回归。
- [ ] 实机派工，逐一比较飞书展示、数据库记录与员工实际输入；独立提交并纳入任务 4 的连续两轮验收。

## 初始验证记录

- 主流程精选：70 passed、7 failed，共 77 项；失败均在 `test_dispatch_recovery.py`，待任务 1 分类。
- 新工作副本前端：502 passed、3 文件因未安装依赖无法启动。
- 当前实机目录前端：509 passed、0 failed，证明上述 3 项为工作副本依赖问题。
- 团队/飞书扩大回归正在运行，未完成前不作通过结论。
- 扩大基线完成：653 passed、31 failed、2 skipped、3 warnings，耗时 402.26 秒。失败清单由 `.pytest_cache` 与本轮输出保留；其中旧审批及供应商夹具问题已经开始校正，其余待分析。
- 任务 1 的恢复/桥接局部组：50 passed。校正旧审批消耗断言、补上测试模型的续办说明、将旧文件工具用例明确设为旧执行方式。
- 任务 2 的三个新增用例先得到 3 failed，原因分别为续办工具 schema 过严（两项）与缺少异常日志（一项）；修正后相关组 61 passed。
- 扩展到 `test_delegation.py` 的一组得到 82 passed、2 failed；两项在原始基线中也失败：`test_lead_clarifies_question_in_place`、`test_steward_receives_verified_document_or_actual_scope_error[blocked_after_write]`，尚未处理，不宣称团队全组通过。
- 实机 C01：飞书消息已进入 thread 18 / turn 388，`deepseek-flash` 成功返回“老板，我在，C01收到”，网关最终回执 state=sent。测试使用当前未修改的实机版本。
- 实机 C02：thread 18 的 turn 389 派给 Jensen，员工 turn 390 在 thread 71 用原生 PowerShell 写出 `C:/Users/lihan/Desktop/AAC_Omni/Dudu实机测试/C02.txt`，实际内容为 `C02` 与 `37+58=95`。job 164 / 工单 46 被平台误标为 `verification_blocked`；turn 391 两次返工均得到 `team_error`。
- C02 同时暴露出两个问题：原生验收忽略 task/role 范围、统一按岗位根目录读文件；终端写文件又没有 `fileChange` 回执，读到文件仍被拒绝。首个修复补上独立的 `host_readback` 证据；独立审阅后进一步按真实范围定位，并在员工启动前记录文件基线，区分本轮新建/更新、原有未变、来源未知和文件缺失。
- C02 返工根因通过 `test_local_rework_with_feishu_capabilities_preserves_prior_job` 复现：`previous` 原本是 AgentJob，随后被飞书资源字典覆盖，读取 `.status` 触发 AttributeError。已改用独立的 `previous_pin`。
- 取消大嘴擅自通过 `read_only` / `inspection` 降低员工执行档位的测试：先得到 2 failed、1 passed，修正后相关组 21 passed；员工原有档案权限与老板会话的显式设置保留。
- 派工回执新增测试先得到 2 failed，覆盖正在执行与很快完成两种情况；现与原生验收、返工等相关组合计 40 passed。

## 已复现的追加迭代

- [x] `f84bf4c`：分离返工的工单对象与飞书资源字典；覆盖 `tests/team/test_native_rework.py`。
- [x] `8d205ff`：原生文件交付以主机实际读回验证，支持任意写入工具；覆盖 `tests/team/test_work_verification.py`，缺失文件仍判未交付。
- [x] `52605c5`：大嘴的分类不改变员工执行档位；覆盖 `tests/team/test_employee_dispatch_mode.py`。
- [x] `24f9870`：首次派工回执包含实际保存的原话、传达和交付要求，快速完成仍展示；后续返工回执与多员工长文仍需独立审阅及实测。
- [x] 已完成 `f5db32c..24f9870` 独立审阅；审阅发现的问题已补失败测试并修正，仍须全量回归和实机验证。
- [ ] 重新执行 C02，要求实际文件、工单状态与飞书汇报一致，不再无必要返工。

## 实施记录

- Ruling: 沿用已经与实机分开的工作副本并建立修复分支，不再创建第二层 worktree。理由：用户确认的方案已明确工作目录，部署目录保持独立；若判断错误，影响是需要搬迁未部署改动，不影响实机数据。
- Ruling: 在本会话逐项实施，结束时做独立整体审阅。理由：改动依赖同一套状态与实机证据，不拆成并行实现；风险是作者盲点，由回归与最终独立审阅补足。

## 独立审阅后的修正与验证

- `29351b5`：大嘴的 read/read_document 提示不再去掉员工已配置的飞书文档写入工具。桥接清单回归 7 passed，保留旧显式资源契约。
- `428fbb6`：员工输入和老板回执共用 `dispatch_content` 记录。内容含原话历史、附件、大嘴补充、交付要求、后续补充和已有结果；原话不再经礼貌措辞改写。每个版本有独立送达去重，返工和新增员工也能展示。
- `4ff2242`：移除“查文件就设为只读”的旧提示；一般派工、私有交接和继承旧 inspection 要求都按老板目标处理，不要求员工必须使用文件工具。
- `d43f344`：原生文件验收按任务/岗位真实路径和启动前基线核对最终内容；既有文件仅记录为 observed，不能冒充本轮新增。老板明确的工作目录优先于大嘴猜测的 task 范围；改派可读取合法授权下的主机核验结果。
- `fd6aaed`：可选飞书能力发现失败时记录错误，让普通聊天和原生派工继续。已验证有/无二狗、专属设置读取失败下的普通消息转交；显式飞书任务仍按实际能力执行。
- `b445906`：续办进展判断也使用主机文件回执，防止终端写入的新结果被当作没有进展。
- `863dea0`：安装版 Codex + 本地 DeepSeek/GPT 模型接口的集成测试 1 passed，覆盖员工独立登录、原生会话保存、派工和网关恢复后结果仅送达一次。这不等于真实模型/真实飞书已通过。
- 扩大团队/飞书回归：693 passed、9 failed、2 skipped、3 warnings，361.44 秒。8 个失败是新增派工回执后的旧结果数量断言；1 个是测试读取后升级 SQLite 写事务的锁竞争。修正后对应派工、配置解耦、恢复、文档汇报和招人组 65 passed。
- 最终文件、续办和委派相关组 26 passed；聊天/改派/长文附件局部组 32 passed。日志保存在系统临时目录的 `dudu-*-regression.log`。
- 后端全量第一次在收集阶段因 Windows 缺少 SIGKILL/UnixStreamServer 中断，无全量通过结论。`8eee186` 给两个 Linux 专用测试加导入前跳过，保留 Linux CI 覆盖；Windows 全量重跑正在进行。
- 22:55 左右核对实机无活动工单和回合、无受版本控制文件的改动，备份任务与飞书数据库到工作区外层 `.tmp/live-backup-20261130`。使用既有组件停止/启动器，将实机 `l3-native-execution` 从 `f5db32c` 快进至 `600a678`，健康检查返回 ok。未修改登录与员工配置。可按旧提交回退代码；数据库不自动回滚，以免丢掉后续任务。
- 前端再次执行：509 passed、0 failed。Windows 生命周期和合成进程检查通过；历史清理/恢复脚本的功能检查通过，首次临时目录清理受环境权限影响，改用工作区临时目录重跑通过。
- C03 实机消息尚未发送：飞书窗口能读取，但自动操作无法激活窗口；已请用户恢复“大嘴”窗口。真实飞书新增场景与连续两轮验收仍未完成。
- Windows 后端全量重跑仍在进行，已出现其他模块失败，尚未分类；没有全项目通过结论。相关主流程局部回归和安装版 Codex 集成均通过。代码本地已提交，推送及 CI 状态待记录。

## 后续实机与全量结果

- `06f502e`：两个真实 SQLite 写入者复现了派工前保存文件基线、回执补录时的快照冲突。相关组 38 passed、安装版 Codex 集成 1 passed；空闲更新后健康正常。
- C03 PASS：工单 47 / job 166，老板 turn 392、员工 turn 393、汇报 turn 394。原话、大嘴补充、交付要求均与员工实际输入一致。员工保留 accept_edits；文件真实内容为 `37+58=95` 和 C03。主机识别为本轮新建，最终飞书可见。员工进程初始化约 6 秒，首次模型输出约 122.6 秒，完成约 154.2 秒；不能将这段等待归咎于派工没有发出。
- C04 FAIL：同一工单追加内容，job 168 / turn 396。员工正确保留旧内容并追加 `13*7=91，测试标记：C04`，平台却将原工作目录位置误换成 task 范围，误判文件缺失并派了 job 169 返工。根因：后续原话已经含文件名时，验收转换提前返回，未继承老板原先指定的位置。
- `d6bfeb4`：位置按老板消息先后解析，沿用原位置，老板明确改位置时以最新要求为准。两个方向的失败测试修正后，相关组 34 passed；空闲实机已更新，健康正常。
- C05 PASS：turn 397 查询工单 47，返回正在执行且无待批/提问；没有新增工单或员工执行。
- C06 PASS：老板 turn 400 取消工单 47 后续执行，job 169 / turn 399 为 cancelled，旧 root 167 最终完成，无新派工；已有文件保留。
- C07 PASS：job 171 / turn 403 在同一工单核对已有文件。主机证据 files_observed、change=unchanged，文件保持三行且 C04 行只出现一次；root 170 最终结果 state=sent。
- C08 PASS：两个独立工单 48、49，job 173、174 / turn 405、406，分别给 Jensen 和焊sir；两份岗位目录下的 C08.txt 都含本人的名字、C08 和 `8*9 = 72`。两位员工均为 accept_edits，主机识别为新建；root 172 汇总成功并已送达。
- `820ce42`：C07 大嘴口头说“只读模式”，实际权限仍是 accept_edits。派工工具回执新增实际 approval_mode，并要求分清“不改文件”的任务目标与权限模式；相关组 49 passed。空闲实机更新至包含该修复的 `2a90004`，健康正常，表述待实机复核。
- 草稿 PR：<https://github.com/lihan960222-sys/dudu-opc/pull/2>，目标分支 l3-native-execution，保持草稿、未合并。远端当前头 a06a439，之后的事务、位置和表述修复尚待推送。
- CI run 46445378024：SQLite 5701 passed、10 failed、65 skipped；PostgreSQL 5622 passed、10 failed、144 skipped。两组均有 16 个 subtests 通过，失败清单相同；服务启动、页面/API 同进程检查、桌面测试和 Linux 隔离检查通过。失败已分为审批夹具与平台夹具两组独立调查，不通过增加审批或缩减权限修测试。
- Windows 全量（启动于 600a678 代码，未含之后修复）：5405 passed、96 failed、196 skipped、19 errors、7 warnings，1828.29 秒。19 项错误均来自无符号链接特权的夹具；已确认的其他原因包括 POSIX 权限位/SIGKILL 假设、应用数据目录内的测试路径、未隔离的用户目录与部分旧契约。未将全部 96 项归为环境问题，也不作 Windows 全量通过结论。
- `9ca0daf`：中性卡片路径、短的真实授权路径及完整模拟对象，保留审批断言。三模块 23 passed；相关审批生产逻辑与 f5db32c 相同。
- `2a90004`：附件事件断言纳入实际字段，模拟用户目录与系统临时目录分开，原生 PATH 用可控的空/有工具夹具验证；三模块 53 passed、1 个真实 MXC 验收 deselected，未改生产权限。
- 另补“新任务与旧工单无关”的路由测试，4 个否定引用先失败；排除明确否定的文本编号后，保留真实正向引用校验，相关组 54 passed。该情形没有向实机发送错误消息。
- 本地修复及夹具已完成，准备再次推送并运行完整 CI。真实 C09 及后续场景尚未发送：屏幕变黑，已请用户唤醒；未把尚未发送的场景算作通过。
