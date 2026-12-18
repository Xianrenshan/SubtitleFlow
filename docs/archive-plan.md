# 任务归档（Archive）技术方案

> 状态：待实施
> 日期：2026-12-18
> 决策来源：用户口头确认（见第 2 节）

## 1. 背景

历史页只有「彻底删除」（`DELETE /api/tasks/{task_id}`、批量删除、手动「一键清理」），
没有"移出视野但保留"的中间态。已发布、已完成的视频长期堆在历史列表里，
`output/` 越来越大，也没法区分"在用"和"已处理完"。

需要一套归档机制：挪走目录、从列表消失、可恢复。

补充事实（已核实）：`backend/utils/file_cleaner.py` 定义了 `cleanup_old_files()`，
但**全项目没有任何调用点**，`delete_old_tasks()` 只被它调用。所以后台不会自动删任务，
真正会删的只有历史页的「一键清理」按钮。

## 2. 已确认的决策

| 项 | 决定 |
|---|---|
| 隔离方式 | 同盘 `rename` 到 `output_archive/<task_id>/` |
| git | 归档目录写进 `.gitignore` |
| 状态机 | **不新增状态**，加独立列 `archived_at` |
| 自动归档时机 | 投稿**提交成功**（`submitted`），不等审核通过 |
| 归档后 | 不能下载、不能预览、不能裁剪、不能发布；需恢复后才能操作 |
| 正在跑的任务 | `uploading / pending / processing` 拒绝归档 |
| 恢复冲突 | 原目录已存在时改名 `<task_id>_restored_N` |
| `uploads/` 原始视频 | **不动**，只移 `output/<task_id>/` |
| 归档列表 | 允许直接删除（否则只进不出） |

## 3. 数据模型

`backend/models.py` 的 `TaskDB` 增加一列：

```python
archived_at = Column(DateTime, nullable=True)   # NULL = 未归档
```

- 不加枚举值、不改 `TaskStatus`、不改 9 态契约
- 归档与"成功/失败/是否发布"正交
- `create_all` 会自动建列；已有库需要一次 `ALTER TABLE`（见 6.4）

## 4. 目录与配置

- `backend/config.py` 增加：
  ```python
  ARCHIVE_DIR = Path(os.getenv("ARCHIVE_DIR", PROJECT_ROOT / "output_archive"))
  ```
  用环境变量式（与 `OUTPUT_DIR` 同款），**不进 `config.json`**，避免牵动 Pydantic 契约测试。
- `.gitignore` 增加 `output_archive/`

## 5. 路径解析（本需求的关键工序）

归档后 `output/<task_id>/` 不存在了，而全项目有 6 处直接拼这个路径。
只要漏一处，那个功能就会静默 404。

### 5.1 统一入口

在 `backend/pipeline/artifacts.py` 增加：

```python
def resolve_task_dir(task_id: str) -> Path:
    """优先活跃目录，其次归档目录；都不存在时返回活跃目录（交给调用方报错）。"""
    active = backend_config.OUTPUT_DIR / task_id
    if active.exists():
        return active
    archived = backend_config.ARCHIVE_DIR / task_id
    if archived.exists():
        return archived
    return active
```

**设计要点：读取路径时"先 output 再 archive"**，而不是给每个函数加 `archived` 参数。
好处：流水线代码（`runner` / `step2` / `step4` / `asr_phonon`）**完全不用改**——
它们只处理活跃任务，`output/<task_id>` 永远存在。

### 5.2 必须改造的调用点

| 文件 | 行 | 现状 | 改为 |
|---|---|---|---|
| `backend/pipeline/artifacts.py` | 33 | `root / "output" / task_id` | `resolve_task_dir(task_id)` |
| `backend/publishing/draft.py` | `publish_json_path` | `PROJECT_ROOT / "output" / task_id` | 同样走 `resolve_task_dir` |
| `backend/api/history.py` | 33、145 | `backend_config.OUTPUT_DIR / task_id` | 读用途走 resolve；**删除用途保持原地**（见 6.5） |
| `backend/api/upload.py` | 70 | `PROJECT_ROOT / "output" / task_id` | 写入用途，保持 `OUTPUT_DIR`（新任务一定在活跃区） |
| `backend/pipeline/crop_service.py` | 132 | 同上 | 写入用途，保持；但**裁剪前的读取要挡已归档**（见 7.2） |
| `backend/utils/file_cleaner.py` | 24 | `OUTPUT_DIR` | 同时清理归档目录（见 6.5） |

