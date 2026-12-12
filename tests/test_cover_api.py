"""封面补传接口：上传暂存 → 确认绑定 → 下载/预览 → 未匹配池 → 删除任务连带清封面。

全部离线：UPLOAD_DIR 指向 tmp_path，DB 用 conftest 注入的临时 sqlite。
直接 await 端点函数（不引 TestClient，避免新增 httpx 依赖）。
各用例的 task_id 与视频ID 都保持唯一，避免共享临时库互相匹配。
"""
import asyncio
import io
import uuid
from pathlib import Path

import pytest
from fastapi import HTTPException
from starlette.datastructures import UploadFile

import backend.api.cover as cover_api
from backend.api.cover import (
    CoverBinding, CoverConfirmRequest, bind_pending_cover, confirm_covers,
    delete_pending_cover, download_pending_cover, list_pending_covers,
    preview_pending_cover, preview_task_cover, upload_covers,
)
from backend.api.download import download_file
from backend.api.history import _delete_task_files, list_tasks
from backend.config import backend_config
from backend.database import create_task, get_task, init_db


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
                            page=1, page_size=1000)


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
    """未匹配封面 keep → 进池子，可预览/下载/手动绑定。"""
    async def scenario():
        res = await upload_covers(files=[cover_file("random_cover_2.jpg")])
        assert res["items"] == []
        assert res["unmatched"][0]["display_name"] == "random_cover_2.jpg"
        assert res["unmatched"][0]["stored_name"].endswith(".jpg")

        conf = await confirm_covers(CoverConfirmRequest(
            batch_id=res["batch_id"], bindings=[], unmatched_action="keep"))
        assert conf["kept"] == ["random_cover_2.jpg"]

        pool = await list_pending_covers()
        assert [c["name"] for c in pool["covers"]] == ["random_cover_2.jpg"]
        assert pool["covers"][0]["size"] > 0
        assert pool["covers"][0]["uploaded_at"]

        preview = await preview_pending_cover("random_cover_2.jpg")
        assert preview.status_code == 200
        assert "content-disposition" not in preview.headers
        download = await download_pending_cover("random_cover_2.jpg")
        assert download.status_code == 200
        assert "random_cover_2.jpg" in download.headers["content-disposition"]

        tid = await make_task(tmp_path, "Whatever [What00001a].mp4")
        bound = await bind_pending_cover(cover_api.PendingBindRequest(
            name="random_cover_2.jpg", task_id=tid))
        assert Path(bound["cover_path"]).is_file()
        assert (await get_task(tid)).cover_path == bound["cover_path"]
        assert (await list_pending_covers())["covers"] == [], "绑定后池子里不应再有这张"

    asyncio.run(scenario())


def test_unmatched_discard_and_delete_pending(tmp_path):
    """discard 直接删；池子里的封面可单独 DELETE。"""
    async def scenario():
        res = await upload_covers(files=[cover_file("throw_away.png")])
        conf = await confirm_covers(CoverConfirmRequest(
            batch_id=res["batch_id"], bindings=[], unmatched_action="discard"))
        assert conf["discarded"] == ["throw_away.png"]
        assert (await list_pending_covers())["covers"] == []
        assert not (tmp_path / "covers" / "pending" / "throw_away.png").exists()

        res2 = await upload_covers(files=[cover_file("keep_me.png")])
        await confirm_covers(CoverConfirmRequest(
            batch_id=res2["batch_id"], bindings=[], unmatched_action="keep"))
        assert await delete_pending_cover("keep_me.png") == {"deleted": True}
        with pytest.raises(HTTPException) as gone:
            await delete_pending_cover("keep_me.png")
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


def test_path_traversal_is_rejected(tmp_path):
    """confirm 的 stored_name / batch_id 与 pending 的 name 都只接受普通文件名。"""
    async def scenario():
        res = await upload_covers(files=[cover_file("pool.jpg")])
        tid = await make_task(tmp_path, "Pool Video [Pool000001a].mp4")
        with pytest.raises(HTTPException) as traversal:
            await confirm_covers(CoverConfirmRequest(
                batch_id=res["batch_id"],
                bindings=[CoverBinding(stored_name="../../evil.jpg", task_id=tid)],
                unmatched_action="discard",
            ))
        assert traversal.value.status_code == 400
        with pytest.raises(HTTPException) as pending_traversal:
            await delete_pending_cover("../evil.jpg")
        assert pending_traversal.value.status_code == 400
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
