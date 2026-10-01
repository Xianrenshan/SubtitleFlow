# 分阶段批量处理（阶段派活）技术方案与实施拆分

- 分支：`feature/staged-batch`（已从 `main` 切出）
- 日期：2026-10-01
- 状态：**待实施**。本文档是行为规格的最终对齐版，实施时不得偏离第 2 节。
- 交付对象：开发 Agent。按第 4 节步骤顺序执行，每步校验通过再进入下一步，每步一次提交（中文提交信息，风格参照 `git log`）。

## 0. 阅读须知（红线，摘自 AGENTS.md）

1. 每步完成必须 `python -m pytest` 全绿；不许加 `xfail`/`skip` 凑绿。
2. 改任务生命周期：**先改 `docs/product-contracts.md`，再改代码，同步 `tests/test_task_lifecycle.py`**（本文档步骤 0 就是干这个的，不可跳过）。
3. 测试里不得调用真实 LLM API（monkeypatch `translate_online.send_llm_request` / `llm_adapter.litellm.completion`）；不得调用真实 `step2_whisper.run_whisper`（会加载模型）——monkeypatch 模块属性即可。
4. 不引入构建系统、前端测试框架、CI。前端验证靠启动服务人工/浏览器走查。
5. 本方案不新增任何 `config.json` 配置键（`tests/test_config_contract.py` 应始终绿）。
6. 密钥不落被跟踪文件。

---

## 1. 背景与用户工作流

流水线三段（`backend/pipeline/runner.py`）：语音识别（耗 CPU、离线）→ 翻译（调 LLM API、需联网、快）→ 字幕压制（极耗 CPU、离线、慢）。

用户批量工作的节奏：**把一批视频先全部识别（拔网线挂机）→ 人回来联网，批量翻译（很快）→ 批量压制（再次挂机）**。阶段之间由人主动推进，系统的职责是"支持在任意阶段边界停下、等下一次派活"。

关键有利条件：runner 的跳步逻辑（`runner.py:53-54`，"输出文件存在且非空即跳步"）使**文件产物本身就是进度**——"只跑某阶段"大部分场景天然成立，方案因此很薄。

## 2. 行为规格（已与用户对齐，不得偏离）

### 2.1 上传：两种模式

上传页加一个选择（默认第一项，即现状）：

- **上传并自动处理**：现状不变。上传完成 → `pending` → 全流程跑到 `success`。
- **仅上传**：上传完成 → 新状态 `uploaded`（"已上传"），躺进历史页，什么都不跑。消费者不取它。

### 2.2 派活规则（核心）

历史页卡片加勾选框，选中后工具栏出现四个按钮：

| 按钮 | 行为 | 跑完落位 | 前置检查（缺则拒绝该任务） |
|---|---|---|---|
| 识别 | 只跑 Step1+2（提示词+ASR） | `asr_done` | 源视频文件存在 |
| 翻译 | 只跑 Step3 | `translated` | 英文字幕产物存在 |
| 压制 | 只跑 Step4 | `success` | 中文字幕产物存在 |
| 完整流程 | Step1→4 连续跑 | `success` | 源视频文件存在 |

- **只跑选中阶段，跑完即停**。不自动续跑、不自动补前置。
- **缺前置逐个拒绝**：勾 10 个派「翻译」，2 个没识别过 → 这 2 个不入队，接口返回拒绝原因，前端弹提示；其余 8 个照常入队。
- **活跃任务（uploading/pending/processing）不可派活**，拒绝。
- **重复派同一阶段 = 重跑该阶段**：入队前清掉该阶段旧产物文件（必须做，否则跳步逻辑会把它当已完成直接跳过、变成假跑）。**不清下游产物**（用户自己保证先后顺序；已知取舍：对已翻译的任务重点「识别」后，旧中文字幕/旧成品视频仍在、仍可下载，等用户下次派「翻译」「压制」时自然被覆盖刷新）。
- **「完整流程」遇已有产物续跑**（跳步逻辑天然如此，与"上传并自动处理"一致）；彻底重做走历史页现有「重新制作」按钮（保持原语义：全清 + 重跑，内部可改为调派活逻辑，外部行为不变）。

### 2.3 状态机（6 态 → 9 态）

