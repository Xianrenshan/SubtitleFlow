# 封面补传 · 验收证据

对应方案：`docs/cover-upload-plan.md`。本文件按该方案第 10 节 E1~E6 逐条贴**原始输出**。
所有命令均在仓库根目录 `d:\SubtitleFlow` 执行；E4/E5 使用**临时目录 + 临时数据库**，
真实的 `tasks.db` / `uploads/` / `output/` 全程只读或未被触碰。

---

## E1 全量测试

命令：

```bash
python -m pytest -p no:cacheprovider
```

输出（尾部）：

```text
tests\test_task_lifecycle.py::test_cancelled_task_is_not_resurrected_by_late_upload
  D:\SubtitleFlow\backend\database.py:50: DeprecationWarning: datetime.datetime.utcnow() is deprecated and scheduled for removal in a future version. Use timezone-aware objects to represent datetimes in UTC: datetime.datetime.now(datetime.UTC).
    base = datetime.utcnow()

tests\test_stage_dispatch.py::test_upload_only_lands_uploaded_and_is_not_consumed
tests\test_stage_dispatch.py::test_auto_mode_upload_still_lands_pending
  D:\SubtitleFlow\backend\api\upload.py:216: DeprecationWarning: datetime.datetime.utcnow() is deprecated and scheduled for removal in a future version. Use timezone-aware objects to represent datetimes in UTC: datetime.datetime.now(datetime.UTC).
    "created_at": __import__("datetime").datetime.utcnow().isoformat(),

tests\test_stage_pipeline.py: 14 warnings
  D:\SubtitleFlow\backend\pipeline\runner.py:78: DeprecationWarning: datetime.datetime.utcnow() is deprecated and scheduled for removal in a future version. Use timezone-aware objects to represent datetimes in UTC: datetime.datetime.now(datetime.UTC).
    await update_task(task_id, current_step=step_name, step_started_at=datetime.utcnow())

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
261 passed, 224 warnings in 46.87s
```

结论：**261 passed，全绿**，无 `xfail` / `skip`，未改动任何既有测试的预期。

---

## E2 新增用例逐条

命令：

```bash
python -m pytest tests/test_cover_matching.py tests/test_cover_api.py -v -p no:warnings -o addopts=""
```

输出：

```text
============================= test session starts =============================
platform win32 -- Python 3.12.2, pytest-9.1.1, pluggy-1.6.0
rootdir: D:\SubtitleFlow
configfile: pytest.ini
plugins: anyio-4.12.1, langsmith-0.8.0
collecting ... collected 20 items

tests/test_cover_matching.py::test_video_id_hit PASSED                   [  5%]
tests/test_cover_matching.py::test_fullwidth_punctuation_same_name PASSED [ 10%]
tests/test_cover_matching.py::test_curly_quote_video_id PASSED           [ 15%]
tests/test_cover_matching.py::test_no_id_same_name PASSED                [ 20%]
tests/test_cover_matching.py::test_trailing_noise_word_and_id_priority PASSED [ 25%]
tests/test_cover_matching.py::test_truncated_title_falls_back_to_similarity PASSED [ 30%]
tests/test_cover_matching.py::test_one_cover_matches_multiple_tasks_takes_latest PASSED [ 35%]
tests/test_cover_matching.py::test_multiple_covers_for_one_task_keep_best PASSED [ 40%]
tests/test_cover_matching.py::test_unrelated_cover_is_unmatched PASSED   [ 45%]
tests/test_cover_matching.py::test_degenerate_inputs PASSED              [ 50%]
tests/test_cover_matching.py::test_extract_video_id_and_normalize PASSED [ 55%]
tests/test_cover_api.py::test_upload_confirm_download_preview_chain PASSED [ 60%]
tests/test_cover_api.py::test_unmatched_keep_goes_to_pending_pool PASSED [ 65%]
tests/test_cover_api.py::test_unmatched_discard_and_delete_pending PASSED [ 70%]
tests/test_cover_api.py::test_upload_rejects_bad_files_without_writing PASSED [ 75%]
tests/test_cover_api.py::test_oversize_cover_is_rejected PASSED          [ 80%]
tests/test_cover_api.py::test_path_traversal_is_rejected PASSED          [ 85%]
tests/test_cover_api.py::test_bind_to_missing_task_is_not_fatal PASSED   [ 90%]
tests/test_cover_api.py::test_delete_task_files_removes_cover PASSED     [ 95%]
tests/test_cover_api.py::test_rebinding_overwrites_and_drops_old_extension PASSED [100%]

============================= 20 passed in 4.76s ==============================
```

