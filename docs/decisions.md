# 决策记录（ADR）

记录对**需求或方案的阶段性判断**，不记录实现进度和 commit 历史。
每条写清：背景 → 决定 → 理由 → 代价 → 什么情况下重新评估。

实现细节放对应的方案文档（如 `bilibili-upload-plan.md`、`docs/product-contracts.md`），本文只放"为什么这么定"。

---

## ADR-001 B站 自动投稿走逆向网页端，且不做官方接入

- 日期：2026-12-18
- 状态：已落地（P0–P2 完成，立即 / 定时 / 合集三项均已真实投稿验证）

### 背景

需要把流水线产出的成品视频连同标题、简介、标签、分区、封面、定时、合集一起发到 B站。
B站 官方开放平台的「视频稿件投递」接口只对**法人**开放，入驻页明确写着「暂未开通个人开发者的申请入驻」，
个人 UP 主拿不到 `client_id` / `access_token`。官方另一条「唤起客户端投稿」同样要先入驻、报备 `biz_code`，个人同样无入口。

### 决定

1. 走**网页端逆向**：用本机保存的 `SESSDATA` + `bili_jct` 重放创作者中心的 HTTP 请求。
2. 参照 biliup（MIT）的实现思路自研薄客户端，不引入 biliup 作为依赖。
3. 发布层**挂在流水线外围**，不改 step1–4，也不改现有 9 态任务状态机。
4. 文案来源改为结构化文件 `output/<task_id>/<base>_publish.json`；**原 txt 版 SOP 保留不动**，新增 json 变体。
5. 分区数据内置静态全量表 + 允许手填 tid，不依赖运行时接口（推荐接口只给 5 条）。

### 理由

- 个人账号没有官方通道，逆向是唯一可行路径。
- 投稿字段（`add/v3`）多年稳定，社区工具持续维护，风险可控。
- 真正容易变的是分片上传协议，所以把 upos 三段式全部收口在一个函数里，坏了只改一处。

### 代价与已知风险

- `SESSDATA` 等同账号登录态，只存本机 `config.json`，任何接口都不回传明文。
- 非官方接口，B站 加签名或改字段时会表现为"投稿被拒"，没有正式兼容承诺。
- 高频投稿、重复标题会触发风控；非正式会员每日投稿数有限。
- 定时发布窗口为 **当前 +2 小时 ~ +15 天**（B站 客服 2026-03 口径）；`timing` 卡审核时会"到点没发"。

### 关键实测结论（避免重新摸索）

- 预上传是 `https://member.bilibili.com/preupload`，不是 `/x/vu/web/preupload`（后者 404）。
- 预上传必须 `profile=ugcupos/bup` 配 `upcdn=bda2&probe_version=20221109`；用 `ugcfx/bup` 会拿到旧 bucket，后续 `?uploads` 必 403。
- 预上传返回平铺 JSON（无 `data` 包裹），字段 `OK/auth/endpoint/upos_uri/biz_id/chunk_size`。
- upos 三段式鉴权头是 `X-Upos-Auth`；分片 eTag 兜底硬编码 `"etag"`（B站 不校验内容，传空串可能被拒）。
- 分区接口 `x/vupre/web/archive/typeid/v2` 返回扁平子分区，且只有 5 条推荐。
- 合集 `data.seasons[]` 是嵌套结构，每项里有 `season: {id, title}`，少解一层就返回空。

### 什么情况下重新评估

- B站 开放平台对个人开发者开放 → 立刻切官方通道，逆向层可整体退役。
- 分片协议或投稿字段大面积变动，维护成本超过收益 → 重新评估是否直接依赖 biliup。
- 出现因自动化投稿导致的账号风险事件 → 退回手动或半手动方案。

---

## ADR-002 B站 投稿的后续增强暂缓，按实际使用需要再提

- 日期：2026-12-18
- 状态：暂缓（不是废弃）

### 背景

核心链路（文案 → 弹窗 → 上传 → 投稿 → 定时 / 合集）已跑通并实测。剩下的是效率类增强。
用户明确表示：**不按计划表推进，等实际用起来觉得哪步麻烦再做**。

### 暂缓清单（按当时的价值判断排序，仅作备忘）

1. 批量投稿（勾选多条串行排队）与卡片上的发布记录展示 —— **已完成，见 ADR-004**
2. 广告段一键预填裁剪
3. 新 SOP 增加 `tags_suggest` 输出要求（当前 Agent 不产标签，需手填）
4. 配置页增加 B站 区块（当前换 Cookie 要改 `config.json` 再重启）

### 决定

以上四项**不在当前阶段实施**。任何人（包括 AI 会话）不要主动推进。
只有当用户在真实使用中提出具体不便时，才针对那一条做。

### 什么情况下重新评估