```
uploading ──► pending ──► processing ──► success / failed
    │             ▲    ▲      │
    │             │    │      ├──► asr_done   （识别完成，休眠）
    │             │    │      └──► translated （翻译完成，休眠）
    │             │    │
    │             │    └── 派活（识别/翻译/压制/完整流程）：清阶段产物后入队
    └─ 仅上传模式 ──► uploaded（已上传，休眠）
                     │
                     └── 派活后进入 pending

cancelled：仍只作用于 uploading / pending / processing（休眠态没在跑，无需取消）
failed / cancelled：仍是可派活的休眠态（重点某阶段即重试）
```

九态分三类：
- **活跃**：`uploading` / `pending` / `processing` —— 可取消、不可派活、不显示下载按钮
- **休眠**（可派活）：`uploaded` / `asr_done` / `translated` / `failed` / `cancelled` / `success`
- **终态**（历史语义不变）：`success` / `failed` / `cancelled`（`success` 也可再派活，如重点「压制」换配置重烧）

### 2.4 界面行为

**处理中心（主页大卡）是进度主战场，全量复用现有 UI：**
- 从历史页派活成功后：立即切到主页，显示大圆盘（步骤条、百分比、已用/预计时间、`[n/N]` 角标、角标弹窗、停止按钮），跟现在完全一样——哪怕本次只跑一个阶段。
- 角标 `[n/N]` 的 N = 本次派活的任务数（"执行组"），语义沿用现有批次角标契约。
- 刷新恢复：派活时整组共享一个 `run_group_id`，恢复时凭它拉回整组（含已结束成员），N 不缩水。
- 新增两个阶段完成面板：整组到 `asr_done` / `translated` 后，大卡显示"✅ 识别完成，去历史页派下一阶段"（现在只有成功/失败/取消三种面板，休眠态会空白）。
- 运行翻译阶段时步骤时间线复用现有五步条；"⚡ 检测到外部字幕，已跳过语音识别"这句文案改为中性："已沿用已有字幕，跳过语音识别"（分阶段续跑时它不是外部字幕）。

**历史页：**
- 卡片勾选框 + 工具栏（全选 + 四个派活按钮，按钮文案带联网提示：「翻译 · 需联网」「压制 · 无需联网可挂机」等）。
- 状态筛选 tabs 与状态标签补三个：已上传 / 识别完成 / 翻译完成。
- 同步显示派活后的状态变化（现有 5 秒轮询，不显示百分比——现状保持）。

**下载（与状态解耦，产物在就能下）：**
- 活跃态（uploading/pending/processing）不显示下载按钮——现状保持。
- 休眠/终态：按产物路径显示按钮。识别完成 → 英字幕；翻译完成 → 中英字幕+元数据；成功 → 全套+成品视频。
- 后端下载端点改为**只按文件存在性放行**（去掉 `status != "success"` 拦截），文件不存在 404。
- 阶段产物**完成即写库**（`output_en_srt` 等 DB 字段在阶段结束时立刻写，不再等到整条流水线结束），列表/详情接口透出。

### 2.5 明确不做的事

- 不做自动清理相关改动（`backend/utils/file_cleaner.py` 是死代码、从未启动，保持原样；`delete_old_tasks` / 一键清理只认 success/failed，休眠态天然不被清）。
- 不为"上传外挂字幕"做任何特殊处理（用户不用）。
- 不做全局"阶段模式"开关（派活是任务级属性，多个批次/阶段可共存于队列）。
- 不引入前端框架/构建/CI。

## 3. 技术设计

### 3.1 数据模型

`backend/models.py`：

- `TaskStatus` 增加：`UPLOADED = "uploaded"`、`ASR_DONE = "asr_done"`、`TRANSLATED = "translated"`。
- `TaskDB` 增加两列：
  - `phase = Column(String, default "full")` —— 消费者取到任务后按它决定 `stop_after` 与终态。取值 `asr / translate / burn / full`。历史行缺省即 `full`，向后兼容。
  - `run_group_id = Column(String, nullable=True)` —— 执行组号。**入队是写它的唯一时机**：自动模式入队 = `batch_id`；派活入队 = 新 uuid。
- `TaskResponse` 增加：`phase: str | None`、`output_video_path / output_zh_srt / output_en_srt / output_meta: str | None`（详情接口透出产物路径，供前端下载按钮判断）。

