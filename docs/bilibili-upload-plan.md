# B站自动投稿方案

状态：待实施（P0 起）
前置阅读：`AGENTS.md`（验收标准）、`docs/product-contracts.md`（状态机）、`docs/video-distribution-copy-sop.md`（文案标准）

## 0. 一句话

在现有流水线外围挂一层「发布」：文案 Agent 把标题/简介/广告段写成 `_publish.json`，
网页卡片上选标题、选版本、选定时、选合集，后端调 B站 web 接口完成投稿。

**流水线 4 步不改，现有 9 态任务状态机不改，原文案 SOP 不删。**

## 1. 目标与非目标

### 目标

1. 每个任务产出结构化的文案文件 `output/<task_id>/<base>_publish.json`（标题候选、简介、广告段）。
2. 历史页卡片上新增「发布」入口，弹窗内可：看广告段、选原版/裁剪版、选标题、改简介、填标签/分区、选封面、选合集、设定时。
3. 后端完成：封面上传、视频分片上传、投稿提交、定时发布、加入合集。
4. 发布记录独立存储，可回看 BV 号、状态、失败原因。

### 非目标（明确不做）

- 不改流水线 4 步（`backend/pipeline/*`）。
- 不改现有 9 态任务状态机（`uploading/pending/processing/uploaded/asr_done/translated/success/failed/cancelled`）。
- 不做 CC 字幕上传（字幕已烧录进画面）。
- 不删原文案 SOP，不做 txt 解析器。
- 不做扫码登录 / 密码登录（Cookie 手工填，后续可选增强）。
- 不引入构建系统、前端测试框架、CI。
- 不引入新 Python 依赖（HTTP 用已有的 `requests`）。

## 2. 现状与复用点

| 已有能力 | 位置 | 复用方式 |
|---|---|---|
| 产物路径推导 | `backend/pipeline/artifacts.py: artifact_paths()` | 新增 `publish.json` 路径时复用 `output_dir` 与 `base` |
| 裁剪（去广告） | `backend/api/crop.py`、`backend/pipeline/crop_service.py` | 弹窗「去裁剪」跳现有功能；裁剪产物 `crop_<id>_subtitled.mp4` 作为发布源 |
| 封面存储 | `backend/api/cover.py`、`TaskDB.cover_path` | 直接读 `cover_path` 上传 |
| 11 位视频 ID 解析 | `backend/covers.py: extract_video_id()` | 拼转载来源 `https://www.youtube.com/watch?v=<id>` |
| 后台任务 + 状态轮询 | `backend/api/crop.py: _run_crop()` + `frontend/js/modules/useCrop.js` | 上传任务照抄这个模式 |
| 配置读写与掩码 | `backend/api/config.py` | 新增 `bili` 段的掩码/还原 |
| 弹窗组件 | `frontend/templates/crop-dialog.html` + `useCrop.js` | 新弹窗同构 |

## 3. 数据契约

### 3.1 文案文件 `_publish.json`

路径：`output/<task_id>/<base>_publish.json`（`<base>` 与 `artifacts.py: safe_base_name()` 一致）

```json
{
  "titles": [
    "耐克回不去了",
    "姆巴佩不要钱，要的是当股东",
    "市值跌掉八成，耐克的问题不在姆巴佩",
    "六十年的耐克，正在忘记自己是谁"
  ],
  "summary": "2026年，姆巴佩在生涯巅峰离开代言多年的耐克……",
  "ads": [
    {
      "start": "00:11:03,250",
      "end": "00:12:02,995",
      "type": "硬广口播+折扣码",
      "action": "delete",
      "note": "删掉后下一句直接进2017年战略，语义衔接"
    }
  ],
  "tags_suggest": ["耐克", "姆巴佩", "体育商业"]
}
```

校验规则（服务端读取时执行，不合规则在弹窗标红，**不静默丢弃**）：

| 字段 | 规则 |
|---|---|
| `titles` | 数组，2–6 条；每条 strip 后 1–80 字符 |
| `summary` | 字符串，strip 后 1–2000 字符 |
| `ads` | 数组，可为空；每项 `start`/`end` 必须匹配 `^\d{2}:\d{2}:\d{2},\d{3}$`；`start < end` |
| `ads[].type/action/note` | 可选字符串 |
| `tags_suggest` | 可选，≤10 项，逗号拼接后总长 ≤200 |

字段全部缺失或 JSON 解析失败 → 视为「无文案」，弹窗显示「未生成文案，请让 Agent 补」，不报 500。

### 3.2 数据表 `publishes`