- 用户主动提出其中某一项
- 单批发布数量明显上升到手动逐条不可接受的程度

---

## ADR-003 大模型思考模式走配置驱动，不写模型规则表；配置页 UI 暂缓

- 日期：2026-12-19
- 状态：后端已落地（B1 完成），前端 UI 暂缓（B2 不做）

### 背景

接入百炼的强制思考模型 `glm-5.4` 时暴露出参数兼容问题：
`enable_thinking=false` 会直接 400（`restricted to True`），而原实现按 `provider` 分支无条件注入该参数，
等于这类模型完全不可用。同时 `kimi-k3.1-pro` 不接受 `temperature=0.3`，也属同类参数级差异。

### 决定

1. **放弃按模型名匹配的规则表**。账号内 197 个模型，存在 `glm-5.4` / `ZHIPU/GLM-5.4` 等变体，规则不可收敛。
2. 改为**配置驱动**：每个端点（主 API 与各 fallback）自己声明 `thinking`（`off` / `low` / 不填）、
   可选 `extra_body`（原样合并，优先级最高）、`temperature` 允许 `null`（不传该参数）。
3. `llm_adapter.py` 删除所有 `provider` 分支，只做执行，不认模型。
4. **配错即报错**，不做模型名兜底；用户看日志自行修正配置。
5. 前端配置页 UI（B2）**暂缓**：目前通过改 `config.json` 即可使用。

### 关键实测结论（避免重新摸索）

- `reasoning_effort` **不能**作为顶层参数交给 litellm：dashscope provider 会抛
  `UnsupportedParamsError: does not support parameters: ['reasoning_effort']`，请求根本发不出去；
  必须放进 `extra_body`。
- `extra_body={"enable_thinking": False}` 经 litellm 可正常关闭 qwen4-max 的思考（reasoning_tokens → 0）。
- `glm-5.4`：任何关闭类参数都 400，只能 `extra_body={"reasoning_effort": "low"}` 压到最低。
- `kimi-k3.1-pro`：可完全关闭思考，但**不接受 `temperature != 1`**，必须让 temperature 不传。
- `thinking_budget` 在 kimi-k3.1-pro 上明确报不支持，不作为方案选项。

### 代价

- 换模型时要自己判断该填 `off` 还是 `low`，配错会直接 400（有日志，无静默）。
- 旧字段 `enable_thinking` 保留一版做迁移（`false` → `thinking="off"`）并打 deprecated 日志，
  避免"关闭思考"静默失效。

### 什么情况下重新评估

- 出现新的模型族，其思考参数无法用 `off`/`low`/`extra_body` 三种方式覆盖
- 配置项数量增长到需要统一管理层（再考虑做前端 UI，即原计划的 B2）
- litellm 开始原生支持 dashscope 的思考参数映射，可回收 `extra_body` 透传

---

## ADR-004 批量发布：草稿落库 + 前端串行队列，不做批量编辑界面、不做后端队列、不做并发

- 日期：2026-12-20
- 状态：部分已被 ADR-005 取代（队列改为后端批次）；D1–D2（草稿落库、编辑即写）仍有效

### 背景

用户实际工作流是「一批视频跑完 → Agent 出文案 → 逐条确认 → 一次性发」。原来的弹窗
**不点发布就丢编辑内容**，且只能一条条点发布，无法批量。用户明确要求复用处理中心那张
活跃任务表来显示进度，不要另做页面。

### 决定

1. **不做批量编辑界面**。用户的原话：他本来就要逐条点开确认标题、版本、标签、合集，
   批量弹窗再编辑一遍是重复劳动。只做「逐条确认（编辑即存）→ 勾选 → 批量点火」。
2. **草稿存后端**（新表 `publish_drafts`，主键 `task_id`），不存 localStorage。
   理由：草稿是"用户确认过的最终值"，属于业务数据，清缓存不该丢。
3. **读取优先级**：`publish_drafts` > `_publish.json`（Agent 产出）> 硬默认值。
   草稿只填了部分字段时，未填字段由 json 兜底。
4. **定时记忆改成「编辑即写」**，不再等提交成功。优先级：
   本条草稿时间 > 最近编辑过的完整时间（`last_edited_timing`）> 次日 19:00。
   **过期不调整、不顺延**，原样回填，由 `publishTimingError` 标红拦下（用户明确要求：
   "过期了就过期了，让人去管"）。
5. ~~**串行队列放前端**，不放后端~~ —— **已由 ADR-005 取代**（原决定与理由：用户原话
   "可能以为自己不跑了才关掉，结果发现它还在跑，效果很不好"，故当时选择关页面即停止；
   后续实测证明"刷新即停"不可接受，改为后端批次队列）。
6. **进度复用处理中心那张活跃表**，同形态 180px 圆盘。新增 `GET /api/publish/active`
   把投稿中的记录并入，不新做页面、不动 9 态任务机。