**原则**：
- **读**产物 → 走 `resolve_task_dir`（兼容归档）
- **写**产物（新任务、新裁剪） → 固定 `OUTPUT_DIR`（归档任务不允许写，先挡）

## 6. 归档 / 恢复服务

新建 `backend/utils/archive_service.py`。

### 6.1 归档

```python
async def archive_task(task_id: str) -> None
```

1. 读任务，校验 `archived_at is None`
2. 校验状态不在 `uploading / pending / processing`（否则抛业务错误）
3. 源目录 `OUTPUT_DIR/<task_id>` 存在则 `rename` 到 `ARCHIVE_DIR/<task_id>`；
   不存在（产物已丢）→ 只写 `archived_at`，不报错（容错）
4. 目标已存在 → 视为异常，抛错（说明归档区有残留，需人工处理）
5. 写 `archived_at = now()`
6. 同盘 `rename` 是元数据操作，秒级完成；跨盘时 `Path.rename` 会抛 `OSError`，
   降级为 `shutil.move`（复制 + 删除），并在日志里提示耗时

### 6.2 恢复

```python
async def unarchive_task(task_id: str) -> str   # 返回最终目录名
```

1. 校验 `archived_at is not None`
2. 源 `ARCHIVE_DIR/<task_id>` 存在 → 目标 `OUTPUT_DIR/<task_id>`
3. 目标已存在 → 依次尝试 `<task_id>_restored_1`、`_2`……取第一个不冲突的
4. 清空 `archived_at`

### 6.3 恢复改名后如何定位目录（不加列，靠 glob）

恢复冲突时目录名变成 `<task_id>_restored_1`，但 `task_id` 本身不变。
为了不额外加一列、也不改所有调用方签名，`resolve_task_dir` 用**文件系统解析**兜住：

```python
def resolve_task_dir(task_id: str) -> Path:
    for root in (backend_config.OUTPUT_DIR, backend_config.ARCHIVE_DIR):
        exact = root / task_id
        if exact.exists():
            return exact
        for p in sorted(root.glob(f"{task_id}_restored_*")):
            return p
    return backend_config.OUTPUT_DIR / task_id
```

- `task_id` 是 UUID，`_restored_*` 后缀不会和其他任务撞名
- 每次解析最多 2 次 `exists()` + 2 次 `glob`，`output/` 条目数在百级，开销可忽略
- 好处：不加 `artifact_dir` 列、不查数据库、所有调用方签名不变

### 6.4 旧库迁移

`create_all` 只建新表，不给已有表加列。启动时执行一次幂等迁移：

```python
# init_db 里
ALTER TABLE tasks ADD COLUMN archived_at DATETIME
```

用 `PRAGMA table_info(tasks)` 判断列是否存在，不存在才加。

### 6.5 与删除、清理的关系

- `delete_task_by_id`：归档任务也要能删 → 删除时按 `resolve_task_dir` 找目录，两个位置都删
- `cleanup_completed`（一键清理）：默认**不碰归档任务**，只清活跃区的 success/failed
- `file_cleaner.cleanup_old_files`：目前是死代码，本次**不接线**，只在文档里注明

## 7. 接口

```
POST /api/tasks/{task_id}/archive      → 归档
POST /api/tasks/{task_id}/unarchive    → 恢复，返回 {artifact_dir}
GET  /api/tasks?archived=1             → 只列归档；不带参数 = 只列未归档
```

`GET /api/tasks` 现有行为是"不带 status 就全列"，本次改为**默认排除已归档**，
加 `archived=1` 才返回归档任务。这是行为变更，要在 `docs/product-contracts.md` 写明。

### 7.1 状态守卫