新增 SQLAlchemy 模型 `PublishRecord`（`backend/models.py` 追加，**不改动现有 `TaskDB` / `TaskStatus` / `CropRecord`**）：

```
publish_id     String  PK
task_id        String  非空、索引
crop_id        String  可空（空 = 原版）
video_path     String  非空（提交时实际使用的文件绝对路径）
title          String  非空
summary        String  可空
tags           String  可空（逗号分隔）
tid            Integer 可空
cover_path     String  可空
timing         DateTime 可空（空 = 立即发布）
season_id      Integer 可空
status         String  默认 draft：draft/uploading/submitting/submitted/published/failed
progress       Integer 默认 0（0-100，上传/提交进度）
bvid           String  可空
aid            Integer 可空
cid            Integer 可空
error_message  String  可空
created_at     DateTime
updated_at     DateTime
```

建表方式：`init_db()` 里的 `Base.metadata.create_all` 会自动建新表，**不需要写 ALTER 迁移**。

状态语义：

- `draft`：已创建记录，尚未开始上传
- `uploading`：分片上传中
- `submitting`：文件已传完，正在调投稿接口
- `submitted`：投稿成功，等审核
- `published`：审核通过 / 定时已放出（由状态查询回写）
- `failed`：任一环节失败，`error_message` 记录原因

幂等约束：同一 `(task_id, crop_id)` 存在 `submitted` / `published` 记录时，`/api/publish/submit` 直接拒绝，
除非请求显式带 `force: true`。**不允许同一视频重复投稿。**

## 4. 后端设计

### 4.1 新增文件

```
backend/publishing/__init__.py
backend/publishing/draft.py       # 纯函数：读取/校验 _publish.json（无 IO 依赖网络）
backend/publishing/client.py      # B站 HTTP 封装：Cookie、csrf、错误码分类、分片上传
backend/publishing/service.py     # 编排：上传 → 投稿 → 加合集，进度回写 DB
backend/api/publish.py            # FastAPI 路由
```

修改文件（仅限以下几处）：

- `backend/models.py`：追加 `PublishRecord`
- `backend/api/__init__.py`：`include_router(publish.router)`
- `backend/api/config.py`：新增 `BiliConfig` 模型、`bili` 段掩码与还原
- `config.example.json`：新增 `bili` 段
- `frontend/index.html`：挂载 `<publish-dialog>`
- `frontend/js/app.js`：import + 注册组件 + 装配 `usePublish`
- `frontend/templates/history-tab.html`：卡片加一个「📤 发布」按钮
- 新增 `frontend/templates/publish-dialog.html`、`frontend/js/modules/usePublish.js`

### 4.2 纯函数（必须可离线测试）

`backend/publishing/draft.py`：

```python
PUBLISH_FILENAME_SUFFIX = "_publish.json"

def publish_json_path(task_id: str, original_filename: str) -> Path      # 复用 artifacts.artifact_paths
def parse_publish_json(raw: str) -> tuple[dict | None, list[str]]         # 返回 (草稿, 错误列表)
def validate_publish_draft(data: dict) -> list[str]                      # 返回错误列表，空 = 合法
def parse_timecode(text: str) -> float                                   # "HH:MM:SS,mmm" → 秒
```

`backend/publishing/client.py` 里的纯函数：

```python
def classify_bili_error(code: int, message: str) -> str                  # 返回 'cookie_expired' / 'csrf_invalid' / 'other'
def build_archive_payload(...) -> dict                                   # 组装投稿 body，便于单测字段
def extract_video_id(name: str) -> str | None                            # 直接 import backend.covers，不重写
```

### 4.3 B站客户端（P1/P2）

全部走 `requests`，在 `asyncio.to_thread` 里调用；**不新增依赖**。

| 函数 | 接口 | 说明 |
|---|---|---|
| `check_login(sess)` | `GET /x2/creative/web/seasons?pn=1&ps=1` | `code == -101` → Cookie 失效 |
| `fetch_partitions(sess)` | `GET /x/web/archive/typeid` | 进程内缓存，返回 tid/name 树 |
| `upload_cover(sess, path)` | `POST /x/vu/web/cover/up` | base64 上传，返回 URL。**不做尺寸校验**，B站 拒绝时原样透出 message |
| `preupload(sess, file_path)` | `POST /x/vu/web/preupload` | 返回上传线路与鉴权，拿 `biz_id`（即 cid） |
| `upload_chunks(...)` | upos 分片 PUT | 带进度回调 `on_progress(sent, total)` |
| `submit_archive(sess, payload)` | `POST /x/vu/web/add/v3?csrf=<bili_jct>` | 返回 `bvid` / `aid` |
| `list_seasons(sess)` | `GET /x2/creative/web/seasons` | 合集下拉数据 |
| `add_to_season(sess, aid, cid, season_id)` | `POST /x2/creative/web/season/section/episodes/add` | 投稿后追加（兜底路径） |

