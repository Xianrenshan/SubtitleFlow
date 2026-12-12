# 封面补传缺陷修复 · 证据（E1~E7）

> 依据：`docs/cover-upload-fix-plan.md`（v2）第 5 节。
> 所有命令在 `d:\SubtitleFlow` 执行。E3/E4 一律使用临时目录 + 临时 DB
> （`C:\Users\mendy\AppData\Local\Temp\sf_cover_evidence`），真实 `tasks.db` 仅以 `mode=ro` 只读打开，
> 未向真实库写任何 `cover_path`。

## E1 全量测试

命令：

```
python -m pytest
```

输出（最后 10 行）：

```
tests/test_stage_dispatch.py::test_auto_mode_upload_still_lands_pending
  D:\SubtitleFlow\backend\api\upload.py:216: DeprecationWarning: datetime.datetime.utcnow() is deprecated and scheduled for removal in a future version. Use timezone-aware objects to represent datetimes in UTC: datetime.datetime.now(datetime.UTC).
    "created_at": __import__("datetime").datetime.utcnow().isoformat(),

tests/test_stage_pipeline.py: 14 warnings
  D:\SubtitleFlow\backend\pipeline\runner.py:78: DeprecationWarning: datetime.datetime.utcnow() is deprecated and scheduled for removal in a future version. Use timezone-aware objects to represent datetimes in UTC: datetime.datetime.now(datetime.UTC).
    await update_task(task_id, current_step=step_name, step_started_at=datetime.utcnow())

-- Docs: https://docs.pytest.org/en/stable/how-to/capture-warnings.html
268 passed, 228 warnings in 43.42s
```

结论：**268 passed / 0 failed**，无 `xfail`/`skip` 新增。

## E2 新增 / 修改用例

命令：

```
python -m pytest tests/test_cover_api.py -v -o addopts=""
```

输出（用例名与结果）：

```
tests/test_cover_api.py::test_upload_confirm_download_preview_chain PASSED [  6%]
tests/test_cover_api.py::test_unmatched_keep_goes_to_pending_pool PASSED [ 12%]
tests/test_cover_api.py::test_unmatched_discard_and_delete_pending PASSED [ 18%]
tests/test_cover_api.py::test_upload_rejects_bad_files_without_writing PASSED [ 25%]
tests/test_cover_api.py::test_oversize_cover_is_rejected PASSED          [ 31%]
tests/test_cover_api.py::test_physical_name_is_validated PASSED          [ 37%]
tests/test_cover_api.py::test_bind_to_missing_task_is_not_fatal PASSED   [ 43%]
tests/test_cover_api.py::test_delete_task_files_removes_cover PASSED     [ 50%]
tests/test_cover_api.py::test_rebinding_overwrites_and_drops_old_extension PASSED [ 56%]
tests/test_cover_api.py::test_title_with_ellipsis_binds_ok PASSED        [ 62%]
tests/test_cover_api.py::test_confirm_continues_after_bad_binding PASSED [ 68%]
tests/test_cover_api.py::test_pending_keeps_original_display_name PASSED [ 75%]
tests/test_cover_api.py::test_pending_preview_and_download_use_physical_name PASSED [ 81%]
tests/test_cover_api.py::test_long_title_is_not_truncated_in_display_name PASSED [ 87%]
tests/test_cover_api.py::test_same_display_name_in_one_batch_no_collision PASSED [ 93%]
tests/test_cover_api.py::test_missing_meta_falls_back_to_physical_name PASSED [100%]
======================= 16 passed, 26 warnings in 5.27s =======================
```

结论：16 条全绿；`test_path_traversal_is_rejected` 已改为 `test_physical_name_is_validated`
（不再断言"含 `..` 的文件名一律拒绝"），第 4 节 8 个用例全部落地。

## E3 真实标题回归（核心）

脚本 `e3_real_titles.py`：只读真实 `tasks.db` 的 17 条 `original_filename`；临时 DB + 临时 UPLOAD_DIR；
用真实标题构造同名 `.jpg`，走 `upload_covers` → `confirm_covers`。

关于第 3 条标题的口径说明：方案里点名的 `Inside Richard Hammond's 30 Million Pound Empire...`
**已不在当前 `tasks.db` 的 17 条里**（当前库只保留了 2 条含 `...` 的标题）。该标题仍以真实落盘名
`10_Inside Richard Hammond's 30 Million Pound Empire...jpg` 残留在旧 staging 目录中，本用例按该原始标题
字符串在**临时 DB** 里补了一条同名任务，因此三条封面用的都是真实标题文本。

命令：

```
python C:\Users\mendy\AppData\Local\Temp\sf_cover_evidence\e3_real_titles.py
```

输出：

