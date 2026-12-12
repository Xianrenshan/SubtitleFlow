"""封面匹配纯函数：视频ID / 同名 / 相似度 三级规则与冲突消解。

规则见 docs/cover-upload-plan.md 第 3 节。这里是"封面能不能对上视频"的唯一判据，
错了会静默把封面绑到别的任务上，因此每条优先级与冲突消解都要钉住。
"""
from datetime import datetime

from backend.covers import extract_video_id, match_covers, normalize_stem, similarity


def task(task_id, filename, created_at=None):
    return {"task_id": task_id, "original_filename": filename, "created_at": created_at}


def only_match(cover_names, tasks):
    result = match_covers(cover_names, tasks)
    assert len(result["matches"]) == 1, result
    return result["matches"][0]


# ========== 1. 视频ID 命中 ==========
def test_video_id_hit():
    m = only_match(
        ["Nike Can't Go Back [ijKC17MK8TE].jpg"],
        [task("t1", "Nike Can't Go Back [ijKC17MK8TE].mp4")],
    )
    assert m["method"] == "video_id"
    assert m["score"] == 1.0
    assert m["task_id"] == "t1"
    assert m["cover_name"] == "Nike Can't Go Back [ijKC17MK8TE].jpg"


# ========== 2. 全角标点：归一化后同名 ==========
def test_fullwidth_punctuation_same_name():
    name = "War, Murder & Stellantis： Is it Finally Over for Alfa Romeo？"
    m = only_match([name + ".png"], [task("t1", name + ".mp4")])
    assert m["method"] == "same_name"
    assert m["score"] == 1.0


# ========== 3. 弯引号 ==========
def test_curly_quote_video_id():
    m = only_match(
        ["Amazon’s New Grand Tour Hosts Are Already Dividing Fans [loPHlbJKaj8].webp"],
        [task("t1", "Amazon’s New Grand Tour Hosts Are Already Dividing Fans [loPHlbJKaj8].mp4")],
    )
    assert m["method"] == "video_id"


# ========== 4. 无 ID 且同名 ==========
def test_no_id_same_name():
    name = ("IShowSpeed accidentally discovers he may be one of the most athletically "
            "gifted people in the world")
    m = only_match([name + ".jpg"], [task("t1", name + ".mp4")])
    assert m["method"] == "same_name"


# ========== 5. 尾部噪声词：ID 优先于同名 ==========
def test_trailing_noise_word_and_id_priority():
    m = only_match(
        ["Where EVERY F1 driver lives [u3tCXIssTKk]_封面.jpg"],
        [task("t1", "Where EVERY F1 driver lives [u3tCXIssTKk].mp4")],
    )
    # 实现顺序为 ID 优先，故噪声词不影响结论
    assert m["method"] == "video_id"
    # 噪声词确实被归一化吃掉：去掉 ID 后两者归一化串相等
    assert normalize_stem("Where EVERY F1 driver lives [u3tCXIssTKk]_封面") == \
        normalize_stem("Where EVERY F1 driver lives [u3tCXIssTKk]")


# ========== 6. 相似度 ==========
def test_truncated_title_falls_back_to_similarity():
    stem = "How Chema Andrés TRANSFORMED Brighton Into DARK HORSES"
    truncated = stem[: int(len(stem) * 0.8)]
    m = only_match([truncated + ".jpg"], [task("t1", stem + ".mp4")])
    assert m["method"] == "similarity"
    assert 0.85 <= m["score"] < 1.0
    assert isinstance(m["score"], float)


# ========== 7. 一张封面命中多个同名任务 → 取 created_at 最新 ==========
def test_one_cover_matches_multiple_tasks_takes_latest():
    name = "Duplicate Upload.mp4"
    m = only_match(
        ["Duplicate Upload.jpg"],
        [
            task("old", name, datetime(2026, 1, 1)),
            task("new", name, datetime(2026, 6, 1)),
        ],
    )
    assert m["task_id"] == "new"
    assert "还有 1 个同名任务" in m["note"]


# ========== 8. 多张封面命中同一任务 → 只留最优，另一张进 unmatched ==========
def test_multiple_covers_for_one_task_keep_best():
    result = match_covers(
        ["Nike Can't Go Back [ijKC17MK8TE].jpg", "Nike Cant Go Back [ijKC17MK8TE].png"],
        [task("t1", "Nike Can't Go Back [ijKC17MK8TE].mp4")],
    )
    assert len(result["matches"]) == 1
    assert result["matches"][0]["method"] == "video_id"
    assert result["matches"][0]["cover_name"] == "Nike Can't Go Back [ijKC17MK8TE].jpg"
    assert len(result["unmatched"]) == 1
    assert result["unmatched"][0]["cover_name"] == "Nike Cant Go Back [ijKC17MK8TE].png"
    assert "目标已被" in result["unmatched"][0]["note"]


# ========== 9. 完全无关的封面名 ==========
def test_unrelated_cover_is_unmatched():
    result = match_covers(["random_cover_2.jpg"], [task("t1", "Nike Can't Go Back [ijKC17MK8TE].mp4")])
    assert result["matches"] == []
    assert [u["cover_name"] for u in result["unmatched"]] == ["random_cover_2.jpg"]


# ========== 10. 退化输入不抛异常 ==========
def test_degenerate_inputs():
    assert match_covers([], [task("t1", "a.mp4")]) == {"matches": [], "unmatched": []}
    assert match_covers([], []) == {"matches": [], "unmatched": []}
    result = match_covers(["a.jpg"], [])
    assert result["matches"] == []
    assert len(result["unmatched"]) == 1
    # 空文件名不该把任务匹配上
    assert match_covers(["x.jpg"], [task("t1", "")])["matches"] == []


# ========== 辅助函数 ==========
def test_extract_video_id_and_normalize():
    assert extract_video_id("Nike Can't Go Back [ijKC17MK8TE].mp4") == "ijKC17MK8TE"
    assert extract_video_id("no id here.mp4") is None
    # 全角方括号经 NFKC 也可识别
    assert extract_video_id("X ［ijKC17MK8TE］.mp4") == "ijKC17MK8TE"
    assert normalize_stem("A_b-C 封面.jpg") == "abc"
    assert similarity("abc", "abc") == 1.0