投稿 body（最小集，字段以实测为准）：

```json
{
  "videos": [{"filename": "<预上传返回>", "title": "<标题>", "desc": "", "cid": <biz_id>}],
  "cover": "<封面上传返回的 URL>",
  "cover43": "",
  "title": "<标题>",
  "copyright": 2,
  "source": "https://www.youtube.com/watch?v=<11位ID>",
  "tid": 0,
  "tag": "标签1,标签2",
  "desc_format_id": 9999,
  "desc": "<简介>",
  "recreate": -1,
  "dynamic": "",
  "interactive": 0,
  "act_reserve_create": 0,
  "no_disturbance": 0,
  "no_reprint": 0,
  "subtitle": {"open": 1, "lan": ""},
  "dolby": 0,
  "lossless_music": 0,
  "up_selection_reply": false,
  "up_close_reply": false,
  "up_close_danmu": false,
  "web_os": 3
}
```

说明：
- `copyright=2` 转载，必须带 `source`（由文件名里的 11 位 ID 生成）。
- `subtitle.open=1` 表示**不启用**字幕投稿（本项目字幕已烧录）。
- `no_reprint` 在社区文档中语义有矛盾（0/1 谁允许转载），**以实测为准**，默认 0。
- 定时（P2 已实现）：body 里 `timing` 用**秒级时间戳**（`int(epoch_seconds)`，0 = 立即发布，
  与 B站 web 端默认值一致）。naive datetime 按**服务器本地时区（北京时间）**解释，不当 UTC；
  窗口为 +2 小时 ~ +15 天，`POST /api/publish/submit` 越界返回 400 并说明规则。
  **B站 是否接受该字段值（尤其非 0 值），待实测**——本阶段未做真实投稿。
- 合集（P2 已实现）：投稿 body 带 `season_id`；若 `add/v3` 返回错误（-101/-111 除外），
  去掉 `season_id` 重投一次，成功后调 `add_to_season(sess, aid, cid, season_id)` 兜底。
  兜底失败不改 `submitted`，只把原因写进 `error_message`（不能让用户以为稿没投出去）。
  **`add/v3` 究竟认不认 `season_id`、兜底接口是否必要，待实测**。

### 4.4 API

```
GET  /api/publish/draft/{task_id}
     返回：{ task_id, has_draft, draft, errors[], video{original, exists}, crops[], cover, publishes[] }
     说明：一次拿全弹窗所需数据；has_draft=false 时前端显示「未生成文案」

POST /api/publish/submit
     body: { task_id, crop_id|null, title, summary, tags, tid, cover_path,
             timing|null, season_id|null, force?: false }
     返回：{ publish_id, status: "uploading" }
     说明：校验通过后建 PublishRecord，起后台任务，立即返回；B站 调用在后台线程

GET  /api/publish/{publish_id}
     返回：{ publish_id, status, progress, bvid, aid, cid, error_message }

GET  /api/publish/by-task/{task_id}
     返回该任务的全部发布记录（供卡片展示「已发布 BVxxxx」）

GET  /api/bili/partitions        # 分区树（缓存）
GET  /api/bili/seasons           # 合集列表
POST /api/bili/check             # Cookie 自检，返回 { ok, message }
```

错误约定：
- `-101` → `HTTPException(401, "B站 Cookie 已失效，请重新获取 SESSDATA")`
- `-111` → `HTTPException(400, "csrf 校验失败，请重新获取 bili_jct")`
- 其余 B站 错误 → 原样透出 `code` 与 `message`，不吞

失败隔离：发布失败**只改 `PublishRecord.status` 与 `error_message`**，绝不修改 `TaskDB` 的任何字段。

## 5. 前端设计

新增：
- `frontend/templates/publish-dialog.html`：`<el-dialog>`，两个状态区
- `frontend/js/modules/usePublish.js`：`openPublishDialog(taskId)` / `fetchDraft()` / `submitPublish()` / `pollPublish()`

`history-tab.html` 卡片按钮区新增一行（仅此一处改动）：

```html
<el-button size="small" type="primary" plain @click="openPublishDialog(item.task_id)"
           v-if="item.status === 'success'">📤 发布</el-button>
```

弹窗结构：

