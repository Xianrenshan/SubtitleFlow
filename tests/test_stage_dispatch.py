"""阶段派活：数据迁移、派活规则矩阵、仅上传模式、下载解耦。

行为契约见 docs/product-contracts.md「阶段派活」「仅上传」「产物下载与状态解耦」。
全部离线：不加载模型、不联网、不碰开发库（conftest 注入临时 sqlite）。
API 端点直接以 asyncio.run 调用 async 端点函数（套件同款风格，路由不改变逻辑）。
"""
import asyncio
import io
import uuid
from datetime import datetime

import pytest
from fastapi import HTTPException, UploadFile
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from backend import database
from backend.config import backend_config
from backend.database import (
    create_task, get_task, get_all_tasks, get_oldest_pending, init_db,
    register_batch_tasks, update_task, cancel_task,
)
from backend.api.history import dispatch_tasks, list_tasks, reprocess_task
from backend.api.history import DispatchRequest
from backend.api.upload import complete_upload, init_upload, upload_video, UploadInitRequest


def new_id():
    return uuid.uuid4().hex


@pytest.fixture(autouse=True)
def _db():
    asyncio.run(init_db())


async def _task_columns(conn):
    result = await conn.execute(text("PRAGMA table_info(tasks)"))
    return {row[1] for row in result}


# ========== 数据模型与迁移 ==========
def test_init_db_creates_phase_and_run_group_columns():
    async def scenario():
        async with database.engine.begin() as conn:
            return await _task_columns(conn)

    cols = asyncio.run(scenario())
    assert "phase" in cols and "run_group_id" in cols, "init_db 后新列应存在"


def test_init_db_migrates_legacy_table_missing_new_columns(tmp_path, monkeypatch):
    """旧库（有 batch_id、无 phase / run_group_id）跑 init_db 必须补列，且不动旧数据。"""

    async def scenario():
        legacy_engine = create_async_engine(
            "sqlite+aiosqlite:///" + (tmp_path / "legacy.db").as_posix()
        )
        async with legacy_engine.begin() as conn:
            await conn.execute(text("""
                CREATE TABLE tasks (
                    task_id VARCHAR PRIMARY KEY,
                    status VARCHAR,
                    progress INTEGER,
                    current_step VARCHAR,
                    created_at DATETIME,
                    updated_at DATETIME,
                    input_video_path VARCHAR,
                    output_video_path VARCHAR,
                    output_zh_srt VARCHAR,
                    output_en_srt VARCHAR,
                    output_meta VARCHAR,
                    error_message VARCHAR,
                    task_config JSON,
                    step_progress INTEGER,
                    step_elapsed_sec FLOAT,
                    eta_sec FLOAT,
                    step_started_at DATETIME,
                    original_filename VARCHAR,
                    file_size INTEGER,
                    batch_id VARCHAR
                )
            """))
            await conn.execute(text(
                "INSERT INTO tasks (task_id, status) VALUES ('legacy-row', 'success')"
            ))

        monkeypatch.setattr(database, "engine", legacy_engine)
        await init_db()

        async with legacy_engine.begin() as conn:
            cols = await _task_columns(conn)
            row = (await conn.execute(text(
                "SELECT task_id, phase, run_group_id FROM tasks WHERE task_id='legacy-row'"
            ))).fetchone()
        await legacy_engine.dispose()
        return cols, row

    cols, row = asyncio.run(scenario())
    assert "phase" in cols and "run_group_id" in cols, "ALTER 补列失败，旧库升级会断"
    assert row == ("legacy-row", None, None), "补列不该改写旧数据"


def test_new_task_defaults_phase_full_and_no_group():
    async def scenario():
        tid = new_id()
        # status 用非 pending：共享临时库，别给队列断言留残留行（同 test_task_lifecycle 的约定）
        await create_task(tid, "a.mp4", status="success")
        return await get_task(tid)

    row = asyncio.run(scenario())
    assert row.phase == "full", "新任务缺省 phase 应为 full（历史行 NULL 亦按 full 解释）"
    assert row.run_group_id is None