`backend/database.py` `init_db()` 迁移：仿 `batch_id` 的写法（`database.py:15-23`），追加两条 `ALTER TABLE tasks ADD COLUMN phase VARCHAR` / `ADD COLUMN run_group_id VARCHAR`，异常吞掉。

### 3.2 后端模块改动

**`backend/pipeline/artifacts.py`（新建，小模块）**：把 runner 里"由 original_filename 推导安全文件名与产物路径"的逻辑（`runner.py:17-50`）抽成 `expected_artifacts(task_row) -> dict`（含 `output_dir / en_srt / zh_srt / meta / video` 路径与存在性）。runner 与派活 API 共用，**避免第三份命名逻辑**（文件名即接口，见 AGENTS.md）。runner 改为调用它，行为不变。

**`backend/pipeline/runner.py`**：
- `run_pipeline(..., stop_after: str | None = None)`。`"asr"`：Step2 完成后提前 return；`"translate"`：Step3 完成后提前 return；`None`/`"burn"`/`"full"`：跑完。
- 阶段产物**即时写库**（runner 已 import `update_task`）：Step2 完成后 `output_en_srt=...`；Step3 完成后 `output_zh_srt=... output_meta=...`。这样中途失败时已完成阶段的产物仍可下载。
- 提前返回时 `progress_callback("阶段完成", 100, 0, None, force=True)`，返回 dict 附 `"stage_completed": "asr"|"translate"|None`。

**`backend/tasks.py`**：
- `start_pipeline` 从任务行读 `phase`（缺省 `full`），映射 `stop_after`：`asr→"asr"`、`translate→"translate"`、`burn`/`full`→`None`。
- 成功分支按 phase 写终态：`asr→(status="asr_done", current_step="识别完成")`、`translate→(status="translated", current_step="翻译完成")`、其余 → 现状 `success`。`progress` 一律 100。产物路径照常写库。
- `consumer_loop` 不动（仍只取 `pending`，串行、失败隔离——契约不变）。

**`backend/database.py`**：
- `mark_upload_pending(task_id, path, size, target_status="pending", current_step="排队等待处理")`：加参数。仅上传模式翻转为 `uploaded`，`current_step="已上传，等待派活"`。状态守卫语义不变（只从 `uploading` 翻转）。
- `cancel_task` 的可取消集合（`database.py:112`）**保持** `uploading/pending/processing` 三态不变。
- `get_all_tasks` 加 `run_group_id` 过滤参数（仿 `batch_id`，`database.py:132`）。

**`backend/api/upload.py`**：
- `register-batch` 请求体加 `mode: "auto" | "upload_only"`（默认 `auto`，响应不变）。
- 简单上传 `/upload` 加 query `mode`；分片 `init` 请求体加 `mode` 并写入 meta，`complete` 读取。上传完成翻转时按 mode 传 `target_status`。

**`backend/api/history.py`（派活端点，放这里或 task.py 均可，建议 history.py）**：

```
POST /api/tasks/dispatch
body: {"task_ids": [...], "stage": "asr" | "translate" | "burn" | "full"}
resp: {"run_group_id": "...",
       "dispatched": [task_id, ...],
       "rejected": [{"task_id", "filename", "reason"}, ...]}
```

逐任务处理，任何单个拒绝不影响其他任务：
1. 状态 ∈ 活跃三态 → 拒绝 `reason="active"`（中文文案前端拼）。
2. 前置检查（用 `artifacts.expected_artifacts` 按文件存在性判断）：
   - `asr`/`full`：源视频 `input_video_path` 存在，否则 `reason="no_source"`；
   - `translate`：`en_srt` 存在，否则 `reason="no_transcript"`；
   - `burn`：`zh_srt` 存在，否则 `reason="no_translation"`。
3. 清本阶段旧产物（文件删除 + 对应 DB 产物字段置空）：
   - `asr` → 删 `en_srt / en_txt / words.json`；
   - `translate` → 删 `zh_srt / meta`；
   - `burn` / `full` → 不清（runner 本就先删旧视频再烧）。
4. 入队：`status="pending"`、`phase=stage`、`run_group_id=本次组号`、`error_message=None`、`progress=0`、step 计时字段清空、**`created_at` 不动**（执行顺序 = 提交顺序的契约继续成立，勾选顺序不改序）。

