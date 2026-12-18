"""封面补传接口：上传暂存 → 确认绑定 → 下载/预览 → 未匹配池 → 删除任务连带清封面。

全部离线：UPLOAD_DIR 指向 tmp_path，DB 用 conftest 注入的临时 sqlite。
直接 await 端点函数（不引 TestClient，避免新增 httpx 依赖）。
各用例的 task_id 与视频ID 都保持唯一，避免共享临时库互相匹配。
物理名 / 展示名分离的回归用例见 docs/cover-upload-fix-plan.md 第 4 节。
"""
import asyncio
import io
import re
import uuid
from pathlib import Path
from urllib.parse import quote

import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile

import backend.api.cover as cover_api
from backend.api.cover import (
    CoverBinding, CoverConfirmRequest, PendingBindRequest, bind_pending_cover,
    confirm_covers, delete_pending_cover, download_pending_cover, list_pending_covers,
    preview_pending_cover, preview_task_cover, upload_covers,
)
from backend.api.download import download_file
from backend.api.history import _delete_task_files, list_tasks
from backend.config import backend_config
from backend.database import create_task, get_task, init_db

PHYS_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+\.jpg$")


@pytest.fixture(autouse=True)
def _isolated_upload_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(backend_config, "UPLOAD_DIR", tmp_path)
    asyncio.run(init_db())


def cover_file(name: str, data: bytes = b"fake-image-bytes"):
    return UploadFile(file=io.BytesIO(data), filename=name)


async def make_task(tmp_path, filename, status="success"):
    tid = str(uuid.uuid4())
    await create_task(tid, str(tmp_path / f"{tid}.mp4"), original_filename=filename, status=status)
    return tid


async def list_all_tasks():
    return await list_tasks(status=None, search=None, batch_id=None, run_group_id=None,
                            archived=False, page=1, page_size=1000)


def test_upload_confirm_download_preview_chain(tmp_path):
    """上传→候选→确认绑定→cover_path 落库→列表返回→下载 200→预览 200。"""
    async def scenario():
        tid = await make_task(tmp_path, "Chain Video [Chain00001a].mp4")
        res = await upload_covers(files=[cover_file("Chain Video [Chain00001a].jpg")])
        assert res["unmatched"] == []
        item = res["items"][0]
        assert item["method"] == "video_id" and item["score"] == 1.0
        assert item["task_id"] == tid
        assert (tmp_path / "covers" / "staging" / res["batch_id"] / item["stored_name"]).is_file()

        conf = await confirm_covers(CoverConfirmRequest(
            batch_id=res["batch_id"],
            bindings=[CoverBinding(stored_name=item["stored_name"], task_id=tid)],
            unmatched_action="keep",
        ))
        cover_path = Path((await get_task(tid)).cover_path)
        assert conf["bound"] == [{"task_id": tid, "cover_path": str(cover_path)}]
        assert conf["failed"] == []
        assert cover_path.is_file(), "确认绑定后封面必须落到 uploads/covers/<task_id><ext>"
        assert not (tmp_path / "covers" / "staging" / res["batch_id"]).exists(), "staging 应被清空"

        listing = await list_all_tasks()
        row = next(t for t in listing["tasks"] if t["task_id"] == tid)
        assert row["cover_path"] == str(cover_path)

        download = await download_file(tid, "cover")
        assert download.status_code == 200
        assert "_cover.jpg" in download.headers["content-disposition"]

        preview = await preview_task_cover(tid)
        assert preview.status_code == 200
        assert "content-disposition" not in preview.headers, "预览必须内联，不能变成附件下载"

        # 无封面的任务：预览与下载都必须 404
        bare = await make_task(tmp_path, "Bare Video [Bare000001a].mp4")
        with pytest.raises(HTTPException) as no_preview:
            await preview_task_cover(bare)
        assert no_preview.value.status_code == 404
        with pytest.raises(HTTPException) as no_download:
            await download_file(bare, "cover")
        assert no_download.value.status_code == 404

    asyncio.run(scenario())


