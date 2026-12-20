"""B站 web 端投稿接口封装：全项目唯一与 B站 网络打交道的地方。

契约见 docs/bilibili-upload-plan.md 第 4.3 节。设计约束：
- 只用 requests，不引入新依赖；
- 所有函数都是同步阻塞调用，调用方必须放进 `asyncio.to_thread`；
- 错误一律抛 `BiliAPIError`，原始 code / message 原样保留，绝不吞；
- 分片上传协议会随 B站 改动（方案第 13 节风险表），全部逻辑收口在 `upload_chunks`。

定时（P2）：入参 `timing` 是秒级时间戳，落进 body 的键是 `dtime`（B站 只认这个，
发 `timing` 会被静默忽略、变成立即发布），naive datetime 一律按服务器本地时区（北京时间）解释。
合集（P2）：投稿 body 带 `season_id`；被拒时由 service 去掉字段重投，投稿成功后
service 再无条件调用一次 `add_to_season` 兜底（定时路径的 add 接口会静默忽略 season_id）。
"""
import base64
import mimetypes
import posixpath
import time
from datetime import datetime
from pathlib import Path

import requests

from backend.covers import extract_video_id  # noqa: F401  纯函数直接复用，不重写一份

BILI_API = "https://api.bilibili.com"
BILI_MEMBER = "https://member.bilibili.com"

SUBMIT_ADD_URL = f"{BILI_MEMBER}/x/vu/web/add"
SUBMIT_ADD_V3_URL = f"{BILI_MEMBER}/x/vu/web/add/v3"

DEFAULT_TIMEOUT = 30
UPLOAD_TIMEOUT = 120          # 分片 PUT 比普通接口慢得多
FALLBACK_CHUNK_SIZE = 10 * 1024 * 1024   # 10485760：预上传没给 chunk_size 时用它

PREUPLOAD_URL = f"{BILI_MEMBER}/preupload"   # 旧的 /x/vu/web/preupload 已 404
PREUPLOAD_PROFILE = "ugcupos/bup"   # 旧值 ugcfx/bup 会拿到 ugcfxever bucket + 旧鉴权，?uploads 必 403
PREUPLOAD_VERSION = "2.8.12"
PREUPLOAD_BUILD = 2081200
PREUPLOAD_PROBE_VERSION = "20221109"
PREUPLOAD_CDN_CANDIDATES = ("bda2", "tx", "qn", "ws")

KIND_COOKIE_EXPIRED = "cookie_expired"
KIND_CSRF_INVALID = "csrf_invalid"
KIND_OTHER = "other"

_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")


class UploadCancelled(Exception):
    """分片上传过程中用户取消：不是错误，调用方保持 cancelled 状态、不投稿。"""


class BiliAPIError(Exception):
    """B站接口返回非 0 code（或返回体不是 JSON）。

    `code` / `message` 必须原样可读：上层要么按 `kind` 分流成 401/400，
    要么把 code 与 message 原样透出，不允许改写成「投稿失败」这种糊掉的文案。
    """

    def __init__(self, code: int, message: str = "", http_status: int | None = None):
        self.code = code
        self.message = message or ""
        self.http_status = http_status
        self.kind = classify_bili_error(code, self.message)
        super().__init__(self.user_message())

    def user_message(self) -> str:
        """给人看的文案：只有两种已知失效走固定提示，其余保留原始 code 与 message。"""
        if self.kind == KIND_COOKIE_EXPIRED:
            return "Cookie 已失效，请重新获取 SESSDATA"
        if self.kind == KIND_CSRF_INVALID:
            return "csrf 校验失败，请重新获取 bili_jct"
        return f"B站返回错误 {self.code}: {self.message}"


# ==================== 纯函数（必须可离线单测） ====================