```
⚠ 广告提示条（ads 非空时）：逐条列时间轴 + [去裁剪]
视频源：○ 原版  ○ 裁剪版（下拉，列出 status=success 的 crops）
标题：○ 候选1 ○ 候选2 ○ 候选3 ○ 候选4（radio）+ 可编辑输入框（实时字数 /80）
简介：textarea（预填 summary，实时字数 /2000）
标签：输入回车成 tag（默认取 tags_suggest）
分区：下拉（/api/bili/partitions）
封面：缩略图（取自 cover_path）+ 提示尺寸要求
合集：下拉（/api/bili/seasons）
定时：date-time-picker（默认次日 19:00；早于 +2h 或晚于 +15天 时前端拦截）
转载来源：输入框（默认由 11 位 ID 生成 YouTube 链接，可改）
[取消] [投稿]
```

进度态（提交后同一弹窗切换）：上传百分比 → 投稿中 → 已提交（显示 BV 号链接）或失败原因。

「去裁剪」行为：调用现有 `openCropDialog(task_id)`，并把 `ads` 的 `start/end` 预填进 `cropSegments`，
`cropMode = 'remove'`。**不新建裁剪逻辑。**

## 6. 配置

`config.example.json` 新增段（P0 就加，因为 `test_config_contract.py` 要求模板段必须有后端读取点）：

```json
"bili": {
  "enabled": false,
  "sessdata": "",
  "bili_jct": "",
  "default_tid": 0,
  "default_season_id": 0,
  "chunk_size_mb": 8
}
```

- `backend/api/config.py` 新增 `BiliConfig`，`ConfigUpdate` 增加 `bili` 字段。
- `_mask_secrets` 与 `_restore_masked_keys` 扩展到 `bili.sessdata` / `bili.bili_jct`（复用现有 `_mask_key`，只留末 4 位）。
- 后端必须有 `config.get("bili")` 的真实读取点（否则 `test_every_template_section_is_read_by_backend` 会红）。
- 本服务绑 `0.0.0.0`，这两个值等同账号密码，**任何情况下不得明文下发到前端**。

## 7. 新增 SOP

新增 `docs/video-distribution-copy-json-sop.md`（原 `video-distribution-copy-sop.md` **一字不改**）。

内容要点：
1. 写作标准完全沿用原 SOP（直译优先、禁用套路词、数字回查、广告四段式）。
2. 交付形态改为：直接写 `output/<task_id>/<base>_publish.json`，字段见第 3.1 节。
3. 明确「不写 txt」「不改 srt」「不碰 meta.json」。
4. 附一个完整示例（可直接照抄结构）。
5. 校验清单改成：JSON 能被解析、标题 4 条且每条 ≤80 字、summary 300–450 字、ads 时间轴能在 srt 里搜到。

## 8. 阶段与任务清单

### P0：契约 + 文案读取 + 弹窗（不联网、不碰 B站）

1. `docs/video-distribution-copy-json-sop.md` 新增。
2. `backend/publishing/draft.py`：4 个纯函数 + 常量。
3. `backend/models.py`：追加 `PublishRecord`。
4. `backend/api/publish.py`：`GET /api/publish/draft/{task_id}`、`GET /api/publish/by-task/{task_id}`；
   `POST /api/publish/submit` 先返回 `501 {"detail": "P1 接入"}`。
5. `backend/api/__init__.py`：注册路由。
6. `backend/api/config.py` + `config.example.json`：`bili` 段（含掩码与还原）。
7. 前端：`usePublish.js` + `publish-dialog.html` + `index.html`/`app.js` 装配 + `history-tab.html` 一个按钮。
8. 测试：`tests/test_publish_draft.py`（解析/校验 6–8 例）。

完成判据：手动放一个合法 `_publish.json` 到某个任务目录，打开弹窗能看到 4 个标题、简介、广告段；
放一个非法文件能看到错误标注；`pytest` 全绿。

### P1：B站 客户端 + 立即发布

1. `backend/publishing/client.py`：`check_login` / `fetch_partitions` / `upload_cover` / `preupload` / `upload_chunks` / `submit_archive`。
2. `backend/publishing/service.py`：后台编排 + 进度回写。
3. `POST /api/publish/submit` 落地；`GET /api/publish/{publish_id}` 可轮询。
4. `tests/test_bili_client.py`：`build_archive_payload` / `classify_bili_error`（全部离线，不打真实接口）。

完成判据：真实发一条（可设为定时后手动删除），拿到 BV 号，弹窗显示成功。

### P2：定时 + 合集

1. 投稿 body 带 `timing`；前端时间校验（+2h ~ +15天）。
2. `GET /api/bili/seasons` + 投稿带合集 / 失败后 `add_to_season` 兜底。
3. 定时字段格式以实测为准，把结论回写到本文档。

完成判据：发一条定时稿，B站 稿件管理页显示「定时发布」且时间正确；视频进入指定合集。

