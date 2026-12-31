"""core.modelspec.task_sig 单测（纯函数，无 IO）。

    web/venv/Scripts/python.exe tests/test_modelspec.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from app.core import modelspec


def test_sig_includes_stream_index():
    """F3 多音轨视频：不同音轨必须产生不同指纹，否则会错误复用缓存。"""
    a = modelspec.task_sig("/a/b.mkv", "zh", False, 0)
    b = modelspec.task_sig("/a/b.mkv", "zh", False, 1)
    assert a != b, "不同音轨应产生不同指纹"
    # 第二条与第三条音轨也要不同
    assert modelspec.task_sig("/a/b.mkv", "zh", False, 2) != b


def test_sig_stream_default_zero():
    """audio_stream_index 缺省（或不传）等价于 0。"""
    a = modelspec.task_sig("/a/b.wav", "zh", False)
    b = modelspec.task_sig("/a/b.wav", "zh", False, 0)
    assert a == b


def test_sig_lang_translate_distinct():
    """语言、翻译开关变化也应改变指纹。"""
    base = modelspec.task_sig("/a/b.wav", "auto", False, 0)
    assert modelspec.task_sig("/a/b.wav", "zh", False, 0) != base
    assert modelspec.task_sig("/a/b.wav", "auto", True, 0) != base


def test_sig_stable_for_same_path():
    """同一路径重复调用得到完全一致的指纹（含绝对路径归一）。"""
    p1 = modelspec.task_sig("/a/b.wav", "zh", False, 0)
    p2 = modelspec.task_sig("/a/b.wav", "zh", False, 0)
    assert p1 == p2


def test_sig_includes_model():
    """换模型必须改变指纹。

    真实故障：同一文件先用千问转写，切到 whisper 再转，命中了旧缓存直接
    返回千问结果。根因是指纹里没有模型字段。
    """
    whisper = modelspec.task_sig("/a/b.wav", "zh", False, 0, "", "ggml-base.bin")
    qwen = modelspec.task_sig("/a/b.wav", "zh", False, 0, "",
                              "qwen3-asr-0.6b-q4_k.gguf")
    assert whisper != qwen, "不同模型必须产生不同指纹"
    # 同模型仍应相等
    assert modelspec.task_sig("/a/b.wav", "zh", False, 0, "",
                              "ggml-base.bin") == whisper


if __name__ == "__main__":
    test_sig_includes_stream_index()
    test_sig_stream_default_zero()
    test_sig_lang_translate_distinct()
    test_sig_stable_for_same_path()
    test_sig_includes_model()
    print("ALL_MODELSPEC_TESTS_OK")