```
[real tasks.db] total=17
[real tasks.db] 含 '...' 的标题 2 条：
    I Watched EVERY MINUTE Of Nico Paz... He ONLY Has One Weakness [g6nPrQhamdU].mp4
    The Most Offensive Top Gear Episodes....In The World [Dh7lHkQImLI].mp4
[temp db] seeded: [('e3task-0', 'I Watched EVERY MINUTE Of Nico Paz... He ONLY Has One Weakness [g6nPrQhamdU].mp4'), ('e3task-1', 'The Most Offensive Top Gear Episodes....In The World [Dh7lHkQImLI].mp4'), ('e3task-2', "Inside Richard Hammond's 30 Million Pound Empire....mp4")]
[upload] items:
    {"stored_name": "00_1826b2a0.jpg", "display_name": "I Watched EVERY MINUTE Of Nico Paz... He ONLY Has One Weakness [g6nPrQhamdU].jpg", "task_id": "e3task-0", "task_filename": "I Watched EVERY MINUTE Of Nico Paz... He ONLY Has One Weakness [g6nPrQhamdU].mp4", "method": "video_id", "score": 1.0, "note": ""}
    {"stored_name": "01_85655d47.jpg", "display_name": "The Most Offensive Top Gear Episodes....In The World [Dh7lHkQImLI].jpg", "task_id": "e3task-1", "task_filename": "The Most Offensive Top Gear Episodes....In The World [Dh7lHkQImLI].mp4", "method": "video_id", "score": 1.0, "note": ""}
    {"stored_name": "02_a5e350d9.jpg", "display_name": "Inside Richard Hammond's 30 Million Pound Empire....jpg", "task_id": "e3task-2", "task_filename": "Inside Richard Hammond's 30 Million Pound Empire....mp4", "method": "same_name", "score": 1.0, "note": ""}
[upload] unmatched: []
[confirm] {
  "bound": [
    {
      "task_id": "e3task-0",
      "cover_path": "C:\\Users\\mendy\\AppData\\Local\\Temp\\sf_cover_evidence\\uploads\\covers\\e3task-0.jpg"
    },
    {
      "task_id": "e3task-1",
      "cover_path": "C:\\Users\\mendy\\AppData\\Local\\Temp\\sf_cover_evidence\\uploads\\covers\\e3task-1.jpg"
    },
    {
      "task_id": "e3task-2",
      "cover_path": "C:\\Users\\mendy\\AppData\\Local\\Temp\\sf_cover_evidence\\uploads\\covers\\e3task-2.jpg"
    }
  ],
  "failed": [],
  "kept": [],
  "discarded": []
}
[staging 残留] []
[covers 已绑定] ['e3task-0.jpg', 'e3task-1.jpg', 'e3task-2.jpg']
[pending] 无 pending 目录
```

结论：**bound 3 / failed 0 / kept 空**，`staging` 目录已被清空（`[]` 且无 pending 目录残留），
`cover_path` 全部落在临时 uploads。修复前这三个名字会被 `".." in name` 判成路径穿越并整批 400。

## E4 池子原名与可下载

临时服务（`UPLOAD_DIR` / `OUTPUT_DIR` / `LOG_DIR` / `SUBTITLEFLOW_DATABASE_URL` / `SUBTITLEFLOW_CONFIG`
全部指向临时目录）跑在 `http://127.0.0.1:8123`，封面名为 109 字符、含 `...` 的未匹配标题。

命令：

```
# 1) upload
curl.exe -s -F "files=@...\An Unmatched Cover With A Very Long Original Title That Must Not Be Truncated... and Should Stay Readable.jpg" http://127.0.0.1:8123/api/covers/upload
# 2) confirm(keep)
curl.exe -s -X POST -H "Content-Type: application/json" --data-binary "@confirm_body.json" http://127.0.0.1:8123/api/covers/confirm
# 3) list
curl.exe -s http://127.0.0.1:8123/api/covers/pending
# 4) download 响应头
curl.exe -s -D - -o NUL http://127.0.0.1:8123/api/covers/pending/<物理名>/download
```

输出：

```
== 1) upload cover with very long unmatched title ==
display_name length = 109
stored_name         = 00_6214fa7f.jpg
{"batch_id":"53a26604-f07d-47db-ba69-523e25d6b58f","items":[],"unmatched":[{"stored_name":"00_6214fa7f.jpg","display_name":"An Unmatched Cover With A Very Long Original Title That Must Not Be Truncated... and Should Stay Readable.jpg"}]}
== 2) confirm (keep) ==
{"bound":[],"failed":[],"kept":["An Unmatched Cover With A Very Long Original Title That Must Not Be Truncated... and Should Stay Readable.jpg"],"discarded":[]}
== 3) GET /api/covers/pending ==
{"covers":[{"name":"f2b65a251450.jpg","display_name":"An Unmatched Cover With A Very Long Original Title That Must Not Be Truncated... and Should Stay Readable.jpg","size":132279,"uploaded_at":"2026-12-12T11:53:57.473703+00:00"}]}
== 4) download response headers ==
HTTP/1.1 200 OK
date: Sat, 12 Dec 2026 11:53:57 GMT
server: uvicorn
content-type: image/jpeg
content-disposition: attachment; filename*=utf-8''An%20Unmatched%20Cover%20With%20A%20Very%20Long%20Original%20Title%20That%20Must%20Not%20Be%20Truncated...%20and%20Should%20Stay%20Readable.jpg
content-length: 132279
last-modified: Sat, 12 Dec 2026 11:53:57 GMT
etag: "973589288ef30fdade645f704d8b1af1"
```