结论：方案 8.1 的 10 条匹配用例 + 8.2 的端点链路用例全部覆盖并各自独立通过（另加
`extract_video_id/normalize_stem` 辅助函数一条）。第 11 条与方案 8.1 的差别只在用例拆分方式，
断言内容与方案一致。

---

## E3 真实文件名干跑（只读，不写库）

脚本：一次性临时文件 `C:\Users\mendy\AppData\Local\Temp\cover-e3-dryrun.py`（未提交）。
它用 `sqlite3` 以 `mode=ro` 只读打开 `tasks.db`，对 16 条带视频 ID 的 `original_filename`
同名换 `.jpg` 扩展名，再加 1 张随机名 `random_cover_2.jpg`，连同第 17 条无 ID 任务一起喂给
`match_covers()`。

命令：

```bash
$env:SUBTITLEFLOW_CONFIG='d:\SubtitleFlow\config.example.json'; python C:\Users\mendy\AppData\Local\Temp\cover-e3-dryrun.py
```

输出：

```text
任务数=17  封面数=17
封面                                                                             任务 | method | score
----------------------------------------------------------------------------------------------------------------------------------
Nike Can't Go Back [ijKC17MK8TE].jpg                                           Nike Can't Go Back [ijKC17MK8TE].mp4 | video_id | 1.0
This GREATEST Rivalry Changed Formula 1 Forever [a1d5aAx7R7w].jpg              This GREATEST Rivalry Changed Formula 1 Forever [a1d5aAx7R7w].mp4 | video_id | 1.0
How Chema Andrés TRANSFORMED Brighton Into DARK HORSES [nlEd4s09g-o].jpg       How Chema Andrés TRANSFORMED Brighton Into DARK HORSES [nlEd4s09g-o].mp4 | video_id | 1.0
Richard Hammond Reveals His ENTIRE Car Collection [45mY3XKra3M].jpg            Richard Hammond Reveals His ENTIRE Car Collection [45mY3XKra3M].mp4 | video_id | 1.0
Why Rappers Stopped Featuring on Pop Songs [4GwRnHnwjfk].jpg                   Why Rappers Stopped Featuring on Pop Songs [4GwRnHnwjfk].mp4 | video_id | 1.0
Bentley Is (Finally) Getting What They Deserve [xY39P7sA58s].jpg               Bentley Is (Finally) Getting What They Deserve [xY39P7sA58s].mp4 | video_id | 1.0
Clarkson, Hammond and May's Rarest Cars You Won't Believe They Own [2ypVKxHP9UU].jpg Clarkson, Hammond and May's Rarest Cars You Won't Believe They Own [2ypVKxHP9UU].mp4 | video_id | 1.0
I Watched EVERY MINUTE Of Nico Paz... He ONLY Has One Weakness [g6nPrQhamdU].jpg I Watched EVERY MINUTE Of Nico Paz... He ONLY Has One Weakness [g6nPrQhamdU].mp4 | video_id | 1.0
How Every Legendary Rapper Died (part 2) [gI0RrTKVPLE].jpg                     How Every Legendary Rapper Died (part 2) [gI0RrTKVPLE].mp4 | video_id | 1.0
War, Murder & Stellantis： Is it Finally Over for Alfa Romeo？ [fyKZKPevxYE].jpg War, Murder & Stellantis： Is it Finally Over for Alfa Romeo？ [fyKZKPevxYE].mp4 | video_id | 1.0
Amazon’s New Grand Tour Hosts Are Already Dividing Fans [loPHlbJKaj8].jpg      Amazon’s New Grand Tour Hosts Are Already Dividing Fans [loPHlbJKaj8].mp4 | video_id | 1.0
Where EVERY F1 driver lives [u3tCXIssTKk].jpg                                  Where EVERY F1 driver lives [u3tCXIssTKk].mp4 | video_id | 1.0
Neymar 2017-2018 The Highest Rated Season Of All Time [xc9QUK747-U].jpg        Neymar 2017-2018 The Highest Rated Season Of All Time [xc9QUK747-U].mp4 | video_id | 1.0
The Most Offensive Top Gear Episodes....In The World [Dh7lHkQImLI].jpg         The Most Offensive Top Gear Episodes....In The World [Dh7lHkQImLI].mp4 | video_id | 1.0
The Legend Of Top Gear’s Biggest Secret (The Stig) [D59IRioYmw0].jpg           The Legend Of Top Gear’s Biggest Secret (The Stig) [D59IRioYmw0].mp4 | video_id | 1.0
How to Buy Success ft. Como FC [1POv-9P51Tc].jpg                               How to Buy Success ft. Como FC [1POv-9P51Tc].mp4 | video_id | 1.0
random_cover_2.jpg                                                             <未匹配>
----------------------------------------------------------------------------------------------------------------------------------
命中=16  未匹配=1
```

