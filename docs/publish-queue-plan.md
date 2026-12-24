# 发布队列后置化方案（E 阶段）

> 状态：待实施。实施后需同步更新 `docs/decisions.md` 的 ADR-004（原决定"队列放前端"被本方案取代）。

## 1. 背景

D3 把批量发布做成了**前端串行队列**。实测暴露两个问题：

1. 刷新/关闭页面，队列静默丢失，且没有任何提示；用户以为还在跑，实际已断。
2. 队列里"排队中"的条目在处理中心完全不可见，只有 `submit` 成功、产生 `uploading` 记录后才出现圆盘。

单条发布本来就是后端执行（`run_publish` 由 `asyncio.create_task` 拉起），**缺的只是把"下一条发谁"的决策也搬到后端并落表**。

## 2. 目标

- 批量发布提交后，关页面、刷新、换设备，队列继续在后台跑。
- 任何设备打开网页，都能在处理中心看到同一批任务的进度。
- 只有显式停止才停。
- 后端重启后能恢复：已提交的不重发，中断的标失败，排队的继续。

## 3. 数据模型

### 3.1 新表 `publish_batches`

| 列 | 类型 | 说明 |
|---|---|---|
| `batch_id` | TEXT PK | uuid |
| `status` | TEXT | `queued` / `running` / `stopped` / `done` |
| `total` | INT | 本批条数 |
| `stop_requested` | BOOL | 停止标志，worker 在条目之间检查 |
| `auto_archive_all` | BOOL | 本批统一自动归档（覆盖各条草稿） |
| `created_at` / `updated_at` | DATETIME | |

### 3.2 `publishes` 表新增两列

| 列 | 说明 |
|---|---|
| `batch_id` | 归属批次，单条发布为 NULL |
| `batch_seq` | 批内顺序（1 起） |

迁移沿用 `init_db` 里 `PRAGMA table_info` 判断后 `ALTER TABLE ADD COLUMN` 的模式（与 `archived_at` 一致）。

### 3.3 队列中的状态

`PublishRecord.status` 新增取值 `pending`（排队中，尚未开始）。

- 建批次时一次性为每条创建 `pending` 记录，**内容为当时的草稿快照**（title/summary/tags/tid/copyright/source/crop_id/timing/season_id）
- 排队后用户再改草稿，不影响已排队批次
- `_BLOCKING_STATUSES` 不包含 `pending`，但批次内的幂等由下面第 5.3 条保证

## 4. 后端 worker

新增 `backend/publishing/queue_worker.py`，模式照抄 `backend/tasks.py::consumer_loop`，在 `backend/main.py` 的 `lifespan` 里用 `asyncio.create_task` 启动、关闭时 cancel。

```
async def publish_queue_loop():
    while running:
        batch = await 取最早 status=running 且 stop_requested=0 的批次
        if batch is None:
            await asyncio.sleep(5); continue
        item = await 取该批次 status=pending 且 batch_seq 最小的一条
        if item is None:
            await 标记 batch done; continue
        await run_publish(item.publish_id, item.source, item.copyright, auto_archive)
        # run_publish 内部已把 status 写成 submitted/failed/cancelled
        # 无论成功失败都继续下一条
```

要点：

- **全局只有一个 worker**，天然串行，不需要锁
- `publish_id` 在入队时就已生成，`run_publish` 直接复用，不新建记录
- 每条结束后更新 `batch.updated_at`
- 批次全部结束（无 pending）→ `status=done`

## 5. 三个必须处理的边界

### 5.1 重启恢复

后端启动时（`lifespan` 内、worker 启动前）：

1. 把所有 `status in (uploading, submitting)` 的 `publishes` 记录改成 `failed`，`error_message='服务重启中断'`
2. 把 `status=running` 的批次保留原状（worker 会继续消费剩余 `pending`）
3. `status=queued` 的批次改成 `running`

### 5.2 停止

- `POST /api/publish/batch/{batch_id}/stop` → `stop_requested=1`
- worker 在两条之间检查：为真则把剩余 `pending` 全改 `cancelled`，批次置 `stopped`
- 当前正在跑的那条不打断；要中断它用现有 `DELETE /api/publish/{publish_id}`（上传阶段可取消）

### 5.3 幂等

执行某条 `pending` 前先检查：该 `task_id` + `crop_id` 是否已存在 `submitted/published` 记录（排除自己）。

- 存在 → 本条直接标 `cancelled`，`error_message='已投稿过，跳过'`，继续下一条
- 不存在 → 正常执行

## 6. API

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/publish/batch` | body `{task_ids: [...], auto_archive_all: bool}`。为每条读草稿、建 `pending` 记录、建批次、置 `running`。返回 `batch_id` 与条数 |
| GET | `/api/publish/batch/{batch_id}` | 批次信息 + 明细（task_id、文件名、status、progress、bvid、error_message） |
| GET | `/api/publish/batch/active` | 当前 `running` / `queued` 的批次（含明细） |
| POST | `/api/publish/batch/{batch_id}/stop` | 置停止标志 |

`GET /api/publish/active` 扩展：除 `uploading/submitting` 外，**也返回 `pending`**（progress=0），让处理中心能看到"排队中"。

入队时如果某条任务不满足条件（非 success、已归档、无成品视频），直接在创建时跳过并计入返回的 `skipped` 列表，不建记录。

## 7. 前端改造

1. **批量发布按钮**：改为 `POST /api/publish/batch`，成功后提示「已提交到后台，可关闭页面」，不再自己循环
2. **处理中心**：轮询 `/api/publish/active`（已含 pending）→ 排队中的条目显示圆盘 0% + 「排队中」
3. **批次进度条**：顶部显示「本批 3/8 · 当前 xxx」，数据来自 `/api/publish/batch/active`，刷新后自动恢复
4. **停止**：调 `POST /batch/{id}/stop`，提示「已请求停止，当前条跑完后结束」
5. **自动归档总开关**：确认弹窗加 checkbox「本批全部自动归档」，勾选时传 `auto_archive_all=true`
6. 删除 D3 的 `useBatchPublish.js` 里的串行循环与轮询逻辑（保留确认弹窗的预览功能）

## 8. 分阶段

| 阶段 | 内容 | 可独立验证 |
|---|---|---|
| E1 | 表 + 迁移 + worker + 四个接口 + 重启恢复 + 幂等 + 测试 | ✅ 用 curl 建批次，关掉页面，看数据库与 `/active` 是否继续推进 |
| E2 | 前端改为调批次接口 + 排队中显示 + 停止 + 自动归档总开关 + 更新 ADR-004 | ✅ 浏览器实测 |

## 9. 硬边界

- 不改 `TaskStatus` / 9 态任务机 / `tasks` 表语义
- 不改 `POST /api/publish/submit`（单条发布的字段与语义保持不变）
- 不改 `_publish.json` 契约
- 不改归档模块（`archive_service`）
- 不引入依赖
- 测试全离线，不发起真实投稿

## 10. 验收判据

1. `POST /api/publish/batch` 建批次后立即关闭浏览器，1 分钟后重开，`GET /api/publish/batch/{id}` 显示条目已推进
2. 重启后端：`uploading` 记录变 `failed（服务重启中断）`，同批剩余 `pending` 继续执行
3. 已投稿过的任务混进批次 → 该条标 `cancelled / 已投稿过`，其余照发
4. `stop` 后当前条跑完即止，剩余标 `cancelled`
5. 处理中心能看到 `pending`（排队中 0%）条目
6. `python -m pytest` 全绿