`GET /api/tasks` 响应每项加 `phase`、`run_group_id`；query 加 `run_group_id`。

**`backend/api/task.py`**：详情响应补产物路径与 phase 字段。

**`backend/api/download.py`**：`download.py:54` 的 `task.status != "success"` 拦截删掉，改为仅按 `type_map` 路径 + 文件存在性放行（前端负责活跃态隐藏按钮，后端保持宽松；下载到半成品文件的风险由前端按钮隐藏规避——个人工具的刻意取舍，写入契约）。

**`backend/api/history.py` `reprocess`**：行为不变（全清 + pending）。内部可选改调派活公共函数，外部契约不动。

### 3.3 前端改动

**`frontend/templates/upload-tab.html`**：
- 上传区加模式单选：「上传并自动处理（默认）」/「仅上传」。
- 新增阶段完成面板：`task.status === 'asr_done' || task.status === 'translated'` 时显示"✅ 本组识别完成/翻译完成，请在历史页勾选后派下一阶段"。

**`frontend/js/modules/useUpload.js`**：
- 终态判断重构（4 处：第 33/333/365/381 行附近）：`const isActive = t => ['uploading','pending','processing'].includes(t.status)`；`allDone = batchTasks.length > 0 && batchTasks.every(t => !isActive(t))`；`currentBatchIndex` 的 completed 过滤同步改 `!isActive`。对现有 6 态等价，对新状态免疫。
- 新增 `loadRunGroup(runGroupId)`：`GET /api/tasks?run_group_id=...&page_size=1000` → 按 `created_at` 升序填 `batchTasks` → `startPollingAll()`。供派活后与恢复时使用。
- `restoreTasksAndPoll`：活跃任务的 `run_group_id` 非空则按组拉取（去重）；为空退化现有 batch_id 路径（兼容老数据）。

**`frontend/js/app.js`**：
- 装配 `dispatchAndFocus(taskIds, stage)`：调派活 API → 有 dispatched 则 `uploadModule.loadRunGroup(run_group_id)` + `activeTab.value='main'`；弹 ElMessage 汇总（"已派活 N 个；M 个被拒绝：xxx 未识别"）。注入 `rootState` 供历史页用。**不要**在 useHistory 里 import useUpload（两个 composable 无共享实例，必须在 app.js 装配层接线）。
- 挂载恢复查询（`app.js:249`）不动：`pending/processing` 会被捞起，`restoreTasksAndPoll` 内部按组还原。

**`frontend/templates/history-tab.html` + `frontend/js/modules/useHistory.js`**：
- 卡片加 `el-checkbox`（存 `selectedIds`），工具栏加全选 + 四个派活按钮（调 `dispatchAndFocus`）。
- 状态筛选 radio 与状态 tag 映射补：`uploaded`→已上传、`asr_done`→识别完成、`translated`→翻译完成。
- 下载按钮块（`history-tab.html:16`）：去掉 `status === 'success'` 外层门槛，改为"非活跃态 && 产物路径存在"逐个显示；「裁剪」入口仍仅 success（裁剪依赖成品视频，保持）。

**文案**：`app.js` `updateSteps` 里"检测到外部字幕"改为"已沿用已有字幕，跳过语音识别"。

## 4. 实施步骤拆分（顺序执行，每步校验通过再继续）

### 步骤 0：契约先行

- **改动**：只改 `docs/product-contracts.md`，不动代码。新增/修订条目：
  1. 状态机图补 9 态与三分类（活跃/休眠/终态）；
  2. 「派活」整节：规则表（2.2）、逐个拒绝、重复派活清本阶段产物、不清下游的已知取舍、「完整流程」续跑语义、created_at 不改序；
  3. 「仅上传」模式与 `uploaded` 状态；
  4. 「产物下载与状态解耦」：即时写库、按文件放行、活跃态前端隐藏；
  5. 执行组 `run_group_id` 与角标 `[n/N]` 语义沿用；
  6. 明确不改动：cancel 三态集合、失败隔离、重新制作、自动清理（死代码）。
- **校验**：文档通读自洽（状态清单、动作×前置矩阵无矛盾；与既有「批量提交与角标」一节不冲突）。
- **提交**：`契约：任务阶段派活——9 态状态机、派活规则与产物下载解耦`

