"""ASR 引擎分派与 Phonon 适配器：全程 monkeypatch。

不加载模型、不起真实子进程、不联网（测试红线见 AGENTS.md 与方案第 4 节）。
whisper 侧用 sys.modules 注入假模块，连 step2_whisper 的 import 都不触发。
"""
import json
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest

from backend.pipeline import asr, asr_phonon


def _fake_whisper_module(calls):
    """替身 step2_whisper：只记录被调用，避免真实导入 stable_whisper。"""
    module = ModuleType("backend.pipeline.step2_whisper")

    def run_whisper(video_path, config, prompt_text="", output_dir=None,
                    progress_callback=None, progress_dict=None):
        calls.append("whisper")
        return "whisper-result"

    module.run_whisper = run_whisper
    return module


def _phonon_config(threads=0, hotword_limit=25):
    return {
        "asr": {"engine": "phonon", "phonon_model": "phonon-2.5-en",
                "phonon_threads": threads, "hotword_limit": hotword_limit},
        "ffmpeg": {"executable": "ffmpeg-x"},
    }


def _install_fake_process(monkeypatch, calls, payload, fermion_returncode=0):
    """拦掉 subprocess.run：ffmpeg 那步把 wav 落盘（好验证 finally 清理），fermion 那步回 JSON。"""

    def fake_run(cmd, **kwargs):
        calls.append({"cmd": cmd, "kwargs": kwargs})
        if cmd[0] == "ffmpeg-x":
            Path(cmd[-1]).write_bytes(b"RIFF")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=fermion_returncode,
                               stdout=json.dumps(payload), stderr="boom")

    monkeypatch.setattr(asr_phonon.subprocess, "run", fake_run)


def test_dispatch_defaults_to_whisper_when_asr_section_missing(monkeypatch):
    calls = []
    monkeypatch.setitem(sys.modules, "backend.pipeline.step2_whisper",
                        _fake_whisper_module(calls))

    assert asr.run_asr(Path("v.mp4"), {}) == "whisper-result"
    assert calls == ["whisper"]


def test_dispatch_routes_phonon_engine(monkeypatch):
    calls = []

    def fake_run_phonon(video_path, config, prompt_text="", output_dir=None,
                        progress_callback=None, progress_dict=None):
        calls.append("phonon")
        return "phonon-result"

    monkeypatch.setattr(asr_phonon, "run_phonon", fake_run_phonon)

    assert asr.run_asr(Path("v.mp4"), {"asr": {"engine": "phonon"}}) == "phonon-result"
    assert calls == ["phonon"]


def test_unknown_engine_warns_loudly_and_falls_back_to_whisper(monkeypatch, capsys):
    calls = []
    monkeypatch.setitem(sys.modules, "backend.pipeline.step2_whisper",
                        _fake_whisper_module(calls))

    asr.run_asr(Path("v.mp4"), {"asr": {"engine": "typo"}})

    out = capsys.readouterr().out
    assert "typo" in out and "回退" in out, "未知引擎必须打印警告，不许静默回退"
    assert calls == ["whisper"]


def test_hotwords_strip_quotes_dedupe_and_truncate():
    prompt = '"Man Utd", Old Trafford, man utd, A,  , Bruno Fernandes, Rashford'
    assert asr_phonon.prompt_to_hotwords(prompt) == [
        "Man Utd", "Old Trafford", "Bruno Fernandes", "Rashford"]  # 单字符 "A" 被丢弃

    many = ", ".join(f"Term{i}" for i in range(40))
    assert len(asr_phonon.prompt_to_hotwords(many, limit=25)) == 25


def test_payload_conversion_keeps_punctuation_drops_empty_and_passes_truncated():
    payload = {"words": [
        {"text": "The", "start": 0.32, "end": 0.48},
        {"text": "  ", "start": 0.48, "end": 0.5},
        {"text": "transcript,", "start": 0.48, "end": 1.04},
    ], "truncated": True}

    result, truncated = asr_phonon.phonon_payload_to_result(payload)

    assert truncated is True, "truncated 必须透传，不能吞掉"
    assert len(result.segments) == 1
    assert [w.word for w in result.segments[0].words] == ["The", "transcript,"]