结论：池子条目 `name` 是 12 位纯 ASCII 物理名、`display_name` 是完整原名（109 字未截断）；
下载返回 **HTTP 200**，`Content-Disposition` 用原名（UTF-8 百分号编码形式）。

## E5 旧残留批次清理

命令（只删这一个目录，7 张已绑定封面未动）：

```powershell
$d = 'D:\SubtitleFlow\uploads\covers\staging\e2312b5d-2064-4690-b639-e1f9756e6e19'
$files = Get-ChildItem -LiteralPath $d -File
"delete before: files=$($files.Count) bytes=$(($files | Measure-Object Length -Sum).Sum)"
$files | ForEach-Object { $_.Name }
Remove-Item -LiteralPath $d -Recurse -Force
"exists after: $(Test-Path -LiteralPath $d)"
Get-ChildItem -Force D:\SubtitleFlow\uploads\covers | Select-Object Name,Length
```

输出：

```
delete before: files=18 bytes=1576776
files: 00_How Good at Ultimate Frisbee is Marques Brownlee A.jpg | 02_Rafa Benítez’s Liverpool： Inches from Perfection [.jpg | 04_The Force (Defensive Strategy) ｜ Ultimate Frisbee .jpg | 05_Horizontal Stack (Offense) ｜ Ultimate Frisbee Basi.jpg | 08_The Most Confusing Country in South America [lejWN.jpg | 10_Inside Richard Hammond's 30 Million Pound Empire...jpg | 11_The Biggest Meltdown In Sports [Lx2CQoGzDtE].jpg | 14_The ENTIRE History of Coca-Cola in 11 Minutes [_Ou.jpg | 15_I Watched EVERY MINUTE Of Nico Paz... He ONLY Has .jpg | 16_Clarkson, Hammond and May's Rarest Cars You Won't .jpg | 17_The British Football Experience [h4fZdjIxQjo].jpg | 18_The Highest Rated Season Of All Time [xc9QUK747-U].jpg | 19_Where EVERY F1 driver lives [u3tCXIssTKk].jpg | 20_How the Patriots dynasty collapsed under its own w.jpg | 21_The Most Offensive Top Gear Episodes....In The Wor.jpg | 22_How to Buy Success ft. Como FC [1POv-9P51Tc].jpg | 23_When You’re Accidentally A Generational Athlete [Q.jpg | 24_The Legend Of Top Gear’s Biggest Secret (The Stig).jpg
exists after: False
== uploads/covers 现状 ==

Name                                     Length
----                                     ------
staging
08f3d38d-2c5d-4dc5-9050-8a849a9fd5c4.jpg 56209
552e47c1-3238-4f27-8844-b80ec73341a0.jpg 76783
5adf8bbc-21be-4a6d-9791-890ac890eaaa.jpg 92685
693411d2-340b-4b4e-a76e-bea76f89d91e.jpg 109421
df476f4c-391a-4582-8831-470fb0a356ec.jpg 83865
ecdc4e9b-efe7-4af1-9192-7107a80ce7c4.jpg 76652
f36bae06-ac12-4477-a543-096a86038f6a.jpg 65076
staging 目录: 0 项
```

结论：删除前 **18 个文件 / 1,576,776 字节**；删除后目录不存在，`staging/` 为空；
`uploads/covers/` 下 7 张已绑定封面（DB 里 7 条 `cover_path` 指向的文件）全部保留未动。

## E6 前端实跑

**未执行**（经用户确认跳过）。

原因：本次会话使用的浏览器桥接会自动取消系统文件选择框——点击弹窗内
「把封面图拖到这里，或点击选择文件」不会弹出可操作的 Windows「打开」对话框（桌面级坐标点击也未出现），
因此无法自动把文件塞进 Element Plus 的 `<input type=file>`；`browser_upload_file` 只接受可见 input 的 ref，
而 `el-upload__input` 是 `display:none`。与用户确认后选择「跳过 E6」。

替代覆盖：E3 用同一对 `upload → confirm` 端点证明三条真实省略号标题 **bound 3 / failed 0**；
单测覆盖池子 `display_name` 保留原名、预览/下载走物理名、meta 丢失回退物理名、同批同名不冲突；
E4 覆盖池子列表与下载响应头。**前端"拖拽 → 开始匹配 → 勾选 → 确认绑定"这一段 UI 交互本轮未实跑。**

## E7 提交状态

命令：

```
git log --oneline -1
git status --short
```

输出：

```
16786b6 封面：物理名与显示名分离，修复真实标题省略号导致的确认中断
(无输出，工作区干净)
```

结论：修复提交为 **16786b6**；`git status --short` 无输出（未跟踪目录 `.trae-html-share-packages/`
已按用户确认删除，`config.json` / `tasks.db` / 真实 `uploads` 产物均未进入版本库），未 push。

> 本文件自身的 E7 小节以一次仅含本文档的补充提交归档，所以 `git log` 最新一条会显示该补充提交，
> 修复代码本体的提交仍是 `16786b6`。

