"""配置契约：模板、Pydantic 声明、后端读取点三者必须一致。

写这个文件的起因是一个真实缺陷：subtitle_reconstruction.py 读 config["subtitle"]，
而 config.json / 模板 / Pydantic 模型里只有 subtitle_reconstruction 段——
段名对不上导致整节调参项静默失效（代码悄悄退回硬编码默认值，页面怎么调都没反应）。
下面这几条测试就是这个类问题的探测器。
"""
import json
import re
from pathlib import Path

import pytest

from backend.api.config import ConfigUpdate
from backend.pipeline.subtitle_reconstruction import reconstruct_and_save

REPO_ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = REPO_ROOT / "config.example.json"
BACKEND_SOURCES = [
    p for p in (REPO_ROOT / "backend").rglob("*.py")
    if p.name != "config.py" or p.parent.name != "api"
]


@pytest.fixture(scope="module")
def template():
    return json.loads(TEMPLATE.read_text(encoding="utf-8"))


def _config_reads():
    """扫描后端里所有 config.get("X") / config["X"] 形式的段名读取。"""
    pattern = re.compile(r'\bconfig(?:\.get\(|\[)\s*["\']([a-z_][a-z0-9_]*)["\']')
    reads = set()
    for p in BACKEND_SOURCES:
        reads.update(pattern.findall(p.read_text(encoding="utf-8")))
    return reads


# Step3 在任务运行期往 config 里塞的缓存键，不属于配置文件字段
RUNTIME_ONLY_KEYS = {"translation_system_prompt", "safe_base_name", "original_filename",
                     "_fallback_exhausted"}


def test_template_ships_placeholders_not_real_secrets(template):
    """模板必须带占位密钥——能进仓库的只允许是占位符。
    真实 config.json 被 gitignore、且每台机器不同，不在 pytest 管辖范围；
    防真密钥入库靠 .gitignore 与 AGENTS 验收第 5 条，不靠这条测试。"""
    assert template, "配置模板不应为空"
    assert template["online_api"]["api_key"] == "REPLACE-WITH-YOUR-API-KEY"
    assert template["online_api"]["fallbacks"] == []


def test_every_template_section_is_read_by_backend(template):
    """模板里摆了却没人读的段 = 整节死配置（本次 bug 的形态）。"""
    reads = _config_reads()
    unread = [section for section in template if section not in reads]
    assert not unread, f"config.example.json 中这些段后端从未读取: {unread}"


def test_backend_does_not_read_sections_missing_from_template(template):
    """代码问了模板里没有的段 = 静默走默认值（typo 或改名没同步）。"""
    orphans = sorted(_config_reads() - set(template) - RUNTIME_ONLY_KEYS)
    assert not orphans, f"后端读取了模板中不存在的配置段: {orphans}"


def test_pydantic_schema_and_template_agree_on_top_level_sections(template):
    """前端 POST /api/config 只按 Pydantic 校验，两边段名不一致就会出现"能存不能读"。"""
    declared = set(ConfigUpdate.model_fields)
    in_template = set(template)
    assert declared == in_template, (
        f"模板缺失: {sorted(in_template - declared)}；Pydantic 多余: {sorted(declared - in_template)}")


def test_ffmpeg_preset_is_validated_and_defaults_to_veryfast(template):
    """preset 只接受 x264 合法档位：ffmpeg 收到未知 preset 会直接退出，必须在配置层收口。"""
    from backend.api.config import FfmpegConfig

    assert template["ffmpeg"]["preset"] == "veryfast"
    assert FfmpegConfig(executable="ffmpeg", ffprobe="ffprobe").preset == "veryfast"
    assert FfmpegConfig(executable="ffmpeg", ffprobe="ffprobe", preset="medium").preset == "medium"
    assert FfmpegConfig(executable="ffmpeg", ffprobe="ffprobe", preset="ultra-fast").preset == "veryfast"


def test_subtitle_reconstruction_knobs_are_honoured(tmp_path, fake_whisper_result, template):
    """行为级探针：改配置必须改变产出。段名或键名再被改错，这条就会红。"""
    # 30 个长词，总长远超各种阈值，保证触发切分
    words = [("word%02d" % i, i * 0.4, i * 0.4 + 0.35) for i in range(30)]
    result = fake_whisper_result([words])

    def count_for(max_clause_chars):
        cfg = json.loads(json.dumps(template))
        cfg["subtitle_reconstruction"]["max_clause_chars"] = max_clause_chars
        _, txt, _ = reconstruct_and_save(result, tmp_path, f"clip_{max_clause_chars}", cfg)
        return len(txt.read_text(encoding="utf-8").strip().split("\n\n"))

    assert count_for(20) > count_for(200), "max_clause_chars 未生效：配置段名/键名读写不一致"
