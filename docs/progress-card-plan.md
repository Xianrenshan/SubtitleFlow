# 进度卡片组件化方案（F 阶段）

> 目标：让"处理中心"的流水线进度卡与发布进度卡**共用同一个组件**，并把发布区改成与流水线一致的「单卡 + 角标」交互。

## 1. 问题

D3/E2 实现发布进度时，直接在 `upload-tab.html` 里复制了一段卡片 HTML。结果：

| 项 | 流水线卡片 | 发布卡片（现状） |
|---|---|---|
| 数量 | 一张（绑定单个 `task`） | `v-for` 平铺，几条就几个 |
| 圆环颜色 | `color="url(#gradient)"` 青蓝渐变 | 默认纯色 |
| 右上角批次角标 | `[n/N]`，点击看明细 | 无 |
| defs 定义 | 卡片内部 | 引用不到 |

所以两套 UI 看起来不是一家人。**要求：真正抽成组件复用，而不是靠手抄保持一致。**

## 2. 组件设计

新建 `frontend/templates/progress-card.html`，按项目现有方式注册（`defineAsyncComponent` + `fetch` 模板，见 [app.js:22-31](file:///d:/SubtitleFlow/frontend/js/app.js#L22-L31)）。

### 2.1 Props

| prop | 类型 | 说明 |
|---|---|---|
| `percent` | Number | 进度 0–100 |
| `statusText` | String | 阶段文案（压制中 / 发布中 / 投稿中 / 排队中） |
| `title` | String | 主标题（任务名或稿件标题） |
| `subtitle` | String | 次要信息（task_id、来源等），可空 |
| `badge` | String | 批次角标，如 `"2/5"`；空字符串或 null 时不渲染 |
| `state` | String | `normal` / `warning`（已取消用 warning 色） |
| `extra` | String | 附加提示，如"已沿用已有字幕，跳过语音识别"，可空 |

### 2.2 事件

| 事件 | 时机 |
|---|---|
| `badge-click` | 点击右上角角标 |

### 2.3 插槽

| 插槽 | 用途 |
|---|---|
| `#actions` | 底部操作区（流水线放"取消任务"，发布放"取消发布"） |

### 2.4 内部实现要点

- 圆环：`el-progress type="circle" :width="180" :stroke-width="12"`
- 渐变：`<defs><linearGradient id="gradient">` **写在组件内部**，`color="url(#gradient)"`
  - 若同页多个实例出现 id 冲突，改为 `:id="'grad-' + uid"` + `:color="'url(#grad-' + uid + ')'"`，用 `useId()` 或计数器生成唯一 id
- `state === 'warning'` 时用 `:status="'warning'"`，且文案按调用方传的 `percent` 显示（已取消时调用方传 100 + statusText="已取消"）
- 角标定位：`position:absolute; top:-10px; right:-10px`，外层容器需 `position:relative`

## 3. 两处接入

### 3.1 流水线卡片（`upload-tab.html` 现有 `v-else` 分支）

- 用 `<progress-card>` 替换现有内联卡片
- 数据映射：`percent=Math.round(task.step_progress||0)`、`statusText=task.current_step`、
  `title` 从现有展示取、`badge` 取现有 `[currentBatchIndex/totalBatchCount]`、
  `extra` 取现有"跳过语音识别"提示
- `@badge-click` 仍打开现有 `batchDialogVisible`
- `#actions` 放现有取消按钮

**回归风险**：这块 UI 当前是好的，换组件后必须逐项确认 4 样东西没丢：
进度数字、阶段文字、"跳过语音识别"提示、右上角角标及其点击行为。

### 3.2 发布卡片

- 只渲染一张卡，绑定 `activePublishTasks[0]`（后端已按批次顺序返回）
- 数据映射：`percent=publishPercent(p)`、`statusText=publishStageText(p.status)`、
  `title=p.title || p.task_title`、`subtitle=p.task_id`
- `badge`：该条 `batch_id` 非空时显示 `[batch_seq/total]`，单条发布不显示
- `state`：`status === 'cancelled'` 时 `warning`
- `#actions`：
  - `uploading` → 「⏹ 取消发布」
  - `submitting` → 置灰 + tooltip「已提交，请去 B 站删除」
  - `cancelled` → 「已取消」标签

## 4. 批次明细弹窗

`upload-tab.html` 新增 `el-dialog`「📤 本批发布明细」，由角标触发：

表列：序号 / 任务名 / 状态 / 进度 / BV 号或错误信息

数据源优先级：
1. `GET /api/publish/batch/active` 的 `items`（有活跃批次时）
2. 没有活跃批次时，退化为展示 `activePublishTasks` 全部条目

不新引入组件，用现有 `el-table`。

## 5. 派活后清空勾选

`frontend/js/app.js` 的 `dispatchAndFocus`：
- `dispatched.length > 0` 分支内、切换主页之前调 `clearSelection()`
- 失败或全部被拒时不清空（保留给用户调整重试）

## 6. 范围与边界

不动：
- 后端任何文件
- `/api/publish/active`、`/api/publish/batch/active` 契约
- 单条发布弹窗（`publish-dialog.html` / `usePublish.js`）
- 流水线的数据来源与轮询逻辑

不引入：
- 任何依赖、前端测试框架、构建步骤

## 7. 验收判据

1. 流水线跑一条任务：实时看到一张卡，进度走、阶段文字变、角标 `[n/N]` 可点、跳过提示正确
2. 批量发布 5 条：处理中心**只有一张发布卡**（不是 5 张），圆环青蓝渐变，角标 `[1/5]`
3. 点角标：弹出明细，5 条状态各自正确
4. 单条发布：一张卡、**无角标**
5. 发布中取消：卡片变 warning 色、「已取消」；已提交时按钮置灰
6. 勾 3 条派活成功后：勾选自动清空；派活全失败时勾选保留
7. 流水线与发布同时进行：两张卡视觉完全一致（圆环样式、字号、角标位置）
8. `python -m pytest` 全绿（前端改动不应影响后端）

## 8. 分步

| 步 | 内容 |
|---|---|
| F1 | 新建 `progress-card.html` + app.js 注册；流水线卡片改为使用组件（不改行为） |
| F2 | 发布区改为单卡 + 角标 + 组件；批次明细弹窗 |
| F3 | 派活后清空勾选 |

F1 单独完成后应先自测一次流水线，确认无回归，再继续 F2。