def classify_bili_error(code: int, message: str = "") -> str:
    """错误码分流：-101 Cookie 失效 / -111 csrf 失效 / 其余归 other。"""
    try:
        code = int(code)
    except (TypeError, ValueError):
        return KIND_OTHER
    if code == -101:
        return KIND_COOKIE_EXPIRED
    if code == -111:
        return KIND_CSRF_INVALID
    return KIND_OTHER


def youtube_source_url(name: str) -> str:
    """由文件名里的 11 位视频 ID 生成转载来源；取不到返回空串（由调用方报错）。"""
    video_id = extract_video_id(name or "")
    return f"https://www.youtube.com/watch?v={video_id}" if video_id else ""


def timing_to_epoch_seconds(timing) -> int:
    """定时发布时间 → 秒级时间戳；None 表示立即发布（0）。

    **naive datetime 按服务器本地时区（北京时间）解释，不当作 UTC**：
    前端日期选择器交出的是不带时区的本地时间，当 UTC 处理会整体偏 8 小时。
    aware datetime 按其自身时区换算。
    """
    if timing is None:
        return 0
    if isinstance(timing, datetime):
        return int(timing.timestamp())
    return int(timing)


def preupload_params(file_name: str, file_size: int) -> dict:
    """预上传 query（biliup bili_webup.py:394-404 同款固定值）。

    `upcdn` 与 `probe_version` 单独拼，线路重试时要换 upcdn。
    """
    return {
        "r": "upos",
        "profile": PREUPLOAD_PROFILE,
        "ssl": 0,
        "version": PREUPLOAD_VERSION,
        "build": PREUPLOAD_BUILD,
        "name": file_name,
        "size": int(file_size),
    }


def parse_preupload(body) -> dict:
    """解析预上传响应：**平铺 JSON，没有 `data` 包裹**，成功判据是 `OK == 1`。

    返回 `{endpoint, upos_uri, auth, biz_id, chunk_size}`；`chunk_size` 缺失或为 0 时回退
    10485760。缺 endpoint / upos_uri / auth / biz_id 直接报错，不带着空值去 PUT。
    """
    if not isinstance(body, dict):
        raise BiliAPIError(-1, f"预上传返回体不是对象: {str(body)[:200]}")
    ok = _as_int(body.get("OK"))
    if ok != 1:
        raise BiliAPIError(ok if ok is not None else -1,
                           str(body.get("message") or body.get("msg")
                               or f"预上传 OK={body.get('OK')!r}"))
    endpoint = body.get("endpoint") or body.get("url") or ""
    upos_uri = body.get("upos_uri") or ""
    auth = body.get("auth") or ""
    biz_id = _as_int(body.get("biz_id"))
    missing = [name for name, value in
               (("endpoint", endpoint), ("upos_uri", upos_uri), ("auth", auth), ("biz_id", biz_id))
               if not value]
    if missing:
        raise BiliAPIError(-1, f"预上传缺少字段 {missing}: {sorted(body)}")
    return {
        "endpoint": str(endpoint),
        "upos_uri": str(upos_uri),
        "auth": str(auth),
        "biz_id": int(biz_id),
        "chunk_size": _as_int(body.get("chunk_size")) or FALLBACK_CHUNK_SIZE,
    }


def upos_finish_params(file_name: str, upload_id: str, biz_id: int) -> dict:
    """合并请求 query：`name` 是原视频文件名（与 biliup 一致）。"""
    return {
        "name": file_name,
        "uploadId": upload_id,
        "biz_id": int(biz_id),
        "output": "json",
        "profile": PREUPLOAD_PROFILE,
    }


def archive_filename(upos_uri: str) -> str:
    """投稿 body 的 `videos[].filename`：取 upos_uri 的文件名并去扩展名。

    biliup 同款（`splitext(basename(upos_uri))[0]`）：B站 认的是 upos 上的对象名，
    传原始视频文件名（带空格、括号）会与服务器记录对不上。
    """
    return posixpath.splitext(posixpath.basename(upos_uri or ""))[0]


