# 封面补传（Cover Upload）技术实施方案

> 目标读者：一个新的执行窗口（AI）。本文件是唯一执行依据，**不要扩大范围、不要顺手重构**。
> 执行完成的标准不是"代码写完"，而是**产出 `docs/cover-upload-evidence.md` 证据文档**（见第 10 节）。

## 0. 背景与已确认需求

现状：项目是"上传视频 → 出双语字幕成品"，`tasks` 表 17 条记录全部 `success`。
这些视频在**发布平台上各自有封面图**，但站点从未接收过封面。视频文件名由 `yt-dlp` 产出，形如
`Nike Can't Go Back [ijKC17MK8TE].mp4`；封面是同名换扩展名的图片（`.jpg / .png / .webp`），
其中 16/17 条带 11 位 YouTube 视频 ID，1 条不带。

已与用户确认的交互（**不要再改设计**）：

1. **入口只做一处**：任务历史页工具栏新增「🖼 封面」按钮，打开"批量补封面"弹窗。
2. **匹配必须先预览、后落库**：上传后展示"封面 → 匹配到的视频 + 依据"，用户点「确认绑定」才写入。
3. **绑定成功后**，任务卡片左侧显示封面缩略图（无封面显示虚线「缺封面」占位），操作区多一个「🖼 封面」下载按钮，行为与现有「原版 / 中字」一致。
4. **未匹配的封面不丢弃**：进入独立的「未匹配封面」卡片，保留原文件名，支持**下载**和**手动绑定到某个任务**。

不做（明确排除）：上传页并行传封面、单卡补封面按钮、zip 分发包、任何状态机改动、任何新配置项。

## 1. 硬约束（违反即视为失败）

- 不新增任何运行时/开发依赖（**禁止引入 httpx、Pillow、pytest-asyncio 等**）。测试直接 `await` 端点函数，不用 `TestClient`。
- 不动 `backend/pipeline/runner.py` 及 4 个步骤模块；封面不参与流水线。
- 不动任务状态机语义：封面与 `uploading/pending/processing/uploaded/asr_done/translated/success/failed/cancelled` 全部解耦。
- 不加 `xfail` / `skip`；`python -m pytest` 必须全绿（AGENTS.md 验收标准第 1 条）。
- 不写 `config.json`；不新增配置键，因此**不修改** `config.example.json` 与 `backend/api/config.py`。
- 不碰 `tools/`、`uploads/`、`output/`、`tasks.db` 里的真实数据（干跑只读）。
- 注释用中文，风格与现有代码一致；不写与逻辑无关的 docstring。

## 2. 数据与存储

### 2.1 DB 列

`backend/models.py`：

- `TaskDB` 增加 `cover_path = Column(String, nullable=True)`。
- `TaskResponse` 增加 `cover_path: str | None = None`。

`backend/database.py` 的 `init_db()` 迁移列表末尾追加一条（沿用现有 try/except 忽略"列已存在"的写法）：

```python
"ALTER TABLE tasks ADD COLUMN cover_path VARCHAR",
```

`backend/api/history.py` 的 `list_tasks` 返回字典增加 `"cover_path": t.cover_path`。
`backend/api/task.py` 的 `task_status` 构造 `TaskResponse` 时传 `cover_path=task.cover_path`。

### 2.2 磁盘布局

全部在 `backend_config.UPLOAD_DIR`（默认 `uploads/`）下，**绝不能放 `output/<task_id>/`**：
`reprocess_task` 会 `shutil.rmtree(output_dir)`，放那儿会被"重新制作"静默清掉。

```
uploads/covers/<task_id><ext>          ← 已绑定（固定名，重复补封面即覆盖）
uploads/covers/pending/<sanitize后原名> ← 未匹配池（持久化，重启仍在）
uploads/covers/staging/<batch_id>/<序号>_<sanitize后原名>  ← 上传暂存，确认后清空
```

- 绑定文件不保留原扩展名以外信息，`cover_path` 存绝对路径。
- `pending` 用于展示原文件名，因此文件名就是用户看到的名字（仅做非法字符替换）。
- 同一批出现同名文件：`staging` 里靠 `序号_` 前缀去重；`pending` 同名直接覆盖。
- `sanitize` 复用 `backend/pipeline/artifacts.py::safe_base_name`（50 字符截断 + 非法字符替换），不要另写副本。

### 2.3 生命周期联动

- **删除任务**：`backend/api/history.py::_delete_task_files` 中追加删除 `task.cover_path` 指向的文件（`missing_ok=True`）。`cleanup_completed` 复用该函数，自动生效。
- **重新制作 / 派活**：不碰封面（`reprocess` 只清 `output/<task_id>`，`dispatch` 只清产物键）。
- **下载**：不看 status，有文件即放行（沿用 `docs/product-contracts.md`「产物下载与状态解耦」口径）。