### 步骤 1：数据模型与迁移

- **改动**：`backend/models.py`（枚举 + 两列 + TaskResponse 字段）、`backend/database.py`（init_db 两条 ALTER、`get_all_tasks` 加 run_group_id 过滤）。
- **校验**：`python -m pytest` 全绿（纯增量，不应有任何破坏）；新增测试：`init_db` 后新列存在；手工建一张缺列旧表再跑 `init_db`，断言 ALTER 补列成功（仿 batch_id 迁移测法，若无先例则新建 `tests/test_stage_dispatch.py` 承载）。
- **提交**：`数据模型：任务增加 phase 与 run_group_id，状态枚举补三个休眠态`

### 步骤 2：runner 阶段停止与产物即时写库

- **改动**：新建 `backend/pipeline/artifacts.py`；`runner.py` 改用它推导路径（行为不变）+ `stop_after` 参数 + 阶段产物即时 `update_task`。
- **校验**：新增测试（建议 `tests/test_stage_pipeline.py`）：monkeypatch 各 step 模块属性（**绝不调真 `run_whisper`**），断言：`stop_after="asr"` 时 step3/step4 未被调用且 `output_en_srt` 已写库；`stop_after="translate"` 时 step4 未被调用；无 `stop_after` 行为与旧测试一致（现有 runner 相关测试全绿即证）。
- **提交**：`runner：支持按阶段提前收尾，阶段产物完成即写库`

### 步骤 3：任务层阶段终态映射

- **改动**：`backend/tasks.py` `start_pipeline` 读 phase → stop_after → 终态三元组（asr_done/translated/success）。
- **校验**：新增测试：phase=asr 跑完落 `asr_done` 且 current_step="识别完成"；phase=translate 落 `translated`；phase 缺省/full 落 `success`（回归）；phase=burn 落 `success`。
- **提交**：`任务层：按 phase 映射阶段终态，识别/翻译可独立收尾`

### 步骤 4：派活 API 与仅上传模式

- **改动**：`backend/api/history.py` 新增 `POST /api/tasks/dispatch`（含前置检查、清产物、入队、组号）；`backend/api/upload.py` mode 贯穿（register-batch / upload / init / complete）；`backend/database.py` `mark_upload_pending` 加 target_status；`GET /api/tasks` 响应与过滤加字段。
- **校验**：`tests/test_stage_dispatch.py`（或并入 test_task_lifecycle.py）覆盖：
  1. 正常派活：状态翻转 pending、phase/run_group_id 写入、created_at 不变（顺序保持）；
  2. 缺前置：无 en_srt 派翻译 → rejected(no_transcript)；无 zh_srt 派压制 → rejected(no_translation)；源视频没了派识别 → rejected(no_source)；
  3. 活跃任务派活 → rejected(active)；
  4. 重复派翻译：tmp_path 预置旧 zh_srt/meta → 断言被删、DB 字段置空；派识别清 en 三件套且**不动** zh；
  5. 仅上传：complete 后落 `uploaded` 而非 pending，消费者不取它（可断言 `get_oldest_pending` 不返回）；
  6. 回归：自动模式上传完成仍落 pending。
- **提交**：`API：阶段派活端点与仅上传模式，缺前置逐个拒绝`

### 步骤 5：下载解耦与字段透出

- **改动**：`backend/api/download.py` 去状态拦截；`backend/api/task.py` 详情补产物路径/phase；`backend/api/history.py` 列表项补 phase/run_group_id。
- **校验**：新增测试（tmp 文件 + FastAPI TestClient，项目内已有 API 测试先例可参照）：休眠态 + 文件在 → 200；文件不在 → 404；success 老路径回归 200。
- **提交**：`下载与状态解耦：产物在即可下，列表透出阶段字段`

### 步骤 6：前端——上传模式、处理中心与恢复

- **改动**：`upload-tab.html`（模式单选 + 阶段完成面板）、`useUpload.js`（isActive 重构 4 处、loadRunGroup、restoreTasksAndPoll 按组）、`app.js`（dispatchAndFocus 装配 + skippedWhisper 文案）。
- **校验**：`python -m pytest` 仍全绿（前端无自动化，守住后端不回退）；启动 `python run.py` 浏览器走查：① 切「仅上传」传 1 个小视频 → 历史页出现"已上传"，主页不进大卡；② 自动模式回归：传 1 个小视频 → 大卡照旧跑全流程；③ 刷新页面 → 活跃任务恢复正常显示、角标不缩水；④ console 无报错。
- **提交**：`前端：仅上传模式、执行组恢复与轮询终态重构`