def build_archive_payload(*, title: str, filename: str, cid: int, desc: str = "",
                          tid: int = 0, tag: str = "", cover: str = "",
                          source: str = "", timing=None,
                          season_id: int | None = None,
                          copyright: int = 2) -> dict:
    """组装投稿 body（方案 4.3 的最小集）。

    - `copyright`（1=自制 / 2=转载）由用户选择、配置提供，这里只校验不替他决定：
      `copyright=2` 必须带 `source`，否则 B站 直接拒稿；`copyright=1` 不要求 source，body 里置空；
    - `subtitle.open=1` 表示**不启用** CC 字幕（本项目的字幕已烧录进画面）；
    - `filename` 与 `cid` 来自 preupload：filename 是视频文件名，cid 就是 biz_id；
    - 入参 `timing`（秒级时间戳，0 = 立即发布）输出到 body 的键是 `dtime`：B站 投稿接口
      只认 `dtime`，发 `timing` 会被静默忽略成立即发布（biliup Data 类同名字段，10 位秒）；
    - `season_id` 带进 body（B站 是否认这个字段见 docs/bilibili-upload-plan.md 4.3，
      待实测，不认时由 service 走兜底接口）。
    """
    title = (title or "").strip()
    if not title:
        raise ValueError("标题不能为空")
    try:
        copyright = int(copyright)
    except (TypeError, ValueError):
        raise ValueError(f"copyright 必须是 1（自制）或 2（转载）: {copyright!r}")
    if copyright not in (1, 2):
        raise ValueError(f"copyright 必须是 1（自制）或 2（转载）: {copyright!r}")
    source = (source or "").strip()
    if copyright == 2 and not source:
        raise ValueError("转载投稿（copyright=2）必须带 source（原始视频链接）")
    if copyright == 1:
        source = ""        # 自制不填来源
    if not filename:
        raise ValueError("缺少预上传返回的文件名")
    try:
        cid = int(cid)
    except (TypeError, ValueError):
        raise ValueError(f"cid 必须是整数: {cid!r}")

    body = {
        "videos": [{"filename": filename, "title": title, "desc": "", "cid": cid}],
        "cover": cover or "",
        "cover43": "",
        "title": title,
        "copyright": copyright,
        "source": source,
        "tid": int(tid or 0),
        "tag": tag or "",
        "desc_format_id": 9999,
        "desc": desc or "",
        "dtime": timing_to_epoch_seconds(timing),
        "recreate": -1,
        "dynamic": "",
        "interactive": 0,
        "act_reserve_create": 0,
        "no_disturbance": 0,
        "no_reprint": 0,
        "subtitle": {"open": 1, "lan": ""},
        "dolby": 0,
        "lossless_music": 0,
        "up_selection_reply": False,
        "up_close_reply": False,
        "up_close_danmu": False,
        "web_os": 3,
    }
    if season_id:
        body["season_id"] = int(season_id)
    return body


# ==================== 会话与响应解析 ====================

def make_session(sessdata: str, bili_jct: str = "") -> requests.Session:
    """带 Cookie 的会话。凭证只在服务端使用，任何情况下不回传前端。"""
    sess = requests.Session()
    sess.headers.update({
        "User-Agent": _USER_AGENT,
        "Referer": "https://member.bilibili.com/",
    })
    sess.cookies.set("SESSDATA", sessdata or "", domain=".bilibili.com")
    if bili_jct:
        sess.cookies.set("bili_jct", bili_jct, domain=".bilibili.com")
    return sess


def _csrf(sess: requests.Session) -> str:
    return sess.cookies.get("bili_jct") or ""