def test_get_all_tasks_filters_by_run_group_id():
    async def scenario():
        group = new_id()
        in_group, out_group = new_id(), new_id()
        await create_task(in_group, "a.mp4", status="success", batch_id="b1")
        await create_task(out_group, "b.mp4", status="success", batch_id="b2")
        from backend.database import update_task
        await update_task(in_group, run_group_id=group)

        tasks, total = await get_all_tasks(run_group_id=group)
        return [t.task_id for t in tasks], total

    ids, total = asyncio.run(scenario())
    assert total == 1 and ids and ids[0] is not None


# ========== 派活规则矩阵 ==========
# 产物文件名与 backend/pipeline/artifacts.py 的推导一致（文件名即接口）
_ART_NAMES = {"en_srt": "demo.srt", "en_txt": "demo.txt", "words_json": "demo_words.json",
              "zh_srt": "demo_zh.srt", "meta": "demo_meta.json", "video": "demo_subtitled.mp4"}


@pytest.fixture
def artifacts_root(tmp_path, monkeypatch):
    """把派活前置检查/清产物用的产物根指到 tmp_path（monkeypatch 打在使用处）。"""
    from backend.pipeline import artifacts as artifacts_module
    monkeypatch.setattr(artifacts_module, "PROJECT_ROOT", tmp_path)
    return tmp_path


def _seed(artifacts_root, *, status="asr_done", filename="demo.mp4", with_source=True,
          with_arts=(), created_at=None, phase=None, run_group_id=None):
    """建一个休眠任务行 + 按需落产物文件，返回 task_id（含 created_at 定序能力）。"""
    tid = new_id()
    src = artifacts_root / "uploads" / f"{tid}.mp4"
    if with_source:
        src.parent.mkdir(parents=True, exist_ok=True)
        src.write_bytes(b"v")
    input_path = str(src) if with_source else str(artifacts_root / "uploads" / "gone.mp4")

    out_dir = artifacts_root / "output" / tid
    out_dir.mkdir(parents=True, exist_ok=True)
    db_fields = {}
    for key in with_arts:
        (out_dir / _ART_NAMES[key]).write_text("x", encoding="utf-8")
        db_field = {"en_srt": "output_en_srt", "zh_srt": "output_zh_srt",
                    "meta": "output_meta", "video": "output_video_path"}.get(key)
        if db_field:
            db_fields[db_field] = str(out_dir / _ART_NAMES[key])

    async def seed():
        await create_task(tid, input_path, original_filename=filename, status=status,
                          created_at=created_at)
        extras = dict(db_fields)
        if phase is not None:
            extras["phase"] = phase
        if run_group_id is not None:
            extras["run_group_id"] = run_group_id
        if extras:
            await update_task(tid, **extras)
        return tid

    return asyncio.run(seed())


async def _dispatch(stage, task_ids):
    return await dispatch_tasks(DispatchRequest(task_ids=task_ids, stage=stage))


def test_dispatch_normal_flips_and_groups_in_submission_order(artifacts_root):
    early = _seed(artifacts_root, status="uploaded", created_at=datetime(2026, 1, 1, 0, 0, 1))
    late = _seed(artifacts_root, status="uploaded", created_at=datetime(2026, 1, 1, 0, 0, 2))

    result = asyncio.run(_dispatch("full", [early, late]))
    assert result["rejected"] == [] and sorted(result["dispatched"]) == sorted([early, late])
    assert result["run_group_id"], "必须返回执行组号"

    async def assertions():
        rows = {tid: await get_task(tid) for tid in (early, late)}
        first = await get_oldest_pending()
        return rows, first

    rows, first = asyncio.run(assertions())
    for tid, row in rows.items():
        assert row.status == "pending", "派活后应翻转入队"
        assert row.phase == "full" and row.run_group_id == result["run_group_id"]
        assert row.progress == 0 and row.error_message is None
        assert row.step_started_at is None, "step 计时字段应清空"
    assert rows[early].created_at == datetime(2026, 1, 1, 0, 0, 1), "created_at 不得被派活改写（顺序根基）"
    assert first is not None and first.task_id == early, "执行顺序 = 派活提交顺序"

    asyncio.run(update_task(early, status="cancelled"))
    asyncio.run(update_task(late, status="cancelled"))