def test_run_phonon_builds_command_with_json_hotwords_threads_and_hf_mirror(monkeypatch, tmp_path):
    monkeypatch.delenv("HF_ENDPOINT", raising=False)
    calls = []
    _install_fake_process(monkeypatch, calls,
                          {"words": [{"text": "Hi", "start": 0.0, "end": 0.3}]})
    monkeypatch.setattr(asr_phonon, "find_fermion", lambda: "/fake/fermion")

    progress = {"percent": 0}
    reported = []
    asr_phonon.run_phonon(
        tmp_path / "clip.mp4", _phonon_config(threads=4, hotword_limit=3),
        prompt_text="Man Utd, Old Trafford, Bruno Fernandes, Rashford",
        output_dir=tmp_path / "out",
        progress_callback=lambda percent, eta: reported.append(percent),
        progress_dict=progress,
    )

    ffmpeg_cmd = calls[0]["cmd"]
    assert ffmpeg_cmd[0] == "ffmpeg-x"
    assert ffmpeg_cmd[ffmpeg_cmd.index("-ar") + 1] == "16000"
    assert ffmpeg_cmd[ffmpeg_cmd.index("-ac") + 1] == "1"
    assert ffmpeg_cmd[ffmpeg_cmd.index("-vn") + 1] == "-acodec"

    fermion_cmd = calls[1]["cmd"]
    assert fermion_cmd[:3] == ["/fake/fermion", "transcribe", "phonon-2.5-en"]
    assert "--json" in fermion_cmd
    assert fermion_cmd[fermion_cmd.index("--hotwords") + 1] == "Man Utd,Old Trafford,Bruno Fernandes"
    assert fermion_cmd[fermion_cmd.index("--threads") + 1] == "4"
    assert calls[1]["kwargs"]["env"]["HF_ENDPOINT"] == "https://hf-mirror.com"

    assert reported[0] == 2 and reported[-1] == 100, "必须以已开始开头、以 100 收尾"
    assert reported == sorted(reported), "进度不允许回退"
    assert progress["percent"] == 100


def test_missing_fermion_raises_runtime_error_with_install_hint(monkeypatch, tmp_path):
    monkeypatch.setattr(asr_phonon.shutil, "which", lambda name: None)
    monkeypatch.setattr(asr_phonon.sys, "executable", str(tmp_path / "python.exe"))

    with pytest.raises(RuntimeError) as excinfo:
        asr_phonon.find_fermion()
    assert "pip install -r requirements.txt" in str(excinfo.value)


def test_temp_wav_is_removed_on_success_and_failure(monkeypatch, tmp_path):
    payload = {"words": [{"text": "Hi", "start": 0.0, "end": 0.3}]}

    for returncode in (0, 1):
        calls = []
        _install_fake_process(monkeypatch, calls, payload, fermion_returncode=returncode)
        monkeypatch.setattr(asr_phonon, "find_fermion", lambda: "/fake/fermion")
        out_dir = tmp_path / f"out{returncode}"

        if returncode == 0:
            asr_phonon.run_phonon(tmp_path / "clip.mp4", _phonon_config(),
                                  output_dir=out_dir)
        else:
            with pytest.raises(RuntimeError) as excinfo:
                asr_phonon.run_phonon(tmp_path / "clip.mp4", _phonon_config(),
                                      output_dir=out_dir)
            assert "boom" in str(excinfo.value), "失败原因要带 stderr 末尾"

        assert Path(calls[0]["cmd"][-1]).exists() is False, "16k 临时音轨必须在 finally 里删掉"
        assert list(out_dir.glob("temp_*_phonon16k.wav")) == []


def test_estimate_percent_advances_and_caps_at_90():
    # 100 秒音频按 14 倍速估算，总耗时约 7.14 秒
    assert asr_phonon.estimate_percent(0, 100) == 0
    halfway = asr_phonon.estimate_percent(100 / asr_phonon.PHONON_RTF / 2, 100)
    assert 48 <= halfway <= 51, "过半时应在 50% 附近"
    assert asr_phonon.estimate_percent(100, 100) == 90, "超时后封顶 90%，不许假装 99%"
    assert asr_phonon.estimate_percent(1, 0) == 90, "时长未知时直接封顶"


def test_wav_duration_reads_real_file_and_tolerates_garbage(tmp_path):
    import wave

    good = tmp_path / "good.wav"
    with wave.open(str(good), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(16000)
        w.writeframes(b"\x00\x00" * 16000 * 3)
    assert abs(asr_phonon._wav_duration(good) - 3.0) < 0.01

    bad = tmp_path / "bad.wav"
    bad.write_bytes(b"RIFF")
    assert asr_phonon._wav_duration(bad) == 0.0