def _request_json(sess: requests.Session, method: str, url: str, **kwargs):
    """普通接口：解析 `{code, message, data}`，code 非 0 一律抛 BiliAPIError。"""
    kwargs.setdefault("timeout", DEFAULT_TIMEOUT)
    resp = sess.request(method, url, **kwargs)
    try:
        body = resp.json()
    except ValueError:
        raise BiliAPIError(-1, f"HTTP {resp.status_code}: {resp.text[:200]}", resp.status_code)
    if not isinstance(body, dict):
        raise BiliAPIError(-1, f"返回体不是对象: {str(body)[:200]}", resp.status_code)
    code = body.get("code", 0)
    if code != 0:
        raise BiliAPIError(code, body.get("message") or body.get("msg") or "", resp.status_code)
    return body.get("data")


def _response_json(resp: requests.Response):
    """原样解析返回体：预上传是平铺 JSON，**不走 `{code, data}` 那套**。"""
    try:
        return resp.json()
    except ValueError:
        raise BiliAPIError(-1, f"HTTP {resp.status_code}: {resp.text[:200]}", resp.status_code)


# ==================== 接口 ====================

def check_login(sess: requests.Session) -> dict:
    """Cookie 自检：能拉到创作中心合集列表即视为登录有效（-101 会抛 cookie_expired）。"""
    data = _request_json(sess, "GET", f"{BILI_MEMBER}/x2/creative/web/seasons",
                         params={"pn": 1, "ps": 1})
    return data if isinstance(data, dict) else {}


_PARTITIONS_TTL_SEC = 6 * 3600
_partitions_cache: dict = {"data": None, "ts": 0.0}


def fetch_partitions(sess: requests.Session, *, use_cache: bool = True) -> list[dict]:
    """投稿分区（顶层 + 子分区）。

    **必须传带凭证的 session**：分区接口不认匿名会话，裸 session 只会拿回 -101。
    调用方用 `bili_credentials()` 建会话，并在没配置 Cookie 时先给 401。
    进程内缓存 6 小时，命中缓存时不发请求。

    地址用 member 端 v2（2026-12 实测）：老的 `api.bilibili.com/x/web/archive/typeid`
    及其变体全部 404；v2 返回的是**扁平子分区数组**且只有 5 条「推荐分区」，
    归一化交给 `normalize_partitions`（它同时兼容老树形）。
    """
    now = time.time()
    cached = _partitions_cache["data"]
    if use_cache and cached and now - _partitions_cache["ts"] < _PARTITIONS_TTL_SEC:
        return cached
    raw = _request_json(sess, "GET", f"{BILI_MEMBER}/x/vupre/web/archive/typeid/v2")
    tree = normalize_partitions(raw)
    _partitions_cache.update({"data": tree, "ts": now})
    return tree


def normalize_partitions(raw) -> list[dict]:
    """把 B站 的分区数据统一成 `{tid, name, sub: [{tid, name}]}`。

    两种形状都认：
    - 扁平（member 端 v2）：`{id, parent, parent_name, name}`，按 `parent` 聚合成
      一个顶层节点，同一 parent 的多条合并进同一个 `sub`；
    - 树形（老结构）：`{tid, name, children|sub: [...]}`，保持原有行为。
    """
    tree: list[dict] = []
    flat: dict[int, dict] = {}
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, dict):
            continue
        if "tid" in item:                      # 树形：顶层自带 tid
            tid = _as_int(item.get("tid"))
            if tid is None:
                continue
            children = item.get("children") or item.get("sub") or []
            subs = []
            for child in children if isinstance(children, list) else []:
                if not isinstance(child, dict):
                    continue
                child_tid = _as_int(child.get("tid"))
                if child_tid is None:
                    continue
                subs.append({"tid": child_tid, "name": str(child.get("name") or child_tid)})
            tree.append({"tid": tid, "name": str(item.get("name") or tid), "sub": subs})
            continue
        # 扁平：id 是子分区，parent/parent_name 是父分区
        child_tid = _as_int(item.get("id"))
        parent_tid = _as_int(item.get("parent"))
        if child_tid is None or parent_tid is None:
            continue
        group = flat.setdefault(parent_tid, {
            "tid": parent_tid,
            "name": str(item.get("parent_name") or parent_tid),
            "sub": [],
        })
        group["sub"].append({"tid": child_tid, "name": str(item.get("name") or child_tid)})
    tree.extend(flat.values())
    return tree