结论：**16 条命中、1 条未匹配**，与方案预期一致；17 条真实文件名里 16 条凭 11 位视频 ID
直接命中（全角冒号/问号、弯引号均不影响）。第 17 条 `IShowSpeed ...`（无 ID）本轮未给它配同名封面，
最后一行随机名封面按预期进未匹配。**全程只读，未写库、未改文件。**

---

## E4 接口链路实跑（临时目录 + 临时 DB + uvicorn + curl.exe）

环境（不碰真实数据）：

```env
SUBTITLEFLOW_CONFIG=d:\SubtitleFlow\config.example.json
UPLOAD_DIR=C:\Users\mendy\AppData\Local\Temp\cover-e4\uploads
OUTPUT_DIR=C:\Users\mendy\AppData\Local\Temp\cover-e4\output
SUBTITLEFLOW_DATABASE_URL=sqlite+aiosqlite:///C:/Users/mendy/AppData/Local/Temp/cover-e4/tasks.db
```

种子：临时库里建 2 条 `success` 任务（`Nike Can't Go Back [ijKC17MK8TE].mp4` 与一条无 ID 的
`IShowSpeed ...`），用 `python -m uvicorn backend.main:app --host 127.0.0.1 --port 8123` 起服务。

1）upload：

```text
curl.exe -s -F "files=@...\NikeCanNotGoBack [ijKC17MK8TE].jpg" http://127.0.0.1:8123/api/covers/upload
{"batch_id":"45f1e6fa-e41c-45e7-9aff-fa550363c43f","items":[{"stored_name":"00_NikeCanNotGoBack [ijKC17MK8TE].jpg","display_name":"NikeCanNotGoBack [ijKC17MK8TE].jpg","task_id":"11111111-1111-4111-8111-111111111111","task_filename":"Nike Can't Go Back [ijKC17MK8TE].mp4","method":"video_id","score":1.0,"note":""}],"unmatched":[]}
```

2）confirm（`unmatched_action=keep`）：

```text
{"bound":[{"task_id":"11111111-1111-4111-8111-111111111111","cover_path":"C:\\Users\\mendy\\AppData\\Local\\Temp\\cover-e4\\uploads\\covers\\11111111-1111-4111-8111-111111111111.jpg"}],"failed":[],"kept":[],"discarded":[]}
```

3）`/api/tasks` 响应含 `cover_path`（截取该条）：

```json
{"task_id":"11111111-1111-4111-8111-111111111111","status":"success","original_filename":"Nike Can't Go Back [ijKC17MK8TE].mp4","cover_path":"C:\\Users\\mendy\\AppData\\Local\\Temp\\cover-e4\\uploads\\covers\\11111111-1111-4111-8111-111111111111.jpg"}
```

4）下载封面 + 预览：

```text
curl.exe -s -o downloaded_cover.jpg -w "HTTP %{http_code}  size=%{size_download}  type=%{content_type}\n" http://127.0.0.1:8123/api/download/1111.../cover
HTTP 200  size=12  type=image/jpeg
preview_bound=200
preview_bare=404
```