def test_dispatch_prerequisite_rejections(artifacts_root):
    no_transcript = _seed(artifacts_root, status="asr_done", with_arts=())          # 无英字幕
    no_translation = _seed(artifacts_root, status="asr_done", with_arts=("en_srt",))  # 无中文字幕
    no_source = _seed(artifacts_root, status="failed", with_source=False)           # 源视频没了

    r1 = asyncio.run(_dispatch("translate", [no_transcript]))
    assert r1["dispatched"] == []
    assert r1["rejected"] == [{"task_id": no_transcript, "filename": "demo.mp4",
                               "reason": "no_transcript"}]

    r2 = asyncio.run(_dispatch("burn", [no_translation]))
    assert r2["rejected"][0]["reason"] == "no_translation"

    r3 = asyncio.run(_dispatch("asr", [no_source]))
    assert r3["rejected"][0]["reason"] == "no_source"

    r4 = asyncio.run(_dispatch("full", [no_source]))
    assert r4["rejected"][0]["reason"] == "no_source", "完整流程同样要求源视频在场"

    async def status_of(tid):
        return (await get_task(tid)).status

    assert asyncio.run(status_of(no_transcript)) == "asr_done", "被拒任务不得被翻转状态"
    assert asyncio.run(status_of(no_translation)) == "asr_done"
    assert asyncio.run(status_of(no_source)) == "failed"


def test_dispatch_rejects_active_tasks(artifacts_root):
    actives = [_seed(artifacts_root, status=s) for s in ("uploading", "pending", "processing")]

    result = asyncio.run(_dispatch("full", actives))
    assert [r["reason"] for r in result["rejected"]] == ["active"] * 3
    assert result["dispatched"] == []

    for tid in actives:  # 收尾：别给共享临时库留 pending 残留
        asyncio.run(cancel_task(tid))


def test_dispatch_translate_clears_zh_and_meta_only(artifacts_root):
    tid = _seed(artifacts_root, status="success",
                with_arts=("en_srt", "zh_srt", "meta", "video"))

    result = asyncio.run(_dispatch("translate", [tid]))
    assert result["dispatched"] == [tid]

    out_dir = artifacts_root / "output" / tid
    row = asyncio.run(get_task(tid))
    assert not (out_dir / _ART_NAMES["zh_srt"]).exists(), "重跑翻译前必须清旧中文字幕，否则跳步假跑"
    assert not (out_dir / _ART_NAMES["meta"]).exists()
    assert (out_dir / _ART_NAMES["en_srt"]).exists(), "英字幕不在翻译阶段的清理范围"
    assert row.output_zh_srt is None and row.output_meta is None, "DB 产物字段同步置空"
    assert row.output_en_srt is not None and row.output_video_path is not None, "不清下游"

    asyncio.run(cancel_task(tid))


def test_dispatch_asr_clears_en_trio_and_keeps_zh(artifacts_root):
    tid = _seed(artifacts_root, status="failed",
                with_arts=("en_srt", "en_txt", "words_json", "zh_srt", "video"))

    result = asyncio.run(_dispatch("asr", [tid]))
    assert result["dispatched"] == [tid]

    out_dir = artifacts_root / "output" / tid
    row = asyncio.run(get_task(tid))
    for key in ("en_srt", "en_txt", "words_json"):
        assert not (out_dir / _ART_NAMES[key]).exists(), f"重跑识别前必须清英字幕三件套：{key}"
    assert row.output_en_srt is None
    assert (out_dir / _ART_NAMES["zh_srt"]).exists(), "识别阶段不得动下游中文字幕文件"
    assert row.output_zh_srt is not None, "识别阶段不得动下游 DB 字段"
    assert row.phase == "asr", "phase 应写为本次派活的阶段"

    asyncio.run(cancel_task(tid))