def _as_int(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def upload_cover(sess: requests.Session, image_path: str) -> str:
    """上传封面，返回 B站 封面 URL。

    **不做尺寸校验**：尺寸不合规时 B站 会在 message 里说清楚，原样透出即可。
    """
    path = Path(image_path)
    mime = mimetypes.guess_type(path.name)[0] or "image/jpeg"
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    data = _request_json(sess, "POST", f"{BILI_MEMBER}/x/vu/web/cover/up",
                         data={"cover": f"data:{mime};base64,{encoded}",
                               "csrf": _csrf(sess)})
    url = data.get("url") if isinstance(data, dict) else None
    if not url:
        raise BiliAPIError(-1, "封面上传未返回 url")
    return str(url)


def preupload(sess: requests.Session, file_path: str) -> dict:
    """预上传：拿上传线路、鉴权串与 biz_id（投稿 body 里的 cid 就是它）。

    2026-12 实测（biliup bili_webup.py:394-404 同款）：
    - 地址是 `/preupload`，老的 `/x/vu/web/preupload` 已 404；
    - 返回是**平铺 JSON**（无 `data` 包裹），成功看 `OK == 1`；
    - `profile` 必须是 `ugcupos/bup`；旧的 `ugcfx/bup` 会拿到 ugcfxever bucket 与旧鉴权，
      后续 `?uploads` 必 403；
    - `upcdn` 线路依次 bda2 → tx → qn → ws 重试，全部失败才抛最后一个错误。
    """
    path = Path(file_path)
    params = preupload_params(path.name, path.stat().st_size)
    last_error: Exception | None = None
    for upcdn in PREUPLOAD_CDN_CANDIDATES:
        try:
            resp = sess.get(
                PREUPLOAD_URL,
                params={**params, "upcdn": upcdn, "probe_version": PREUPLOAD_PROBE_VERSION},
                timeout=DEFAULT_TIMEOUT,
            )
            return parse_preupload(_response_json(resp))
        except (BiliAPIError, requests.RequestException) as exc:
            last_error = exc
            print(f"[publish] ⚠️ 预上传线路 {upcdn} 失败: {exc}")
    if last_error is None:                 # 候选列表为空才会走到，防御性兜底
        raise BiliAPIError(-1, "预上传没有可用线路")
    raise last_error


def _upos_url(endpoint: str, upos_uri: str) -> str:
    """upos 上传地址：`https:` + endpoint + "/" + upos_uri 去掉 `upos://`。

    endpoint 实测形如 `//upos-sz-mirrorcos.bilivideo.com`（协议相对），补 `https:` 即可；
    带完整 scheme 的也照样接住。
    """
    host = endpoint or ""
    if not host.startswith(("http://", "https://")):
        host = "https:" + host if host.startswith("//") else "https://" + host
    uri = (upos_uri or "").removeprefix("upos://")
    return f"{host.rstrip('/')}/{uri.lstrip('/')}"


def _upos_json(resp: requests.Response) -> dict:
    """upos 返回体没有 `code` 字段：HTTP 状态 + `OK == 1`（出现时）双判据。"""
    try:
        body = resp.json()
    except ValueError:
        raise BiliAPIError(-1, f"upos 返回非 JSON（HTTP {resp.status_code}）: {resp.text[:200]}",
                           resp.status_code)
    if not resp.ok:
        message = body.get("message") if isinstance(body, dict) else ""
        raise BiliAPIError(-1, f"upos HTTP {resp.status_code}: {message or resp.text[:200]}",
                           resp.status_code)
    if not isinstance(body, dict):
        raise BiliAPIError(-1, f"upos 返回体不是对象: {str(body)[:200]}", resp.status_code)
    ok = body.get("OK")
    if ok is not None and _as_int(ok) != 1:
        raise BiliAPIError(-1, str(body.get("message") or f"upos OK={ok}"), resp.status_code)
    return body


def upload_chunks(sess: requests.Session, pre: dict, file_path: str, *,
                  chunk_size: int = 0, on_progress=None, should_cancel=None) -> dict:
    """upos 三段式：初始化 → 逐片 PUT → 合并（biliup 同款）。

    协议若变（B站 真会改），只改这一个函数；`on_progress(sent, total)` 在每片上传后回调。
    `should_cancel()` 在每片之间（以及合并前）调用，返回真则抛 UploadCancelled 停止上传。
    鉴权头统一 `X-Upos-Auth`（不是 `Authorization`，那是 cos 线路用的）。
    """
    path = Path(file_path)
    total_size = path.stat().st_size
    chunk = int(chunk_size or pre.get("chunk_size") or 0) or FALLBACK_CHUNK_SIZE
    chunk = max(chunk, 1)
    url = _upos_url(pre["endpoint"], pre["upos_uri"])
    headers = {"X-Upos-Auth": pre["auth"]}

    # 1) 初始化：必须 POST（PUT 会 405），?uploads 不带值
    init = _upos_json(sess.post(f"{url}?uploads&output=json",
                                headers=headers, timeout=DEFAULT_TIMEOUT))
    upload_id = init.get("upload_id")
    if not upload_id:
        raise BiliAPIError(-1, "upos 初始化未返回 upload_id")

    # 2) 分片：partNumber 从 1 开始，eTag 取响应头
    chunks = max((total_size + chunk - 1) // chunk, 1)
    parts: list[dict] = []
    sent = 0
    with path.open("rb") as fh:
        for index in range(1, chunks + 1):
            if should_cancel and should_cancel():
                raise UploadCancelled(f"分片上传已取消（第 {index} 片前）")
            blob = fh.read(chunk)
            sent += len(blob)
            resp = sess.put(
                url,
                params={"partNumber": index, "uploadId": upload_id},
                headers={**headers, "Content-Type": "application/octet-stream"},
                data=blob,
                timeout=UPLOAD_TIMEOUT,
            )
            if not resp.ok:
                raise BiliAPIError(
                    -1, f"分片 {index} 上传失败（HTTP {resp.status_code}）: {resp.text[:200]}",
                    resp.status_code)
            parts.append({"partNumber": index, "eTag": _part_etag(resp)})
            if on_progress:
                on_progress(sent, total_size)

    if should_cancel and should_cancel():
        raise UploadCancelled("分片上传已取消（合并前）")

    # 3) 合并：响应必须 OK == 1
    done = _upos_json(sess.post(
        url,
        params=upos_finish_params(path.name, upload_id, pre["biz_id"]),
        json={"parts": parts},
        headers=headers,
        timeout=UPLOAD_TIMEOUT,
    ))
    if _as_int(done.get("OK")) != 1:
        raise BiliAPIError(-1, f"upos 合并未返回 OK=1: {done}")
    return {"upload_id": upload_id, "chunks": chunks}


def _part_etag(resp: requests.Response) -> str:
    """分片 eTag：优先响应头（带引号，原样交给合并），没有再从 JSON 体里找。

    都拿不到时兜底返回 `"etag"`（biliup 硬编码同款），不要交空串去合并。
    """
    etag = resp.headers.get("ETag") or resp.headers.get("etag") or ""
    if etag:
        return str(etag)
    try:
        body = resp.json()
    except ValueError:
        return "etag"
    if not isinstance(body, dict):
        return "etag"
    return str(body.get("etag") or body.get("eTag") or "etag")


def submit_archive(sess: requests.Session, payload: dict) -> dict:
    """投稿。成功返回 `{bvid, aid, cid}`；失败抛 BiliAPIError（-101 / -111 会被分流）。

    接口顺序按 `payload["dtime"]` 分：
    - 定时（dtime > 0）：先走 `x/vu/web/add?csrf=<bili_jct>`（biliup 验证过支持 dtime 的路径），
      返回 404 或 code=-1 时回退 `x/vu/web/add/v3`；
    - 立即（dtime = 0）：先走 `x/vu/web/add/v3`（已实测可用），失败再回退 `add`。
    其余错误（Cookie 失效、csrf、业务拒稿）不回退，原样抛出——回退只会把真实错误掩盖成
    第二次失败。
    """
    csrf = _csrf(sess)
    dtime = _as_int(payload.get("dtime")) or 0
    if dtime > 0:
        first_name, first_url = "add", SUBMIT_ADD_URL
        fallback_name, fallback_url = "add/v3", SUBMIT_ADD_V3_URL
    else:
        first_name, first_url = "add/v3", SUBMIT_ADD_V3_URL
        fallback_name, fallback_url = "add", SUBMIT_ADD_URL
    print(f"[publish] 投稿接口 {first_name}，dtime={dtime}（0 = 立即发布）")
    try:
        data = _request_json(sess, "POST", first_url, params={"csrf": csrf}, json=payload)
    except BiliAPIError as exc:
        if exc.code != -1 and exc.http_status != 404:
            raise
        print(f"[publish] ⚠️ {first_name} 不可用（code={exc.code} / HTTP {exc.http_status}），"
              f"回退 {fallback_name}")
        data = _request_json(sess, "POST", fallback_url, params={"csrf": csrf}, json=payload)
    if not isinstance(data, dict):
        raise BiliAPIError(-1, "投稿返回格式异常")
    return {"bvid": data.get("bvid"), "aid": data.get("aid"), "cid": data.get("cid")}


def _sum_section_ep_counts(item) -> int | None:
    """把 `item["sections"]` 里各小节的 epCount 求和，是合集真实总数。

    创作中心实测返回里 `season.ep_count` 是 None、`seasonStat` 只有 view/like/fav，
    真实数量只落在 `sections.sections[].epCount`（如「飞盘」= 6）；`part_episodes` 只是
    最多 4 条的预览，拿它当总数会让合集数量永远停在 4。

    `sections` 兼容 dict（`{"sections": [...]}`）与直接 list 两种形状，字段兼容
    `epCount` / `ep_count`。列表为空或一条都解析不出时返回 None（由调用方继续回退，
    **不能写 0**——0 也是合法数量，会把"不知道"伪装成"没有"）。
    """
    sections = item.get("sections")
    if isinstance(sections, dict):
        sections = sections.get("sections")
    if not isinstance(sections, list):
        return None
    total = None
    for section in sections:
        if not isinstance(section, dict):
            continue
        count = _as_int(section.get("epCount"))
        if count is None:
            count = _as_int(section.get("ep_count"))
        if count is None:
            continue
        total = count if total is None else total + count
    return total


def normalize_seasons(raw) -> list[dict]:
    """合集列表统一成 `{season_id, title, video_count}`（B站 字段名随版本漂移，缺则退回 0）。

    创作中心真实结构是 `data.seasons[] = [{season: {id, title}, seasonStat, sections,
    part_episodes}]`，所以优先解 `season` 这一层，取不到再回退到条目顶层。
    数量优先级：season 内嵌计数字段 → 小节 epCount 求和 → seasonStat → part_episodes 条数。
    """
    items = raw.get("seasons") if isinstance(raw, dict) else raw
    result: list[dict] = []
    for item in items if isinstance(items, list) else []:
        if not isinstance(item, dict):
            continue
        season = item.get("season")
        inner = season if isinstance(season, dict) else item
        season_id = _as_int(inner.get("id"))
        if season_id is None:
            season_id = _as_int(inner.get("season_id"))
        if season_id is None:
            continue
        count = None
        for key in ("ep_count", "video_count", "total", "cnt"):
            count = _as_int(inner.get(key))
            if count is not None:
                break
        if count is None:
            count = _sum_section_ep_counts(item)
        if count is None:
            episodes = inner.get("episodes")
            if isinstance(episodes, list):
                count = len(episodes)
        stat = item.get("seasonStat")
        if count is None and isinstance(stat, dict):
            for key in ("ep_count", "video_count", "total", "cnt"):
                count = _as_int(stat.get(key))
                if count is not None:
                    break
        if count is None:
            parts = item.get("part_episodes")
            count = len(parts) if isinstance(parts, list) else 0
        result.append({
            "season_id": season_id,
            "title": str(inner.get("title") or item.get("title") or season_id),
            "video_count": max(count, 0),
        })
    return result


def list_seasons(sess: requests.Session) -> list[dict]:
    """创作中心合集列表（弹窗「合集」下拉用）。Cookie 失效时 -101 会抛 cookie_expired。"""
    data = _request_json(sess, "GET", f"{BILI_MEMBER}/x2/creative/web/seasons",
                         params={"pn": 1, "ps": 50})
    return normalize_seasons(data)


def add_to_season(sess: requests.Session, aid: int, cid: int, season_id: int,
                  title: str) -> None:
    """把已投稿稿件加进合集（2026-12 实测的两步路径）。

    1. `GET /x2/creative/web/season?id=<season_id>` 取小节 ID：合集可能 `no_section=1`，
       但仍有一个小节且 `id != 0`；**不能传 0，传 0 会假成功**（返回 code=0 但没加进去）。
    2. `POST /season/section/episodes/add?csrf=...`，body 是 JSON：
       `{"sectionId": <小节id>, "episodes": [{title, aid, cid, ...}]}`。
       csrf 走 query，不放 body。

    `code == 20080` 表示稿件已在该合集里，按成功处理（重复调用幂等）。
    """
    aid, cid, season_id = _as_int(aid), _as_int(cid), _as_int(season_id)
    title = (title or "").strip()
    if not aid or not cid or not season_id:
        raise BiliAPIError(-1, f"加入合集参数不完整: aid={aid} cid={cid} season_id={season_id}")
    if not title:
        raise BiliAPIError(-1, f"加入合集缺少稿件标题: season_id={season_id}")

    detail = _request_json(sess, "GET", f"{BILI_MEMBER}/x2/creative/web/season",
                           params={"id": season_id})
    group = detail.get("sections") if isinstance(detail, dict) else None
    if isinstance(group, dict):
        group = group.get("sections")
    first = group[0] if isinstance(group, list) and group else None
    section_id = _as_int(first.get("id")) if isinstance(first, dict) else None
    if not section_id:
        raise BiliAPIError(-1, f"合集 season_id={season_id} 没有可添加的小节，无法加入合集")

    payload = {"sectionId": section_id, "episodes": [{
        "title": title,
        "aid": aid,
        "cid": cid,
        "charging_pay": 0,
        "member_first": 0,
        "limited_free": False,
    }]}
    resp = sess.request(
        "POST", f"{BILI_MEMBER}/x2/creative/web/season/section/episodes/add",
        params={"csrf": _csrf(sess)}, json=payload, timeout=DEFAULT_TIMEOUT,
        headers={"Referer": "https://member.bilibili.com/platform/upload-manager/ep"},
    )
    try:
        body = resp.json()
    except ValueError:
        raise BiliAPIError(-1, f"HTTP {resp.status_code}: {resp.text[:200]}", resp.status_code)
    if not isinstance(body, dict):
        raise BiliAPIError(-1, f"返回体不是对象: {str(body)[:200]}", resp.status_code)
    code = body.get("code", 0)
    try:
        code_int = int(code)
    except (TypeError, ValueError):
        code_int = None
    if code_int in (0, 20080):   # 20080 = 稿件已在该合集里，等价成功
        return
    raise BiliAPIError(code, body.get("message") or body.get("msg") or "", resp.status_code)