### P3：裁剪联动 + 批量

1. 弹窗「去裁剪」预填 ads 段。
2. 多任务批量排队提交（串行，间隔可配）。

完成判据：勾选 3 个任务批量提交，串行完成，无重复投稿。

## 9. 测试清单

| 文件 | 覆盖 |
|---|---|
| `tests/test_publish_draft.py` | JSON 解析、标题数量/长度、summary 长度、时间轴格式与大小、缺字段、坏 JSON |
| `tests/test_bili_client.py` | `build_archive_payload` 字段正确性、`classify_bili_error` 分流、`subtitle.open=1`、`copyright=2` 必带 source |
| `tests/test_config_contract.py` | 现有 5 条必须继续全绿（新增 `bili` 段不得破坏一致性） |

硬要求：**任何测试不得发起真实网络请求**（不打 B站、不调 LLM）。

## 10. 硬边界（实施时不许碰）

- `backend/pipeline/` 下所有文件（含 runner、step1–4、asr、translate、subtitle_reconstruction、crop_service、artifacts）
- `backend/tasks.py`（消费者循环）
- `backend/models.py` 中 `TaskDB` / `TaskStatus` / `CropRecord` 的现有字段与枚举值
- `backend/database.py` 现有函数（新增函数可以，改旧的不行）
- `frontend/js/modules/useUpload.js`、`useHistory.js`、`useCrop.js`、`useCover.js`、`useConfig.js` 的现有方法签名
- `tests/` 下现有测试文件（除新增文件外不改）
- `config.example.json` 现有段的默认值
- `docs/product-contracts.md`、`AGENTS.md`

若实施过程中认为上述文件必须改，**停下来在报告里说明原因**，不得直接改。

## 11. 人工配合点

1. **取 Cookie**：浏览器登录 B站 → F12 → Application → Cookies → `bilibili.com` → 复制 `SESSDATA` 与 `bili_jct` → 填进系统配置页。
2. **Cookie 过期**：改密码、退出登录、长期不用都会失效；失效时接口返回明确提示，重新取一次即可。
3. **人机验证**：若 B站 在投稿时要求验证，只能在浏览器里完成，脚本不绕过。
4. **首次真实投稿**：由本人确认发一条测试稿（建议设定时，确认后删除），验证整条链路。
5. **分区 tid**：首次需人工选定一次，之后作为默认值。

## 12. 验收证据（交付物）

每个阶段完成后，报告里必须给出：

1. `python -m pytest -q` 的完整输出（全绿；新增用例数与测试名）。
2. `git status --short` 与 `git diff --stat`（证明改动范围与第 10 节一致）。
3. 新增/修改文件清单，逐条对应第 8 节的任务项。
4. 手动验证记录：
   - P0：`curl` 或页面截图，证明弹窗能读到 `_publish.json` 并在非法时标错。
   - P1：真实投稿返回的 BV 号 + 稿件链接。
   - P2：定时稿截图（显示定时时间）+ 合集归属截图。
5. 未做/做不了的项，逐条说明原因。

## 13. 风险与待实测

| 项 | 状态 | 处理 |
|---|---|---|
| 投稿接口定时字段名与格式 | 未实测 | P2 先试秒级时间戳，失败退字符串，结论回写本文档 |
| 投稿时能否直接带合集 ID | 未实测 | 不行则改「过审后追加」兜底 |
| `no_reprint` 0/1 语义 | 文档矛盾 | 以实测为准，默认 0 |
| Cookie 有效期 | 不定 | 失效即提示重取 |
| 分片上传协议变动 | 会变 | 隔离在 `client.py` 单个函数，坏了只改一处 |
| 高频投稿触发风控 | 存在 | 串行提交，间隔可配，不做激进并发 |
| 定时稿卡审核导致到点未发 | 存在 | 状态查询里体现「待审核」，不谎报已发布 |

## 参考来源

- 官方开放平台（仅作对照，个人不可入驻）：<https://openhome.bilibili.com/doc/4/cbdcee3b-f57e-5c7b-cf27-83892fb811c4>
- 开放平台准入须法人：<https://open.bilibili.com/agreement/management-protocol>
- web 端投稿接口：<https://sessionhu.github.io/bilibili-API-collect/docs/creativecenter/upload.html>
- 合集管理接口：<https://sessionhu.github.io/bilibili-API-collect/docs/creativecenter/season.html>
- biliup（定时发布参数参考）：<https://biliup.github.io/biliup-rs/Guide.html>
- 合集功能官方说明（投稿后不可改）：<https://m.bilibili.com/opus/708360572525084705>
