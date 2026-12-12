# 封面补传 · 缺陷修复方案（v2）

> 目标读者：一个新的执行窗口（AI）。本文件是唯一执行依据。
> **不复用** `docs/cover-upload-plan.md` 的旧实现细节：本文档对"物理文件名 / 显示名 / 校验"三处做了重新定义，
> 与该文档第 2.2 / 4.1 / 4.2 / 4.3 节冲突时，**以本文档为准**；其余章节（匹配算法、状态机解耦、存储根目录）仍然有效。

## 0. 为什么要有这一版（真实故障，不是假想）

用户真实上传了 25 张封面，结果只绑定成功 7 张，界面报错，18 张卡在暂存目录。

已核实的事实（磁盘 + DB + 回放校验）：

- `uploads/covers/` 下有 7 个 `<task_id>.jpg`，DB 里对应 7 条任务 `cover_path` 有值 —— 说明 `confirm` 处理到一半中断。
- `uploads/covers/staging/e2312b5d-2064-4690-b639-e1f9756e6e19/` 残留 18 个文件；`uploads/covers/pending/` 不存在 —— 说明"未匹配进池子"和"清 staging"两步都没执行。
- 把 18 个真实落盘名回放 `_safe_member_name`，3 个被拒：

```
拒绝: 10_Inside Richard Hammond's 30 Million Pound Empire...jpg
拒绝: 15_I Watched EVERY MINUTE Of Nico Paz... He ONLY Has .jpg
拒绝: 21_The Most Offensive Top Gear Episodes....In The Wor.jpg
detail=非法文件名: ...        （原因：'..' in name == True）
```

**根因 1（致命）**：`backend/api/cover.py::_safe_member_name` 用 `".." in name` 做路径穿越判断，
把标题里的省略号 `...` 当成路径穿越；抛出的 `HTTPException` 直接冒泡，**整批 400 中断**。
被拒的第 8 个绑定项（`...Nico Paz...`）恰好是视频 ID 命中、默认勾选的行，所以前面 7 条已绑、后面全断。

**根因 2**：staging 物理名用 `safe_base_name` 截断到 50 字符，长标题的视频 ID 被切掉，
且这个截断名会成为池子里的展示名 —— 违背"保留原文件名"的产品要求，两个长标题还可能互相覆盖。

**根因 3**：池子用"文件名"当 URL 路径段（`/api/covers/pending/<name>/preview`），
名字含 `..` 会被浏览器/ASGI 规范化掉；即使修好校验，这类封面在池子里也点不开。

**根因 4（契约违背）**：方案 4.2 要求"单条失败不连坐"，实现里一个 `HTTPException` 掀掉整批。

结论：**必须把"物理文件名"和"展示名"彻底解耦**，不能靠给标题做字符串清理来打补丁。

## 1. 硬约束

- 不新增依赖（继续不引 httpx / Pillow / pytest-asyncio）；测试直接 `await` 端点函数。
- 不改匹配算法（`backend/covers.py` 的 ID → 同名 → 相似度与冲突消解保持原样），本次只修存储、命名、校验、失败隔离。
- 不动状态机、runner、流水线、`output/` 目录。
- 不加 `xfail` / `skip`；`python -m pytest` 全绿。
- 唯一允许触碰真实 `uploads/` 的操作是第 7 节的"清理旧残留批次"，且必须在证据里记录删了哪些、多大。
- 不改真实 `tasks.db`（除非第 7 节明确要求；本方案不需要）。

## 2. 存储布局（新）

```
uploads/covers/<task_id><ext>                     已绑定，保持不变
uploads/covers/staging/<batch_id>/
    meta.json                                     {"<物理名>": "<原始文件名>", ...}
    <两位序号>_<uuid8><ext>                        物理名，纯 ASCII，不含标题
uploads/covers/pending/
    meta.json                                     {"<物理名>": "<原始文件名>", ...}
    <uuid12><ext>                                  物理名，纯 ASCII
```

规则：

- **物理名**只由服务端生成，字符集固定 `[A-Za-z0-9_-]` + 图片扩展名。
  staging：`f"{index:02d}_{uuid4().hex[:8]}{ext}"`；pending：`f"{uuid4().hex[:12]}{ext}"`。
- **展示名**一律存 `meta.json`，永远不参与路径拼接。
- `meta.json` 读写用一个小工具：文件不存在返回 `{}`；写入时先写 `meta.json.tmp` 再 `os.replace`
  （同目录原子替换，避免半截文件）。单进程个人工具，不做并发锁。
- 读取展示名缺失时**回退成物理名**，不抛异常（兼容历史残留）。

## 3. 代码改动

### 3.1 `backend/api/cover.py`（主要改动）

