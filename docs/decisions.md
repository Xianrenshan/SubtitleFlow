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

1. 批量投稿（勾选多条串行排队）与卡片上的发布记录展示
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
