"""B站 web 端投稿接口封装：全项目唯一与 B站 网络打交道的地方。

契约见 docs/bilibili-upload-plan.md 第 4.3 节。设计约束：
- 只用 requests，不引入新依赖；
- 所有函数都是同步阻塞调用，调用方必须放进 `asyncio.to_thread`；
- 错误一律抛 `BiliAPIError`，原始 code / message 原样保留，绝不吞；
- 分片上传协议会随 B站 改动（方案第 13 节风险表），全部逻辑收口在 `upload_chunks`。

定时（P2）：`timing` 走秒级时间戳，naive datetime 一律按服务器本地时区（北京时间）解释。
合集（P2）：投稿 body 带 `season_id`；被拒时由 service 去掉字段重投并走 `add_to_season` 兜底。
"""
import base64
import mimetypes
import time
from datetime import datetime
from pathlib import Path

import requests

from backend.covers import extract_video_id  # noqa: F401  纯函数直接复用，不重写一份

BILI_API = "https://api.bilibili.com"
BILI_MEMBER = "https://member.bilibili.com"

DEFAULT_TIMEOUT = 30
UPLOAD_TIMEOUT = 120          # 分片 PUT 比普通接口慢得多
FALLBACK_CHUNK_SIZE = 8 * 1024 * 1024

KIND_COOKIE_EXPIRED = "cookie_expired"
KIND_CSRF_INVALID = "csrf_invalid"
KIND_OTHER = "other"

_USER_AGENT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36")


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


def build_archive_payload(*, title: str, filename: str, cid: int, desc: str = "",
                          tid: int = 0, tag: str = "", cover: str = "",
                          source: str = "", timing=None,
                          season_id: int | None = None) -> dict:
    """组装投稿 body（方案 4.3 的最小集）。

    - `copyright=2`（转载）必须带 `source`，否则 B站 直接拒稿，所以这里硬校验；
    - `subtitle.open=1` 表示**不启用** CC 字幕（本项目的字幕已烧录进画面）；
    - `filename` 与 `cid` 来自 preupload：filename 是视频文件名，cid 就是 biz_id；
    - `timing` 是秒级时间戳，0 = 立即发布；`season_id` 带进 body（B站 是否认这个字段
      见 docs/bilibili-upload-plan.md 4.3，待实测，不认时由 service 走兜底接口）。
    """
    title = (title or "").strip()
    if not title:
        raise ValueError("标题不能为空")
    source = (source or "").strip()
    if not source:
        raise ValueError("转载投稿（copyright=2）必须带 source（原始视频链接）")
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
        "copyright": 2,
        "source": source,
        "tid": int(tid or 0),
        "tag": tag or "",
        "desc_format_id": 9999,
        "desc": desc or "",
        "timing": timing_to_epoch_seconds(timing),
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
    """预上传：拿上传线路、鉴权串与 biz_id（投稿 body 里的 cid 就是它）。"""
    path = Path(file_path)
    data = _request_json(
        sess, "GET", f"{BILI_MEMBER}/x/vu/web/preupload",
        params={
            "name": path.name,
            "size": path.stat().st_size,
            "r": "upos",
            "profile": "ugcfx/bup",
            "ssl": 0,
            "version": "2.14.0",
            "build": 2140000,
        },
    )
    if not isinstance(data, dict):
        raise BiliAPIError(-1, "预上传返回格式异常")
    # endpoint 在部分版本里叫 url，两种都认，缺字段直接报，别带着空值去 PUT
    endpoint = data.get("endpoint") or data.get("url") or ""
    upos_uri = data.get("upos_uri") or ""
    auth = data.get("auth") or ""
    biz_id = _as_int(data.get("biz_id"))
    missing = [name for name, value in
               (("endpoint", endpoint), ("upos_uri", upos_uri), ("auth", auth), ("biz_id", biz_id))
               if not value]
    if missing:
        raise BiliAPIError(-1, f"预上传缺少字段 {missing}: {sorted(data)}")
    return {
        "endpoint": str(endpoint),
        "upos_uri": str(upos_uri),
        "auth": str(auth),
        "biz_id": int(biz_id),
        "chunk_size": _as_int(data.get("chunk_size")) or 0,
    }