def test_dispatch_rejects_unknown_stage_and_empty_ids(artifacts_root):
    with pytest.raises(HTTPException):
        asyncio.run(_dispatch("bogus", [new_id()]))
    with pytest.raises(HTTPException):
        asyncio.run(_dispatch("asr", []))


def test_dispatch_burn_and_full_do_not_clear_artifacts(artifacts_root):
    tid = _seed(artifacts_root, status="success", with_arts=("en_srt", "zh_srt", "meta", "video"))

    result = asyncio.run(_dispatch("burn", [tid]))
    assert result["dispatched"] == [tid]
    out_dir = artifacts_root / "output" / tid
    row = asyncio.run(get_task(tid))
    for key in ("en_srt", "zh_srt", "meta"):
        assert (out_dir / _ART_NAMES[key]).exists(), f"压制/完整流程不清任何产物：{key}"
    assert row.output_zh_srt is not None

    asyncio.run(cancel_task(tid))


def test_list_tasks_exposes_phase_and_group_and_filters(artifacts_root):
    t1 = _seed(artifacts_root, status="uploaded", with_arts=("en_srt",),
               created_at=datetime(2026, 1, 1, 0, 0, 1))
    t2 = _seed(artifacts_root, status="asr_done", with_arts=("en_srt",),
               created_at=datetime(2026, 1, 1, 0, 0, 2))

    result = asyncio.run(_dispatch("translate", [t1, t2]))
    payload = asyncio.run(list_tasks(status=None, search=None, batch_id=None,
                                     run_group_id=result["run_group_id"],
                                     page=1, page_size=100))

    assert payload["total"] == 2
    by_id = {t["task_id"]: t for t in payload["tasks"]}
    assert set(by_id) == {t1, t2}
    for t in by_id.values():
        assert t["phase"] == "translate" and t["run_group_id"] == result["run_group_id"]

    for tid in (t1, t2):
        asyncio.run(update_task(tid, status="success"))  # 收尾防 pending 残留


# ========== 仅上传模式 ==========
def _chunked_upload(tmp_path, monkeypatch, mode):
    """走完 register → init → 落分片 → complete 的分片上传链路，返回 (task_id, complete 响应)。"""
    upload_dir = tmp_path / "uploads"
    monkeypatch.setattr(backend_config, "UPLOAD_DIR", upload_dir)
    tid = new_id()
    asyncio.run(register_batch_tasks("batch-" + tid[:6], [{"task_id": tid, "filename": "demo.mp4"}]))
    init = asyncio.run(init_upload(UploadInitRequest(
        filename="demo.mp4", file_size=1, total_chunks=1, task_id=tid, mode=mode)))
    (upload_dir / ".chunks" / init["upload_id"] / "chunk_0").write_bytes(b"v")
    # 直接调用端点函数时 FastAPI 的 Query 默认值对象会原样传入（真值），必须显式给参数
    resp = asyncio.run(complete_upload(upload_id=init["upload_id"], has_subtitle=False))
    return tid, resp


def test_upload_only_lands_uploaded_and_is_not_consumed(tmp_path, monkeypatch):
    tid, resp = _chunked_upload(tmp_path, monkeypatch, mode="upload_only")

    row = asyncio.run(get_task(tid))
    assert resp["status"] == "uploaded"
    assert row.status == "uploaded", "仅上传模式不得入队"
    assert row.current_step == "已上传，等待派活"
    queued = asyncio.run(get_oldest_pending())
    assert queued is None or queued.task_id != tid, "消费者不得取走 uploaded 任务"


def test_auto_mode_upload_still_lands_pending(tmp_path, monkeypatch):
    tid, resp = _chunked_upload(tmp_path, monkeypatch, mode="auto")

    row = asyncio.run(get_task(tid))
    assert resp["status"] == "pending"
    assert row.status == "pending", "自动模式回归：上传完成照旧入队"

    asyncio.run(cancel_task(tid))