1. **删除** `_STAGING_PREFIX_RE`、`_pending_name()`、以及 `_safe_member_name` 里的 `".." in name` 判断。
2. 新增常量与工具：

```python
_PHYS_NAME_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}\.(?:jpg|jpeg|png|webp|bmp|gif)$", re.IGNORECASE)

def _read_meta(dir_path: Path) -> dict     # 缺文件/坏 JSON 返回 {}
def _write_meta(dir_path: Path, meta: dict) -> None   # tmp + os.replace
def _image_files(dir_path: Path) -> list[Path]        # 只返回文件名匹配 _PHYS_NAME_RE 的普通文件
def _check_phys_name(name: str) -> str                # 不匹配 _PHYS_NAME_RE -> 400（只此一条规则）
def _display_name(dir_path: Path, phys_name: str) -> str  # meta 缺失回退物理名
```

3. `upload_covers`：
   - 校验（扩展名/非空/20MB）逻辑不变，仍然"先整批校验后落盘"。
   - 物理名改为 `f"{index:02d}_{uuid.uuid4().hex[:8]}{ext}"`，**不再调用 `safe_base_name`**。
   - 落盘顺序：先写图片，最后写 `staging/meta.json`。
   - 匹配仍用**原始文件名**（`Path(f.filename).name`），返回体字段不变（`stored_name` 现在是短物理名，`display_name` 是原名）。

4. `confirm_covers`：
   - `existing = {p.name for p in _image_files(staging)}`；`meta = _read_meta(staging)`。
   - 逐条绑定：`stored_name` 不在 `existing` 里 → `failed`；其余每条**用 try/except Exception 包住**
     （含 `shutil.move`、`update_task`），异常只记 `failed`，**绝不中断整批**。
   - leftover：对 `existing` 里剩下的每张，新物理名 `uuid4().hex[:12] + ext`，移动到 `pending/`，
     `pending_meta[新名] = meta.get(旧物理名, 旧物理名)`，移动后从 `existing` 移除。
   - 最后合并写 `pending/meta.json`，再 `shutil.rmtree(staging)`（`ignore_errors=True`）。
   - 返回体字段不变。

5. pending 相关端点（`list / bind / delete / preview / download`）：
   - 路径参数 `name` 一律视为**物理名**，`_check_phys_name` 校验。
   - 绑定：`pending/<物理名>` → `covers/<task_id><ext>`，成功后从 `pending/meta.json` 删 key 并写回。
   - 删除：删文件 + 删 meta key。
   - `download`：`FileResponse(path, filename=_display_name(pending_dir, name))`，用原名做下载名。
   - `list`：返回 `name`（物理名）、`display_name`（原名）、`size`、`uploaded_at`；按 mtime 倒序。

6. `preview_task_cover`（`/cover/{task_id}/preview`）不变。

### 3.2 前端

- `frontend/templates/history-tab.html` 未匹配封面卡片：
  - `:key` / `img src` / `v-model` / 绑定 / 下载 / 删除 **继续用 `cover.name`**（物理名，URL 安全）。
  - 展示文案与 `:title` 改成 `cover.display_name`（第 76 行那一处）。
- `frontend/js/modules/useCover.js`：接口不需要改签名（`bindPendingCover(name)` 等仍传 `cover.name`）。
  只有 `pendingCovers` 的展示字段新增 `display_name`，模板消费即可。
- 弹窗（匹配表）不用改：已经在用 `display_name`。

### 3.3 `docs/product-contracts.md`

「封面」一节补两行：物理名/展示名分离、池子条目以物理名为 URL 标识、下载名用原名。

## 4. 测试计划

修改 `tests/test_cover_api.py`，新增用例（全部离线、tmp 目录 + 临时 DB）：

1. `test_title_with_ellipsis_binds_ok`：封面名 `15_I Watched EVERY MINUTE Of Nico Paz... He ONLY Has One Weakness.jpg`
   走 upload → confirm，断言绑定成功、`cover_path` 落库、staging 清空。**这是本次故障的回归用例。**
2. `test_confirm_continues_after_bad_binding`：一批里混一条不存在的 `stored_name`，断言其余正常条目仍绑定成功、
   `failed` 恰好 1 条、剩余条目仍进池子、staging 被清空。
3. `test_pending_keeps_original_display_name`：未匹配封面进池后，列表 `display_name == 原名`，
   而 `name` 匹配 `^[A-Za-z0-9_-]+\.jpg$` 且不含 `..`。
4. `test_pending_preview_and_download_use_physical_name`：`/pending/<物理名>/preview` 200；
   `download` 的 `Content-Disposition` 含原名（编码后形式即可）。
5. `test_long_title_is_not_truncated_in_display_name`：200+ 字符标题，upload 响应 `display_name` 与原名完全一致，
   `stored_name` 长度 < 30。