### 步骤 7：前端——历史页勾选派活

- **改动**：`history-tab.html`（勾选框、工具栏四按钮、状态 tag/筛选、下载按钮解耦）、`useHistory.js`（selectedIds 状态）。
- **校验**：浏览器走查：① 勾 2 个"已上传"派「识别」→ 自动切主页大卡、角标 `[2/2]` 起步、弹窗逐行状态；② 对没识别的点「翻译」→ 弹"尚未识别"提示、不入队；③ 识别完的组再派「翻译」→ 跑完历史页变"翻译完成"、此时能下英/中字幕；④ 派「压制」→ 跑完变"成功"、全套下载；⑤ 排队中点「停止」→ 变"已取消"，可再派活；⑥ console 无报错。
- **提交**：`前端：历史页勾选派活与产物下载解耦`

### 步骤 8：收尾与全量验收

- **改动**：`AGENTS.md` 任务生命周期一节的"状态共 6 个"改 9 个并补一句派活；核对 `docs/product-contracts.md` 与实现无漂移。
- **校验**：
  1. `python -m pytest` 全绿（184+ 新增）；
  2. 状态枚举清扫：`grep -rn "success', 'failed', 'cancelled'" frontend/js` 应为 0 处（已重构）；`grep -rn "asr_done\|translated\|uploaded" backend frontend/js` 抽查每处语义正确；
  3. AGENTS.md 验收标准 1–6 逐条核对（本方案不涉及配置键，标准 2 天然满足）；
  4. 真机三段式人工验收（识别→断网挂机→联网翻译→压制）留给用户执行——Whisper/ffmpeg 效果无法自动化（AGENTS.md 明示）。
- **提交**：`收尾：文档同步与状态枚举清扫`

## 5. 新增测试汇总（分散到各步）

| 文件 | 覆盖 |
|---|---|
| `tests/test_stage_dispatch.py`（新） | 迁移补列、派活全规则矩阵、仅上传模式、下载解耦 |
| `tests/test_stage_pipeline.py`（新） | runner stop_after、阶段产物即时写库、终态映射 |
| `tests/test_task_lifecycle.py`（扩展） | 派活入队走消费者、休眠态不被 cancel/清理误伤、失败隔离在新 phase 下仍成立 |

## 6. 风险与坑（实施时逐条自查）

1. **状态枚举传染**是本方案最大风险。已知全部位置：前端 `useUpload.js` 4 处终态数组、`app.js:249` 恢复查询、`history-tab.html` 状态 tag/筛选、`app.js` watch(task) 计时停止逻辑（`asr_done/translated` 需归入"停表"分支）；后端 `database.py:101`（清理，不动）、`database.py:112`（cancel 三态，不动）、`download.py:54`（本方案删除）。
2. **跳步逻辑与派活清产物必须配套**：不清旧产物 → 跳步 → 假跑。派活端点与 runner 的路径推导必须共用 `artifacts.py`，禁止再抄一份文件名逻辑。
3. **测试红线**：monkeypatch step 模块，不真调 Whisper / LLM / ffmpeg。
4. **`created_at` 千万别动**：它是队列顺序、角标序号、恢复排序的共同根基。
5. **processing 中下载半成品**：由前端隐藏按钮规避（刻意取舍，契约已写）。
6. 大卡在休眠组跑完时空白 → 步骤 6 的阶段完成面板必须做，否则用户以为卡死。

## 7. 总验收清单

- [ ] `python -m pytest` 全绿，无新增 xfail/skip
- [ ] `docs/product-contracts.md` 先行更新且与实现一致；`test_task_lifecycle.py` 同步
- [ ] 前端把 `asr_done/translated/uploaded` 当休眠态正确显示；轮询会停；刷新能恢复执行组
- [ ] 下载只看文件存在；活跃态无下载按钮
- [ ] 现有两条老路径无回归：单文件「上传并自动处理」全流程、「重新制作」全清重跑
- [ ] AGENTS.md 其余验收标准逐条过