def test_unmatched_keep_goes_to_pending_pool(tmp_path):
    """未匹配封面 keep → 进池子，可预览/下载/手动绑定（URL 用物理名，展示用原名）。"""
    async def scenario():
        res = await upload_covers(files=[cover_file("random_cover_2.jpg")])
        assert res["items"] == []
        assert res["unmatched"][0]["display_name"] == "random_cover_2.jpg"
        assert res["unmatched"][0]["stored_name"].endswith(".jpg")

        conf = await confirm_covers(CoverConfirmRequest(
            batch_id=res["batch_id"], bindings=[], unmatched_action="keep"))
        assert conf["kept"] == ["random_cover_2.jpg"]

        pool = await list_pending_covers()
        assert len(pool["covers"]) == 1
        entry = pool["covers"][0]
        assert entry["display_name"] == "random_cover_2.jpg"
        assert PHYS_NAME_RE.match(entry["name"]), "池子里的 URL 名必须是纯 ASCII 物理名"
        assert entry["size"] > 0
        assert entry["uploaded_at"]

        preview = await preview_pending_cover(entry["name"])
        assert preview.status_code == 200
        assert "content-disposition" not in preview.headers

        tid = await make_task(tmp_path, "Whatever [What00001a].mp4")
        bound = await bind_pending_cover(PendingBindRequest(name=entry["name"], task_id=tid))
        assert Path(bound["cover_path"]).is_file()
        assert (await get_task(tid)).cover_path == bound["cover_path"]
        assert (await list_pending_covers())["covers"] == [], "绑定后池子里不应再有这张"

    asyncio.run(scenario())


def test_unmatched_discard_and_delete_pending(tmp_path):
    """discard 直接删；池子里的封面可单独 DELETE（按物理名）。"""
    async def scenario():
        res = await upload_covers(files=[cover_file("throw_away.png")])
        conf = await confirm_covers(CoverConfirmRequest(
            batch_id=res["batch_id"], bindings=[], unmatched_action="discard"))
        assert conf["discarded"] == ["throw_away.png"]
        assert (await list_pending_covers())["covers"] == []
        pending_dir = tmp_path / "covers" / "pending"
        assert not pending_dir.exists(), "discard 不该创建未匹配池"

        res2 = await upload_covers(files=[cover_file("keep_me.png")])
        await confirm_covers(CoverConfirmRequest(
            batch_id=res2["batch_id"], bindings=[], unmatched_action="keep"))
        name = (await list_pending_covers())["covers"][0]["name"]
        assert await delete_pending_cover(name) == {"deleted": True}
        with pytest.raises(HTTPException) as gone:
            await delete_pending_cover(name)
        assert gone.value.status_code == 404

    asyncio.run(scenario())


def test_upload_rejects_bad_files_without_writing(tmp_path):
    """扩展名/空文件/混批坏文件 → 4xx，且整批不落盘。"""
    async def scenario():
        with pytest.raises(HTTPException) as bad_ext:
            await upload_covers(files=[cover_file("clip.mp4")])
        assert bad_ext.value.status_code == 400

        with pytest.raises(HTTPException) as empty:
            await upload_covers(files=[cover_file("empty.jpg", b"")])
        assert empty.value.status_code == 400

        # 好文件 + 坏文件混批：整批拒绝，好文件也不许落盘
        with pytest.raises(HTTPException):
            await upload_covers(files=[cover_file("ok.jpg"), cover_file("bad.txt")])
        staging_root = tmp_path / "covers" / "staging"
        assert not staging_root.exists() or not any(staging_root.rglob("*.jpg"))

    asyncio.run(scenario())


def test_oversize_cover_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(cover_api, "MAX_COVER_BYTES", 4)

    async def scenario():
        with pytest.raises(HTTPException) as too_big:
            await upload_covers(files=[cover_file("big.jpg", b"0123456789")])
        assert too_big.value.status_code == 413

    asyncio.run(scenario())


def test_physical_name_is_validated(tmp_path):
    """封面路径参数只接受物理名：带路径分隔符/非图片扩展名一律 400，合法物理名通过。"""
    async def scenario():
        for bad in ("../x.jpg", "a/b.jpg", "x.txt"):
            with pytest.raises(HTTPException) as rejected:
                await delete_pending_cover(bad)
            assert rejected.value.status_code == 400, bad
            with pytest.raises(HTTPException) as rejected_preview:
                await preview_pending_cover(bad)
            assert rejected_preview.value.status_code == 400, bad

        # staging 形态的短物理名必须放行（旧实现会把标题里的 "..." 一并拒掉）
        assert cover_api._check_phys_name("15_uuid1234.jpg") == "15_uuid1234.jpg"

        # batch_id 是目录名而非物理名，仍按普通文件名校验
        with pytest.raises(HTTPException) as batch_traversal:
            await confirm_covers(CoverConfirmRequest(
                batch_id="../../", bindings=[], unmatched_action="keep"))
        assert batch_traversal.value.status_code == 400

    asyncio.run(scenario())