结论：**upload → confirm → `cover_path` 落库 → `/api/download/{id}/cover` 200（image/jpeg）→
有封面预览 200 / 无封面 404** 全链路通过；`staging` 目录在确认后被清空。
说明：方案第 7 节要求"单张 > 20MB 二选一并在证据里写明"，这里选 **413**（`detail` 点名文件），
由 `test_oversize_cover_is_rejected` 守住。

---

## E5 前端可运行（历史页实跑）

环境：另起一份**临时库副本**（`copy tasks.db` → 临时目录，含 17 条真实文件名），
`UPLOAD_DIR` 指向临时目录，`python -m uvicorn backend.main:app --port 8124`；
浏览器打开 `http://127.0.0.1:8124/`，切到「任务历史」。

实测结果：

| 检查项 | 结果 |
|---|---|
| 卡片缩略图 / 缺封面占位 | 已绑定封面的 Nike 卡片显示缩略图，其余 16 张显示虚线「缺封面」 |
| 工具栏「🖼 封面」按钮 → 弹窗 | 打开「批量补封面」弹窗（拖拽区 + 开始匹配 + 确认绑定 N 张） |
| 未匹配封面池 | 列出 `unmatched_sample.png`，带「绑定到…」下拉 + 绑定/下载/删除 |
| 池子手动绑定 | 下拉列出 17 个任务（filterable），选中后点「绑定」→ 提示「已绑定封面」，池子消失（`未匹配封面` 计数 0），该任务卡片出现缩略图（`thumbs` 由 1 变 2） |
| 封面下载按钮 | 点击后新标签页地址为 `http://127.0.0.1:8124/api/download/7dbbb2b9-ad67-41f7-8e34-f7c8a2de5f10/cover`，返回图片附件 |
| 控制台 | `browser_console_messages` 返回 `[]`，无报错 |

关键 DOM 读数（浏览器内 `evaluate` 原样返回）：

```json
{"missing":16,"poolCount":"1","poolText":true,"selectOptions":1,"thumbs":1}
```

绑定后：

```json
{"poolCount":"none","poolVisible":false,"thumbs":2,"toast":"已绑定封面"}
```

`/api/tasks` 响应中含 `cover_path` 的片段（同一临时服务）：

```json
[{"task_id": "7dbbb2b9-ad67-41f7-8e34-f7c8a2de5f10", "filename": "Nike Can't Go Back [ijKC17MK8TE].mp4", "cover_path": "C:\\Users\\mendy\\AppData\\Local\\Temp\\cover-e5-run\\uploads\\covers\\7dbbb2b9-ad67-41f7-8e34-f7c8a2de5f10.png"}]
```

截图：`C:\Users\mendy\AppData\Local\Temp\trae\screenshots\cover_thumbnail.jpg`（卡片缩略图）、
`...\cover_dialog.jpg`（批量补封面弹窗）。

**本轮实跑抓出并修掉的两个前端缺陷（不是"顺手重构"，是功能不工作）**：

1. 刷新历史页后「未匹配封面」区块不显示——`pendingCovers` 只在打开弹窗时拉取。
   改为切到历史页就 `fetchPendingCovers()`。
2. 「绑定到…」下拉为空——`fetchCoverTaskOptions` 未从 `useCover` 导出，调用处直接抛错。
   补导出，并在切到历史页时一并拉取候选任务。

两处修好后重跑上述步骤，即上表的 PASS 结果。

---

## E6 提交状态

命令：

```bash
git log --oneline -1
git status --short
```

输出：

```text
e30f2b3 封面：历史页批量补传封面并按视频ID匹配
----- git status --short -----
（空）
```

结论：功能提交为 `e30f2b3`，工作区干净（`git status --short` 无输出）。
提交前已核对 `git status --short` 的暂存清单只含本轮 16 个文件，
**没有** `config.json` / `uploads/` / `output/` / `tasks.db`；未 push。

> 说明：本节的原始输出只能在提交之后录得，因此 E6 由一条紧随其后的纯文档提交补录；
> 代码与测试都在 `e30f2b3` 这一个提交里。

