# 批量发布 + 草稿持久化 方案（D1–D3）

> 状态：已与用户对齐，待实施
> 相关：`docs/bilibili-upload-plan.md`（投稿主链路）、`docs/archive-plan.md`（归档）
> 不改 9 态任务机，不改 `TaskStatus`，不动流水线。

## 1. 目标

1. 单条弹窗里改的任何东西（标题、简介、标签、分区、版权、来源、视频源、定时、合集、自动归档）**改了就存**，关弹窗、刷新、重启都还在。
2. 历史页可勾选多条 → 「📤 批量发布」→ 按各自草稿**串行**发送。
3. 发布进度显示在处理中心那张活跃任务表里，与流水线任务同形态（180px 圆盘 + 取消）。
4. 并发：只留配置口子 `bili.max_concurrent`（默认 1），本方案不实现并发。

明确不做：批量编辑界面、后端队列、页面关闭后继续跑。

## 2. 数据

### 2.1 新表 `publish_drafts`（一对一，主键 task_id）

| 字段 | 类型 | 说明 |
|---|---|---|
| task_id | str, PK | 任务 ID |
| title | str | 选中的标题（可编辑后） |
| summary | str | 简介 |
| tags | JSON | 标签数组 |
| tid | int | 分区 |
| copyright | int | 1 自制 / 2 转载 |
| source | str | 转载来源链接 |
| crop_id | str, nullable | 空 = 原版 |
| timing | str, nullable | `YYYY-MM-DD HH:mm:ss`，空 = 立即 |
| season_id | int | 0 = 不进合集 |
| auto_archive | bool | 提交后自动归档 |
| updated_at | DateTime | 最后编辑时间 |

与 `publishes`（发布记录）分开：一个任务可因强制重发有多条 `publishes`，草稿只有一份。

### 2.2 读优先级

```
publish_drafts（用户确认过的）
  > output/<task>/<base>_publish.json（Agent 产出）
  > 硬默认值（titles[0] / bili.default_tid / copyright 配置值 …）
```

## 3. 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| PUT | `/api/publish/draft/{task_id}` | 存草稿，body 为部分字段，只更新出现的键 |
| GET | `/api/publish/draft/{task_id}` | 扩展：返回 `draft_source`（`saved`/`file`/`none`）+ 合并后的 `draft` |
| GET | `/api/publish/active` | 正在投稿的记录：`status in (uploading, submitting)`，含 task_id、任务名、progress、阶段 |
| DELETE | `/api/publish/{publish_id}` | 取消：仅当未提交时有效 |

`PUT` 存草稿时做与 `_publish.json` 相同的字段校验（标题长度、简介非空、标签规则、时间轴格式），不合规返回 422 并指出字段。

`GET draft` 现有响应字段只增不改；`draft` 变成「草稿优先、json 兜底」的合并结果，另给 `draft_source` 让前端知道来源。

`DELETE` 语义：
- `uploading` / `submitting` 且尚未提交 → 置 `status=cancelled`，设置取消标志
- 已 `submitted` / `published` → 409，提示去 B 站删除

## 4. 前端行为

### 4.1 编辑即存（D2）

- 输入框（标题、简介、标签、来源）：500ms 防抖后 `PUT`
- 下拉 / 单选 / 复选（分区、版权、视频源、合集、自动归档、发布时机）：立即 `PUT`
- 保存失败只提示不阻塞，重试由用户再次编辑触发
- 打开弹窗：`GET draft` → 回填；`draft_source=saved` 时页面顶部标注「已保存的草稿」

### 4.2 定时继承（D2）

优先级：

```
本条草稿的 timing（非空）
  > 最近一次编辑过的 timing（localStorage: subtitleflow.bili.last_edited_timing）
  > 次日 19:00
```

- 每次时间控件 change 就写 `last_edited_timing`（不等提交）
- 已废弃「提交成功才写入 char 点的旧键」逻辑，改为统一用新键；旧键 `last_timing` 保留读取一版做迁移

用户已确认：**过期不回退、不顺延**，原样回填；由 `publishTimingError` 在弹窗里标红并禁用提交。

### 4.3 批量发布（D3）

- 历史页派活按钮区新增「📤 批量发布」，仅勾选 `status=success` 的任务可用
- 点击后：前端按勾选顺序逐条 `POST /publish/submit`（请求体来自该任务草稿/默认值）
- 严格串行：上一条轮询到 `submitted` / `published` / `failed` 才发下一条
- 409（已投稿）计入「跳过」，不算失败
- 全部结束弹汇总：成功 x / 失败 y / 跳过 z
- 关闭页面即停止（用户明确要求）

### 4.4 处理中心合并显示（D3）

- `app.js` 现有活跃轮询（`/api/tasks?status=uploading,pending,processing`）之外，并行拉 `/api/publish/active`
- 合并进同一张活跃任务表，同一套卡片与 180px 圆盘，`percentage` 取 `publish.progress`
- 卡片阶段文案：`发布中` / `投稿中` / `已提交`
- 取消按钮三种情况：
  - 前端队列里未开始 → 直接移除
  - 上传中 → 调 `DELETE /api/publish/{id}`，分片之间检查取消标志（1–2 秒响应）
  - 已提交 → 按钮置灰，提示「已提交，请去 B 站删除」

## 5. 配置

新增 `bili.max_concurrent`（int，默认 1）。本阶段只读取、只按 1 执行，不实现并发调度；用于后续留口。

## 6. 阶段拆分

| 阶段 | 内容 | 完成判据 |
|---|---|---|
| D1 | `publish_drafts` 表、`PUT/GET draft`、`GET active`、`DELETE` 取消标记、读优先级 | pytest 全绿，PUT 后 GET 能读回，`_publish.json` 仍能兜底 |
| D2 | 弹窗编辑即存、定时继承改造 | 关弹窗重开，所有编辑仍在；定时回填上次编辑的完整时间 |
| D3 | 批量发布按钮、前端串行队列、处理中心合并显示、取消 | 勾 2 条能依次发完，处理中心看到进度，取消可生效 |

## 7. 边界

- 不改 `TaskStatus` / 9 态 / `tasks` 表语义
- 不改流水线产物命名、`_publish.json` 契约
- 归档任务不能进批量（已归档在 `publish/submit` 已被 409 拦）
- 不改现有 `POST /publish/submit` 的字段语义，只新增草稿来源
- 不引入依赖；前端仍无构建

## 8. 风险

| 风险 | 处理 |
|---|---|
| 防抖保存与提交竞争（保存请求晚于 submit） | submit 前强制 flush 一次保存 |
| 批量中途某条 409 | 计入跳过，继续下一条 |
| 上传中取消留下半截文件 | 取消后不投稿，B 站侧无残留；本地 `publishes` 置 cancelled |
| 合并活跃列表导致轮询变慢 | 两个请求并行，互不阻塞；任一失败不影响另一 |