def test_bind_to_missing_task_is_not_fatal(tmp_path):
    """单条失败不连坐：任务不存在记入 failed，同批其他绑定照常完成。"""
    async def scenario():
        tid = await make_task(tmp_path, "Good Video [Good000001a].mp4")
        res = await upload_covers(files=[cover_file("Good Video [Good000001a].jpg"),
                                        cover_file("Ghost Nobody.png")])
        stored = {i["display_name"]: i["stored_name"] for i in res["items"]}
        stored.update({u["display_name"]: u["stored_name"] for u in res["unmatched"]})
        conf = await confirm_covers(CoverConfirmRequest(
            batch_id=res["batch_id"],
            bindings=[
                CoverBinding(stored_name=stored["Good Video [Good000001a].jpg"], task_id=tid),
                CoverBinding(stored_name=stored["Ghost Nobody.png"], task_id=str(uuid.uuid4())),
            ],
            unmatched_action="discard",
        ))
        assert [b["task_id"] for b in conf["bound"]] == [tid]
        assert conf["failed"][0]["reason"] == "任务不存在"
        assert (await get_task(tid)).cover_path

    asyncio.run(scenario())


def test_delete_task_files_removes_cover(tmp_path):
    """删除任务（含一键清理复用的函数）要连带删掉封面文件。"""
    async def scenario():
        tid = await make_task(tmp_path, "Doomed Video [Doom000001a].mp4")
        res = await upload_covers(files=[cover_file("Doomed Video [Doom000001a].jpg")])
        item = res["items"][0]
        await confirm_covers(CoverConfirmRequest(
            batch_id=res["batch_id"],
            bindings=[CoverBinding(stored_name=item["stored_name"], task_id=tid)],
            unmatched_action="keep",
        ))
        task = await get_task(tid)
        cover_path = Path(task.cover_path)
        assert cover_path.is_file()

        _delete_task_files(task)
        assert not cover_path.exists(), "删除任务后封面文件仍在"

    asyncio.run(scenario())


def test_rebinding_overwrites_and_drops_old_extension(tmp_path):
    """重复补封面 = 覆盖，换了扩展名也不留旧文件。"""
    async def scenario():
        tid = await make_task(tmp_path, "Rebind Video [Rebi000001a].mp4")

        first = await upload_covers(files=[cover_file("Rebind Video [Rebi000001a].jpg")])
        await confirm_covers(CoverConfirmRequest(
            batch_id=first["batch_id"],
            bindings=[CoverBinding(stored_name=first["items"][0]["stored_name"], task_id=tid)],
            unmatched_action="discard"))
        old_path = Path((await get_task(tid)).cover_path)
        assert old_path.suffix == ".jpg"

        second = await upload_covers(files=[cover_file("Rebind Video [Rebi000001a].png")])
        await confirm_covers(CoverConfirmRequest(
            batch_id=second["batch_id"],
            bindings=[CoverBinding(stored_name=second["items"][0]["stored_name"], task_id=tid)],
            unmatched_action="discard"))
        new_path = Path((await get_task(tid)).cover_path)
        assert new_path.suffix == ".png" and new_path.is_file()
        assert not old_path.exists(), "旧扩展名的封面没有清掉，会无限累积"

    asyncio.run(scenario())


# ==================== 物理名 / 展示名分离回归 ====================
def test_title_with_ellipsis_binds_ok(tmp_path):
    """真实标题含 "..." 的封面必须能绑定（修复前整批 400 中断）。"""
    async def scenario():
        title = "I Watched EVERY MINUTE Of Nico Paz... He ONLY Has One Weakness [g6nPrQhamdU].mp4"
        tid = await make_task(tmp_path, title)
        cover_name = "15_I Watched EVERY MINUTE Of Nico Paz... He ONLY Has One Weakness.jpg"
        res = await upload_covers(files=[cover_file(cover_name)])
        entries = res["items"] + res["unmatched"]
        stored_name = next(e["stored_name"] for e in entries if e["display_name"] == cover_name)
        assert "..." not in stored_name and " " not in stored_name, "物理名不能带原标题里的危险字符"

        conf = await confirm_covers(CoverConfirmRequest(
            batch_id=res["batch_id"],
            bindings=[CoverBinding(stored_name=stored_name, task_id=tid)],
            unmatched_action="keep",
        ))
        assert conf["failed"] == []
        assert [b["task_id"] for b in conf["bound"]] == [tid]
        cover_path = Path((await get_task(tid)).cover_path)
        assert cover_path.is_file()
        assert not (tmp_path / "covers" / "staging" / res["batch_id"]).exists()

    asyncio.run(scenario())