def test_simple_upload_query_mode_lands_uploaded(tmp_path, monkeypatch):
    upload_dir = tmp_path / "uploads"
    monkeypatch.setattr(backend_config, "UPLOAD_DIR", upload_dir)
    tid = new_id()
    asyncio.run(register_batch_tasks("batch-" + tid[:6], [{"task_id": tid, "filename": "demo.mp4"}]))

    up = UploadFile(file=io.BytesIO(b"v"), filename="demo.mp4")
    resp = asyncio.run(upload_video(file=up, subtitle=None, task_id=tid, mode="upload_only"))

    row = asyncio.run(get_task(tid))
    assert resp != {"task_id": tid, "status": "discarded"}
    assert row.status == "uploaded" and row.current_step == "已上传，等待派活"


def test_register_batch_rejects_unknown_mode():
    from backend.api.upload import RegisterBatchRequest, register_batch
    with pytest.raises(HTTPException):
        asyncio.run(register_batch(RegisterBatchRequest(
            items=[{"filename": "demo.mp4", "file_size": 1}], mode="yolo")))


# ========== 下载解耦：产物在即可下，不看状态 ==========
@pytest.fixture
def download_client():
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from backend.api import download as download_api
    app = FastAPI()
    app.include_router(download_api.router, prefix="/api")
    return TestClient(app)


def test_download_released_by_file_in_dormant_status(artifacts_root, download_client):
    tid = _seed(artifacts_root, status="asr_done", with_arts=("en_srt",))

    res = download_client.get(f"/api/download/{tid}/en_srt")
    assert res.status_code == 200, "识别完成的休眠任务，英字幕在盘上就必须可下载"
    res = download_client.get(f"/api/download/{tid}/zh_srt")
    assert res.status_code == 404, "没跑过翻译，中文字幕产物不存在应 404"


def test_download_404_when_field_points_to_missing_file(artifacts_root, download_client):
    tid = _seed(artifacts_root, status="translated", with_arts=("zh_srt",))
    (artifacts_root / "output" / tid / _ART_NAMES["zh_srt"]).unlink()  # 文件被人清了

    res = download_client.get(f"/api/download/{tid}/zh_srt")
    assert res.status_code == 404, "DB 字段在但文件没了，必须 404 而不是 500"


def test_download_success_old_path_regression(artifacts_root, download_client):
    tid = _seed(artifacts_root, status="success", with_arts=("en_srt", "zh_srt", "meta", "video"))
    for file_type in ("video", "zh_srt", "en_srt", "meta"):
        assert download_client.get(f"/api/download/{tid}/{file_type}").status_code == 200


def test_download_backend_stays_lenient_for_active_status(artifacts_root, download_client):
    """后端不做活跃态拦截是契约里的刻意取舍（前端负责隐藏按钮）；这里钉住这个行为。"""
    tid = _seed(artifacts_root, status="processing", with_arts=("en_srt",))
    assert download_client.get(f"/api/download/{tid}/en_srt").status_code == 200


def test_download_unknown_task_404(artifacts_root, download_client):
    assert download_client.get(f"/api/download/{new_id()}/en_srt").status_code == 404


# ========== 重新制作与派活的互恰 ==========
def test_reprocess_resets_phase_and_group(tmp_path, monkeypatch):
    from backend.pipeline import artifacts as artifacts_module
    monkeypatch.setattr(artifacts_module, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(backend_config, "OUTPUT_DIR", tmp_path / "output")

    tid = _seed(tmp_path, status="translated", phase="translate", run_group_id="old-group")

    resp = asyncio.run(reprocess_task(tid))
    row = asyncio.run(get_task(tid))
    assert resp["status"] == "pending"
    assert row.status == "pending"
    assert row.phase == "full", "重新制作 = 从头完整重跑，必须抹掉上次派活的阶段"
    assert row.run_group_id is None, "不挂在旧执行组上，刷新还原走 batch_id 老路"

    asyncio.run(cancel_task(tid))