7. **并发只留配置口子** `bili.max_concurrent`（默认 1），代码固定串行，不实现调度。

### 取消语义（与流水线不同，容易误解）

| 阶段 | 能否取消 | 行为 |
|---|---|---|
| 队列中未开始 | 能 | 前端直接移除 |
| 上传分片 | 能 | 分片之间检查标记，停止上传且**不投稿** |
| 已提交 B 站 | 不能 | 返回 409，提示去 B 站删除 |

### 尚未验证

真实批量投稿（真机、带 Cookie、有 `status=success` 任务）**还没跑过**。需要确认：
处理中心圆盘随进度走动、上传中取消后队列继续、混入已投稿任务时计跳过且不中断。

### 什么情况下重新评估

- 真机跑出问题（优先修，不在本 ADR 范围内推翻设计）
- 单批规模大到串行等待不可接受 → 再评估并发调度（口子已留）
- 用户开始频繁要求批量改标题 → 才考虑做批量编辑界面

---

## ADR-005 批量发布改为后端批次队列（取代 ADR-004 第 5 条）

- 日期：2026-12-24
- 状态：已落地（E1 后端队列、E2 前端接入均已完成）

### 背景

D3（ADR-004）把批量发布的串行队列放在前端。真实使用中"刷新即停"不可接受：
用户关掉或刷新页面后队列静默丢失、没有任何提示，用户以为还在跑，实际已断——
这正是 ADR-004 当初担心的反面，且比"关掉后还在后台跑"更糟。

### 实测发现的两个问题

1. **刷新/关闭页面队列静默丢失**：没有提示，用户以为还在发布，实际队列已经断了。
2. **排队中的条目在处理中心不可见**：只有 `submit` 成功、产生 `uploading` 记录后
   才出现圆盘；批次里其余的"排队中"任务完全看不到。

### 决定与当前设计

1. **批次落表**：新表 `publish_batches`（`batch_id` / `status` / `total` /
   `stop_requested` / `auto_archive_all`）；`publishes` 新增 `batch_id`、`batch_seq`；
   `PublishRecord.status` 新增 `pending`。建批次时为每条创建 `pending` 记录并保存
   当时的草稿快照，之后改草稿不影响已排队批次。
2. **单 worker 串行消费**：`backend/publishing/queue_worker.py` 全局单协程，取最早
   `running` 批次 → 取 `batch_seq` 最小的 `pending` 条目 → 幂等检查（同 `task_id` +
   `crop_id` 已有 `submitted/published` 则该条标 `cancelled / 已投稿过`）→ 复用
   `publish_id` 调 `run_publish`；失败不连坐后续条目；批次无 `pending` 后置 `done`。
3. **停止语义**：`POST /api/publish/batch/{batch_id}/stop` 只置 `stop_requested`；
   worker 在两条之间检查，为真则把剩余 `pending` 全部改 `cancelled`、批次置 `stopped`；
   当前正在跑的条目不打断（要中断上传请用现有 `DELETE /api/publish/{publish_id}`）。
4. **重启恢复**：后端启动时（worker 启动前）把 `uploading/submitting` 记录标
   `failed（服务重启中断）`，`running` 批次保留继续消费剩余 `pending`，`queued` 批次
   改 `running`；已提交的不重发。
5. **接口**：`POST /api/publish/batch`（body `{task_ids, auto_archive_all}`，返回
   `batch_id/queued/total/skipped`）、`GET /api/publish/batch/active`、
   `GET /api/publish/batch/{batch_id}`、`POST /api/publish/batch/{batch_id}/stop`；
   `GET /api/publish/active` 扩展返回 `pending`（`progress=0`），处理中心显示「排队中」。
6. **前端**：批量发布只做确认预览后 `POST /api/publish/batch`；顶部进度条与停止按钮
   轮询 `/api/publish/batch/active`，刷新/换设备后自动恢复；确认弹窗新增「本批全部
   自动归档」总开关（`auto_archive_all` 覆盖各条草稿，记忆在 localStorage
   `subtitleflow.bili.batch_auto_archive`）；返回的 `skipped` 明细进入汇总弹窗。

### 代价

- 不再"关页面即停"：要停必须显式点停止（或在处理中心取消当前条上传）。
- 后端重启会中断正在上传的那一条（标失败，不自动重传），同批剩余 `pending` 继续。
- 全局单 worker 串行，不实现并发调度（`bili.max_concurrent` 仍只是展示口子）。

### 什么情况下重新评估

- 批量规模大到单 worker 串行等待不可接受 → 再评估并发调度。
- 需要"关页面即停"的临时场景出现 → 显式停止已覆盖，一般不必回退前端队列。
- 多进程/多实例部署 → 单 worker 假设失效，需要改成带锁的队列消费者。