## 3. 匹配算法

新建 `backend/covers.py`，**纯函数优先**，便于离线单测。

```python
VIDEO_ID_RE = re.compile(r"\[([A-Za-z0-9_-]{11})\]")
COVER_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".gif"}
_NOISE_RE = re.compile(r"[_\-\s]*(封面|cover|thumbnail|thumb|poster)$", re.IGNORECASE)
SIMILARITY_FLOOR = 0.85
```

1. `extract_video_id(name)`：`NFKC(stem)` 后匹配 `[11位ID]`，返回 ID 或 `None`。
2. `normalize_stem(name)`：`Path(name).stem` → `NFKC` → `lower()` → 去尾部噪声词（`_NOISE_RE`）→ `re.sub(r"[\W_]+", "", s)`。
   - 这样全角 `：？`、弯引号 `’`、空格、下划线全部归零；
   - `"War, Murder & Stellantis： Is it Finally Over for Alfa Romeo？"` 与同名封面归一化后相等。
3. `similarity(a, b)`：`difflib.SequenceMatcher(None, a, b).ratio()`，入参为归一化串。

匹配主函数签名（供 API 与单测共用）：

```python
def match_covers(cover_names: list[str], tasks: list[dict]) -> dict:
    """tasks 每项需含 task_id / original_filename / created_at。
    返回 {"matches": [...], "unmatched": [...]}，顺序与 cover_names 一致。
    match 项：{"cover_name", "task_id", "task_filename", "method", "score", "note"}
    method ∈ {"video_id", "same_name", "similarity"}，cover_name 为**原始文件名**。
    """
```

规则与优先级：

| 顺序 | 规则 | method | score |
|---|---|---|---|
| 1 | 双方 ID 相同 | `video_id` | 1.0 |
| 2 | 归一化串相等 | `same_name` | 1.0 |
| 3 | 归一化串相似度 ≥ 0.85 | `similarity` | 实际值（保留两位） |
| — | 其余 | 进 `unmatched` | — |

冲突消解（**必须实现，测试会验**）：

- 一张封面命中多个任务（同名任务重复上传过）：取 `created_at` 最大者；`created_at` 为 `None` 排最后；`note` 写 `还有 N 个同名任务`。
- 多张封面命中同一任务：按 `method` 优先级再按 `score` 排序，只保留最优那张，其余进 `unmatched`，`note` 写 `目标已被 <封面名> 占用`。
- 封面与任务扩展名不同是常态，**不要**拿扩展名参与比较。

## 4. 接口契约

新建 `backend/api/cover.py`，并在 `backend/api/__init__.py` 里
`from backend.api import ... cover` 并 `router.include_router(cover.router, tags=["cover"])`。
全部路径最终挂载在 `/api` 下。

### 4.1 `POST /api/covers/upload`

`multipart/form-data`，字段 `files`（可多值）。落盘 `staging/<batch_id>/`，**只算候选、不写 DB**。

响应 200：

```json
{
  "batch_id": "uuid",
  "items": [
    {"stored_name": "00_Nike Can't Go Back [ijKC17MK8TE].jpg",
     "display_name": "Nike Can't Go Back [ijKC17MK8TE].jpg",
     "task_id": "...", "task_filename": "Nike Can't Go Back [ijKC17MK8TE].mp4",
     "method": "video_id", "score": 1.0, "note": ""}
  ],
  "unmatched": [{"stored_name": "...", "display_name": "..."}]
}
```

错误：任一文件扩展名不在 `COVER_EXTS` 或大小为 0 → `400`，detail 里点名该文件；整批不落盘（先校验后写）。

### 4.2 `POST /api/covers/confirm`

```json
{"batch_id": "...", "bindings": [{"stored_name": "...", "task_id": "..."}], "unmatched_action": "keep"}
```