def _upos_url(endpoint: str, upos_uri: str) -> str:
    """拼接 upos 上传地址：endpoint 常是 `//upos-sz-mirrorxx.bilivideo.com`。"""
    host = endpoint
    if host.startswith("//"):
        host = "https:" + host
    elif not host.startswith("http"):
        host = "https://" + host
    uri = upos_uri
    for prefix in ("upos://", "https://", "http://"):
        if uri.startswith(prefix):
            uri = uri[len(prefix):]
            break
    return f"{host.rstrip('/')}/{uri.lstrip('/')}"


def _upos_json(resp: requests.Response) -> dict:
    """upos 返回体没有 `code` 字段，失败靠 HTTP 状态 + message。"""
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
    code = body.get("code")
    if code not in (None, 0):
        raise BiliAPIError(code, body.get("message") or "", resp.status_code)
    return body


def upload_chunks(sess: requests.Session, pre: dict, file_path: str, *,
                  chunk_size: int = 0, on_progress=None) -> dict:
    """upos 分片上传：初始化 → 逐片 PUT → 合并。

    协议若变（B站 真会改），只改这一个函数；`on_progress(sent, total)` 在每片上传后回调。
    """
    path = Path(file_path)
    total_size = path.stat().st_size
    chunk = int(chunk_size or pre.get("chunk_size") or FALLBACK_CHUNK_SIZE)
    chunk = max(chunk, 1)
    url = _upos_url(pre["endpoint"], pre["upos_uri"])
    headers = {"X-Upos-Auth": pre["auth"]}

    init = _upos_json(sess.put(url, params={"uploads": "", "output": "json"},
                               headers=headers, timeout=DEFAULT_TIMEOUT))
    upload_id = init.get("upload_id")
    if not upload_id:
        raise BiliAPIError(-1, "upos 初始化未返回 upload_id")

    chunks = max((total_size + chunk - 1) // chunk, 1)
    parts: list[dict] = []
    sent = 0
    with path.open("rb") as fh:
        for index in range(1, chunks + 1):
            blob = fh.read(chunk)
            start = sent
            sent += len(blob)
            resp = sess.put(
                url,
                params={
                    "partNumber": index,
                    "uploadId": upload_id,
                    "chunkSize": chunk,
                    "chunks": chunks,
                    "start": start,
                    "end": sent,
                    "total": total_size,
                    "output": "json",
                },
                headers={**headers, "Content-Type": "application/octet-stream"},
                data=blob,
                timeout=UPLOAD_TIMEOUT,
            )
            body = _upos_json(resp)
            parts.append({
                "partNumber": index,
                "eTag": resp.headers.get("ETag") or body.get("etag") or "",
            })
            if on_progress:
                on_progress(sent, total_size)

    _upos_json(sess.post(
        url,
        params={
            "output": "json",
            "name": path.name,
            "profile": "ugcfx/bup",
            "uploadId": upload_id,
            "biz_id": pre["biz_id"],
        },
        json=parts,
        headers=headers,
        timeout=UPLOAD_TIMEOUT,
    ))
    return {"upload_id": upload_id, "chunks": chunks}


def submit_archive(sess: requests.Session, payload: dict) -> dict:
    """投稿。成功返回 `{bvid, aid, cid}`；失败抛 BiliAPIError（-101 / -111 会被分流）。"""
    data = _request_json(sess, "POST", f"{BILI_MEMBER}/x/vu/web/add/v3",
                         params={"csrf": _csrf(sess)}, json=payload)
    if not isinstance(data, dict):
        raise BiliAPIError(-1, "投稿返回格式异常")
    return {"bvid": data.get("bvid"), "aid": data.get("aid"), "cid": data.get("cid")}


def normalize_seasons(raw) -> list[dict]:
    """合集列表统一成 `{season_id, title, video_count}`（B站 字段名随版本漂移，缺则退回 0）。

    创作中心真实结构是 `data.seasons[] = [{season: {id, title}, seasonStat, sections,
    part_episodes}]`，所以优先解 `season` 这一层，取不到再回退到条目顶层。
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


def add_to_season(sess: requests.Session, aid: int, cid: int, season_id: int) -> None:
    """把已投稿稿件加进合集：`add/v3` 不认 season_id 时的兜底路径。"""
    aid, cid, season_id = _as_int(aid), _as_int(cid), _as_int(season_id)
    if not aid or not cid or not season_id:
        raise BiliAPIError(-1, f"加入合集参数不完整: aid={aid} cid={cid} season_id={season_id}")
    _request_json(sess, "POST", f"{BILI_MEMBER}/x2/creative/web/season/section/episodes/add",
                  data={"aid": aid, "cid": cid, "season_id": season_id,
                        "csrf": _csrf(sess)})