6. `test_same_display_name_in_one_batch_no_collision`：同一批两张同名文件，两个不同物理名，池子里两条都在。
7. `test_missing_meta_falls_back_to_physical_name`：手工删掉 `pending/meta.json` 后列表仍返回，`display_name == name`。
8. 把 `test_path_traversal_is_rejected` 改名为 `test_physical_name_is_validated`：
   断言 `../x.jpg`、`a/b.jpg`、`x.txt` 被拒；断言 `15_uuid1234.jpg` 通过。
   **不要再断言"含 `..` 的文件名一律拒绝"**（那正是被修掉的错误规则）。

`tests/test_cover_matching.py` 不改（匹配逻辑没动）；如新增用例，只允许纯追加。

## 5. 证据要求

新建 `docs/cover-upload-fix-evidence.md`，逐条贴原始输出：

| 编号 | 内容 | 要求 |
|---|---|---|
| E1 | 全量测试 | `python -m pytest` 最后 10 行，必须 `0 failed` |
| E2 | 新增/修改用例 | `python -m pytest tests/test_cover_api.py -v` 完整用例名与结果 |
| E3 | 真实标题回归（核心） | 临时 UPLOAD_DIR + 临时 DB，从 `tasks.db` 只读取 17 条 `original_filename`，挑出 3 条含 `...` 的（Nico Paz / Top Gear Episodes / Inside Richard Hammond's 30 Million Pound），用同名 `.jpg` 构造封面，走完 upload → confirm，贴响应 JSON：`bound` 3 条、`failed` 空、`kept` 空；再遍历临时 covers 目录证明 staging 已清空 |
| E4 | 池子原名与可下载 | 造一张超长未匹配标题封面 → confirm(keep) → 贴 `/api/covers/pending` 响应（`display_name` 是原名、`name` 是短物理名）→ 贴 `curl.exe -D -` 的 `Content-Disposition` 行与 HTTP 200 |
| E5 | 旧残留清理 | 删除 `uploads/covers/staging/e2312b5d-2064-4690-b639-e1f9756e6e19`；贴删除前的文件数/总字节数与删除后目录状态。**只删这一个目录，不动已绑定的 7 张封面** |
| E6 | 前端实跑 | 临时库副本 + 浏览器：拖入 3 张含 `...` 的真名封面 → 点「开始匹配」→ 勾选 → 「确认绑定」成功提示；卡片出现缩略图；再拖一张无关长标题图 → 池子里显示**完整原名**且能下载。贴关键 DOM 读数与控制台（应为空） |
| E7 | 提交状态 | `git log --oneline -1`、`git status --short`（应为空，未跟踪目录要清掉） |

E3/E4/E6 一律用临时目录与临时 DB，**不要往真实库里写 `cover_path`**（真实操作留给用户自己试）。

## 6. 执行顺序

1. 改 `backend/api/cover.py`（第 3.1 节）。
2. 改 `frontend/templates/history-tab.html` 池子展示字段。
3. 改 `tests/test_cover_api.py`（第 4 节，先改旧用例再补新用例）。
4. `python -m pytest tests/test_cover_api.py -v` 绿 → 全量 `python -m pytest` 绿。
5. 做 E3/E4（脚本用临时目录，命令与输出贴进证据）。
6. 做 E5（清理旧残留批次），记录数据。
7. 做 E6 前端实跑并截图。
8. 更新 `docs/product-contracts.md` 两行。
9. 写 `docs/cover-upload-fix-evidence.md`。
10. 提交：`git add -A` 后确认无 `config.json` / `tasks.db` / 真实 `uploads` 产物，
    `git commit -m "封面：物理名与显示名分离，修复真实标题省略号导致的确认中断"`，不要 push。

## 7. 旧数据处置（只此一项允许动真实 uploads）

- **保留**：`uploads/covers/<uuid>.jpg` 7 张已绑定封面 + DB 里 7 条 `cover_path`（它们是对的，不要重绑）。
- **删除**：`uploads/covers/staging/e2312b5d-2064-4690-b639-e1f9756e6e19`。
  理由：旧格式没有 `meta.json`，展示名已被截断、视频 ID 已丢失，无法可靠恢复；保留只会占空间。
- **不迁移**：用户会在修好后自己从浏览器重新拖一次那批原图（14 张会绑上、11 张进池子）。
- 清理前先统计文件数与总字节，写进 E5。

## 8. 风险与回滚

- 本次改动只涉及封面链路；`cover_path` 字段与已绑定文件不变，回滚只需 revert 一次提交。
- `meta.json` 是新增文件，旧数据缺少时自动回退，不会让池子报错。
- 若前端仍缓存旧 `history-tab.html`，会出现 `display_name` 未定义而显示空白：硬刷新即可（E6 必须验到这一点）。