- `bindings` 中每条：校验 `stored_name` 是 staging 目录下的**普通文件名**（拒绝 `/`、`\`、`..`），校验任务存在；把文件 `move` 到 `uploads/covers/<task_id><ext>`（目标已存在先 `unlink`），`update_task(task_id, cover_path=...)`。
- `unmatched_action`：`keep` → 移到 `pending/`；`discard` → 删除。
- 处理完 `rmtree(staging/<batch_id>)`。单条失败不连坐，记入 `failed`。

响应：`{"bound": [{"task_id","cover_path"}], "failed": [{"stored_name","reason"}], "kept": [...], "discarded": [...]}`。

### 4.3 `GET /api/covers/pending`

`{"covers": [{"name": "random_cover_2.jpg", "size": 12345, "uploaded_at": "ISO"}]}`（按上传时间倒序，`uploaded_at` 用文件 `mtime`）。

### 4.4 `POST /api/covers/pending/bind`

`{"name": "...", "task_id": "..."}` → 从 pending 移到绑定位置并写 `cover_path`；文件不存在 404，任务不存在 404。
响应 `{"task_id": "...", "cover_path": "..."}`。

### 4.5 其他

- `DELETE /api/covers/pending/{name}` → 删除池中文件，`{"deleted": true}`。
- `GET /api/covers/pending/{name}/preview` → `FileResponse` 内联（**不带** `filename` 参数）。
- `GET /api/covers/pending/{name}/download` → `FileResponse` 带 `filename=name`。
- `GET /api/cover/{task_id}/preview` → 任务封面内联预览，无封面 404。
- `GET /api/download/{task_id}/cover` → 复用现有 `download.py`：`type_map` 增加 `"cover": task.cover_path`；下载名 `<stem>_cover<ext>`（`stem` 用现有 `_sanitize_filename`，`ext` 取 `cover_path` 后缀）。`media_type` 用 `mimetypes.guess_type` 兜底。

**注意**：`/api/cover/...` 与 `/api/download/...` 是不同前缀，不会互相吞路由；但 `download.py` 里裁剪下载必须仍排在通用下载之前（现状已如此，别动顺序）。

## 5. 前端改动

无构建、CDN + 模板字符串，沿用现有 composable 模式。

| 文件 | 改动 |
|---|---|
| `frontend/js/modules/useCover.js`（新建） | `coverDialogVisible`、`coverUploadList`、`coverMatchResult`、`pendingCovers`、`openCoverDialog()`、`uploadCovers()`、`confirmCovers()`、`fetchPendingCovers()`、`bindPendingCover()`、`deletePendingCover()`、`downloadPendingCover()` |
| `frontend/js/app.js` | `import { useCover }`，`const coverModule = useCover(historyModule.fetchHistory)`，并 `...coverModule` 塞进 `rootState`；`history-tab` 模板可直接用 |
| `frontend/templates/history-tab.html` | ① 工具栏加「🖼 封面」按钮；② 卡片加缩略图/缺封面占位；③ 休眠/终态操作区加「🖼 封面」下载按钮（`v-if="item.cover_path"`）；④ 列表下方加「未匹配封面」卡片 |
| `frontend/css/history.css` | `.cover-thumb`（96×54、`object-fit: cover`、圆角与现有卡片一致）、`.cover-missing`（虚线边框 + 居中「缺封面」）、`.pending-cover-grid` |

交互细节：

- 弹窗用 `el-dialog` + `el-upload :auto-upload="false" multiple accept=".jpg,.jpeg,.png,.webp,.bmp,.gif"`；底部「开始匹配」→ 调 `/api/covers/upload` → 表格展示（`el-checkbox` 默认勾选 `method` 为 `video_id`/`same_name` 的行，`similarity` 行默认不勾但仍可手动勾）→「确认绑定 N 张」。
- 表格列：勾选 / 封面文件名 / 目标视频 / 依据（`ID 命中` | `同名` | `相似 93%`）。
- 未匹配封面的「绑定到」下拉：打开弹窗时另拉一次 `/api/tasks?page=1&page_size=1000` 取全量任务做候选（`filterable`），不要依赖历史页当前筛选结果。
- 缩略图 `src` 用 `/api/cover/{task_id}/preview`；池子用 `/api/covers/pending/{encodeURIComponent(name)}/preview`。
- 活跃三态（`uploading/pending/processing`）不显示缩略图占位与封面按钮，与现有"活跃态不显示下载"一致——判断用现有 `isActiveStatus`。

## 6. 索引与性能

任务量级为两位数：`match_covers` 直接对 `get_all_tasks(status=None, page=1, page_size=1000)` 的结果做全量比对即可，不做索引、不做缓存。

## 7. 安全与边界

- 路径穿越：所有接收文件名的地方（confirm 的 `stored_name`、pending 的 `name`）只允许 `Path(name).name == name` 且不含 `..`，否则 400。
- 上传大小：单张 > 20MB 拒绝（`413` 或 `400`，二选一并在证据里写明），避免误传视频。
- 覆盖语义：同一任务重复补封面 = 覆盖旧文件（旧文件先删再写），不累积。
- 已删除任务的封面：`_delete_task_files` 负责；池子里的封面不因任务删除而消失。
- 不校验图片二进制内容（无 Pillow），只校验扩展名 + 非空。

## 8. 测试计划

### 8.1 `tests/test_cover_matching.py`（纯函数，必须覆盖）

1. ID 命中：`Nike Can't Go Back [ijKC17MK8TE].jpg` ↔ 同名 `.mp4` → `video_id`。
2. 全角标点：`War, Murder & Stellantis： Is it Finally Over for Alfa Romeo？.png` ↔ 同名 `.mp4` → `same_name`。
3. 弯引号：`Amazon’s New Grand Tour Hosts Are Already Dividing Fans [loPHlbJKaj8].webp` → `video_id`。
4. 无 ID 且同名：`IShowSpeed accidentally discovers ... world.jpg` ↔ `.mp4` → `same_name`。
5. 尾部噪声词：`Where EVERY F1 driver lives [u3tCXIssTKk]_封面.jpg` → `same_name`（或 `video_id`，按实现顺序断言 `method in {...}`，文档要求实现顺序为 ID 优先，故断言 `video_id`）。
6. 相似度：把某标题截断 20% → `similarity`，且 `0.85 <= score < 1.0`。
7. 一张封面命中多个同名任务 → 取 `created_at` 最新，`note` 含 `还有 1 个同名任务`。
8. 多张封面命中同一任务 → 只保留最优一张，另一张进 `unmatched`。
9. 完全无关的封面名 → `unmatched`。
10. 空列表 / 无任务的退化输入不抛异常。