归档：
- `uploading / pending / processing` → 409「任务正在运行，不能归档」
- 已有 `submitted / uploading` 的发布记录（正在投稿） → 409「正在发布，不能归档」

### 7.2 已归档任务的访问拦截

以下接口遇到 `archived_at != None` 一律 409「任务已归档，请先恢复」：

- `GET /api/download/{task_id}/{file_type}`
- `GET /api/cover/{task_id}/preview`
- `POST /api/tasks/{task_id}/crop`
- `POST /api/publish/submit`
- `GET /api/publish/draft/{task_id}`（可返回已归档标记，前端置灰而不是报错）

## 8. 自动归档

发布提交成功后自动归档，加在 `backend/publishing/service.py`：

1. `POST /api/publish/submit` 增加字段 `auto_archive: bool = False`
2. `run_publish()` 在投稿成功、写库 `submitted` 之后，若 `auto_archive` 为真，
   调用 `archive_task(task_id)`
3. 归档失败**不能推翻投稿结果**：只写日志和 `publish.error_message`，`status` 保持 `submitted`

前端：发布弹窗加「提交后自动归档」勾选，默认值跟随上一次选择（localStorage
`subtitleflow.bili.auto_archive`，与版权/时机同款）。

## 9. 前端

1. **历史页**：顶部加 `el-radio-group`「活跃 / 已归档」，切换时带 `archived` 参数重新拉列表
2. **卡片按钮**：活跃列表显示「📦 归档」（`el-popconfirm` 二次确认）；归档列表显示「↩️ 恢复」
3. **发布弹窗**：加「提交后自动归档」勾选
4. 归档列表里「删除」按钮保留，走现有删除接口

## 10. 文档

`docs/product-contracts.md` 补一节「归档」：

- 归档不是状态，是独立标记
- `GET /api/tasks` 默认排除归档（行为变更）
- 归档期间禁止下载/预览/裁剪/发布
- 恢复可能产生 `<task_id>_restored_N` 目录名，`task_id` 本身不变
- 自动归档挂在投稿提交成功，不等审核

## 11. 分阶段

### 阶段 A1：后端全部

1. `TaskDB` 加 `archived_at`；`init_db` 幂等迁移
2. `config.ARCHIVE_DIR` + `.gitignore`
3. `artifacts.resolve_task_dir` + 改造第 5.2 节列出的调用点
4. `archive_service.py`（归档 / 恢复 / 冲突改名 / 跨盘降级）
5. 三个接口 + 状态守卫 + 已归档访问拦截
6. 测试：tmp_path 下的归档恢复、冲突改名、状态守卫、resolve 优先级、旧库迁移

### 阶段 A2：自动归档 + 前端

1. `auto_archive` 字段贯通到 `run_publish`
2. 历史页 tab、卡片按钮、弹窗勾选
3. 记忆 `auto_archive` 上次选择

## 12. 测试要求（全离线，不碰真实目录）

- `archive_task`：正常 rename、源目录不存在只写标记、目标已存在抛错
- 运行中状态拒绝归档
- `unarchive_task`：正常恢复、目标冲突时产生 `_restored_1`、`artifact_dir` 写入正确
- `resolve_task_dir`：活跃优先、归档兜底、两者都不存在时返回活跃路径
- `GET /api/tasks?archived=1` 只返回归档；不带参数不返回归档
- 已归档任务调 `/api/download/*` 与 `/api/publish/submit` 返回 409

## 13. 硬边界

- 不改 9 态状态机、不改 `TaskStatus` 枚举
- 不改流水线 4 步的产物命名（`<base>.srt` 等）
- 不改现有 `<base>_publish.json` 契约
- 不动 `uploads/`
- 不引入新依赖（`shutil` 是标准库）
- `file_cleaner.cleanup_old_files` 保持死代码，不接线

## 14. 验收证据

- `python -m pytest` 全绿，新增测试名与结果
- `git diff --stat`
- 手动：归档一条 → 列表消失、`output/<task_id>` 不在、`output_archive/<task_id>` 在
- 手动：恢复 → 回到列表、目录回来
- 手动：恢复冲突 → 生成 `_restored_1`
- 手动：已归档任务点下载 → 409 提示