def test_confirm_continues_after_bad_binding(tmp_path):
    """一批里混一条不存在的 stored_name：其余照常绑定，failed 只记这一条，残留进池子。"""
    async def scenario():
        tid = await make_task(tmp_path, "Keep Going [Good000002a].mp4")
        res = await upload_covers(files=[cover_file("Keep Going [Good000002a].jpg"),
                                        cover_file("Nobody Here.png")])
        stored = {i["display_name"]: i["stored_name"] for i in res["items"]}
        stored.update({u["display_name"]: u["stored_name"] for u in res["unmatched"]})
        conf = await confirm_covers(CoverConfirmRequest(
            batch_id=res["batch_id"],
            bindings=[
                CoverBinding(stored_name=stored["Keep Going [Good000002a].jpg"], task_id=tid),
                CoverBinding(stored_name="99_deadbeef.jpg", task_id=tid),
            ],
            unmatched_action="keep",
        ))
        assert [b["task_id"] for b in conf["bound"]] == [tid]
        assert len(conf["failed"]) == 1
        assert conf["failed"][0]["reason"] == "暂存文件不存在"
        assert conf["kept"] == ["Nobody Here.png"]

        pool = await list_pending_covers()
        assert [c["display_name"] for c in pool["covers"]] == ["Nobody Here.png"]
        assert not (tmp_path / "covers" / "staging" / res["batch_id"]).exists()

    asyncio.run(scenario())


def test_pending_keeps_original_display_name(tmp_path):
    """未匹配封面进池后：展示名是原名（含 "..." / 空格），URL 名是纯 ASCII 物理名。"""
    async def scenario():
        original = "A Title... With Ellipsis & Spaces.jpg"
        res = await upload_covers(files=[cover_file(original)])
        await confirm_covers(CoverConfirmRequest(
            batch_id=res["batch_id"], bindings=[], unmatched_action="keep"))

        entry = (await list_pending_covers())["covers"][0]
        assert entry["display_name"] == original
        assert PHYS_NAME_RE.match(entry["name"])
        assert ".." not in entry["name"]

    asyncio.run(scenario())


def test_pending_preview_and_download_use_physical_name(tmp_path):
    """预览/下载走物理名 URL；下载文件名回退到用户原名。"""
    async def scenario():
        original = "Download Me... Please.jpg"
        res = await upload_covers(files=[cover_file(original)])
        await confirm_covers(CoverConfirmRequest(
            batch_id=res["batch_id"], bindings=[], unmatched_action="keep"))
        entry = (await list_pending_covers())["covers"][0]

        preview = await preview_pending_cover(entry["name"])
        assert preview.status_code == 200
        assert "content-disposition" not in preview.headers

        download = await download_pending_cover(entry["name"])
        assert download.status_code == 200
        assert quote(original) in download.headers["content-disposition"]

    asyncio.run(scenario())


def test_long_title_is_not_truncated_in_display_name(tmp_path):
    """超长标题：展示名一个字不丢，物理名保持短小。"""
    async def scenario():
        original = "Extremely Long Cover Title " * 10
        original = original.strip() + ".jpg"
        assert len(original) > 200

        res = await upload_covers(files=[cover_file(original)])
        entry = res["unmatched"][0]
        assert entry["display_name"] == original
        assert len(entry["stored_name"]) < 30

    asyncio.run(scenario())


def test_same_display_name_in_one_batch_no_collision(tmp_path):
    """同一批两张同名封面：物理名互不相同，进池子后两条都在。"""
    async def scenario():
        res = await upload_covers(files=[cover_file("Same Name.jpg"), cover_file("Same Name.jpg")])
        assert len(res["unmatched"]) == 2
        assert len({u["stored_name"] for u in res["unmatched"]}) == 2

        await confirm_covers(CoverConfirmRequest(
            batch_id=res["batch_id"], bindings=[], unmatched_action="keep"))
        pool = await list_pending_covers()
        assert len(pool["covers"]) == 2
        assert [c["display_name"] for c in pool["covers"]] == ["Same Name.jpg", "Same Name.jpg"]
        assert len({c["name"] for c in pool["covers"]}) == 2

    asyncio.run(scenario())


def test_missing_meta_falls_back_to_physical_name(tmp_path):
    """meta.json 丢失（历史残留）时，列表仍能返回，展示名回退成物理名。"""
    async def scenario():
        res = await upload_covers(files=[cover_file("Fallback Name.jpg")])
        await confirm_covers(CoverConfirmRequest(
            batch_id=res["batch_id"], bindings=[], unmatched_action="keep"))
        (tmp_path / "covers" / "pending" / "meta.json").unlink()

        entry = (await list_pending_covers())["covers"][0]
        assert entry["display_name"] == entry["name"]
        assert PHYS_NAME_RE.match(entry["name"])

    asyncio.run(scenario())