### 8.2 `tests/test_cover_api.py`（端点直调，离线）

- 用 `monkeypatch.setattr(backend_config, "UPLOAD_DIR", tmp_path)` 隔离磁盘；DB 用 `tests/conftest.py` 已指向的临时 sqlite（`await init_db()` 建表）。
- 直接 `await` 端点函数并传实参（**不要** `TestClient`，避免引入 httpx）。
- 覆盖：上传→候选→confirm（keep/discard 两条）→`cover_path` 落库→`/download/{id}/cover` 返回 200→预览 404/200→pending 列表→pending 手动绑定→DELETE pending→删除任务后封面文件消失。
- 断言用唯一 `task_id`（uuid）避免与其他用例共享表互相干扰。

### 8.3 回归

`python -m pytest` 全量必须绿；不得修改既有测试的预期来"适配"新代码。

## 9. 文档同步

`docs/product-contracts.md` 追加一节「封面」，至少写清：

- 封面是**用户素材**，不是派生产物；不参与状态机，不阻塞/解锁任何阶段与下载按钮。
- 存储位置在 `uploads/covers/`，因此 `重新制作` 不清封面、`删除任务` 清封面、`一键清理` 连带清封面。
- 未匹配封面进 `uploads/covers/pending/`，可下载、可手动绑定，不随任务删除消失。

## 10. 证据要求（本方案的验收核心）

执行完成后必须新建 `docs/cover-upload-evidence.md`，按下面 6 项逐条粘贴**原始输出**（不要只写"已通过"）：

| 编号 | 证据 | 要求 |
|---|---|---|
| E1 | 全量测试 | `python -m pytest` 最后 20 行，含 `passed` 数量与耗时；必须全绿 |
| E2 | 新增用例逐条 | `python -m pytest tests/test_cover_matching.py tests/test_cover_api.py -v` 完整用例名列表 |
| E3 | 真实文件名干跑 | 只读 `tasks.db` 取 17 条 `original_filename`，用同名换扩展名 + 1 张随机名构造封面清单，调用 `match_covers()` 打印"封面 → 任务 | method | score"表格。期望：16 条命中、1 条未匹配。**不得写库** |
| E4 | 接口链路实跑 | 临时目录 + 临时 DB 起 `uvicorn`，用 `curl.exe` 依次 upload → confirm → tasks 列表含 `cover_path` → download cover（贴 `HTTP 200` 与响应摘要）。也可用 8.2 的测试输出替代，但需在证据里说明选择 |
| E5 | 前端可运行 | 历史页实际打开一次，确认：弹窗能出匹配表、卡片出现缩略图/缺封面占位、封面下载返回图片、池子卡片能列出并绑定。贴截图或控制台无报错的文字说明 + `/api/tasks` 响应中含 `cover_path` 的片段 |
| E6 | 提交状态 | `git log --oneline -1` 与 `git status --short`（应为空） |

E3 的干跑脚本可以是一次性临时文件，**不需要提交**；但命令与输出必须贴进证据文档。

## 11. 执行顺序（每步自检后再往下）

1. `backend/covers.py` + `tests/test_cover_matching.py` → 只跑该文件，绿。
2. DB 列 + `init_db` 迁移 + `list_tasks` / `TaskResponse` 字段。
3. `backend/api/cover.py` + 注册路由 + `download.py` 扩展 + `_delete_task_files` 清封面。
4. `tests/test_cover_api.py` → 只跑该文件，绿。
5. 全量 `python -m pytest`，绿。
6. 前端四处改动。
7. 第 10 节证据 6 项，写 `docs/cover-upload-evidence.md`。
8. 本地提交：先 `git add -A`（确认 `git status` 里没有 `config.json` / `uploads/` / `output/` / `tasks.db`），再
   `git commit -m "封面：历史页批量补传封面并按视频ID匹配"`。

## 12. 回滚

单次 commit 可整体 revert；封面文件均在 `uploads/covers/` 下，删除不影响视频、字幕与任何产物。
