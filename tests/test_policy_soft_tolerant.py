"""软剔除不放弃版（soft_chat_tolerant）的离线用例。

核心诉求：生成笔记、面试素材这类多片任务，单片被内容策略拦住时应该剔掉命中行
继续，不该让整篇归零。这里用假模型把几种典型场景钉住。
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.core.policy_soft import _trim_halves, soft_chat_tolerant  # noqa: E402


class PolicyError(Exception):
    """假的内容策略异常，只带 kind 与 detail，够 policy_soft 识别。"""

    kind = "content_policy"
    detail = "content_policy_violation"

    def __init__(self, msg: str = "被拦") -> None:
        super().__init__(msg)
        self.message = msg


def _msgs(lines: list[str]) -> list[dict]:
    return [{"role": "system", "content": "把素材写成笔记"},
            {"role": "user", "content": "\n".join(lines)}]


def test_unknown_word_located_and_dropped():
    """表外触发词（墙内）：二分定位到那一行，只删该行就放行。"""
    lines = [f"P{i} 普通内容第 {i} 段" for i in range(1, 17)]
    lines[7] = "P8 墙内扣子，墙内扣子，对，"
    sends: list[str] = []

    def send(msgs):
        body = msgs[-1]["content"]
        sends.append(body)
        if "墙内" in body:
            raise PolicyError()
        return "笔记正文"

    calls = {"n": 0}

    def probe(msgs):
        calls["n"] += 1
        if "墙内" in msgs[-1]["content"]:
            raise PolicyError()
        return "ok"

    text, drops, ok = soft_chat_tolerant(send, _msgs(lines), tag="用例-表外词", probe=probe)
    assert ok is True, "定位到具体行后应该能生成"
    assert text == "笔记正文"
    assert len(drops) == 1, f"只该删一行，实际 {len(drops)}"
    assert "墙内" in drops[0].text
    assert calls["n"] > 0, "应该用过探测定位"
    assert all("墙内" not in s for s in sends[-1:]), "最后一次重发不该再带触发行"


def test_trim_to_floor_returns_not_ok():
    """剔到只剩底线仍被拦：返回 False，不抛异常。"""
    lines = [f"P{i} 每行都有墙内" for i in range(1, 9)]

    def send(msgs):
        raise PolicyError()

    text, drops, ok = soft_chat_tolerant(send, _msgs(lines), tag="用例-剔不动", floor=1,
                                        max_rounds=2)
    assert ok is False
    assert text == ""
    assert len(drops) > 0, "应该记录剔掉了哪些行"


def test_other_errors_reraise():
    """网络类错误不该被当拦截处理，原样抛。"""

    class NetError(Exception):
        kind = "network"

    def send(msgs):
        raise NetError("连接失败")

    try:
        soft_chat_tolerant(send, _msgs(["P1 a"]))
    except NetError:
        pass
    else:
        raise AssertionError("非内容策略异常必须原样抛")


def test_trim_halves_keeps_floor():
    ranked = [(0.0, i, f"第{i}行", []) for i in range(1, 5)]
    cut = _trim_halves(ranked, floor=1)
    assert cut == ranked[2:], "砍半应丢后半"
    assert _trim_halves(ranked[:1], floor=1) == [], "只剩一行时不该再砍"


if __name__ == "__main__":
    for fn in (test_unknown_word_located_and_dropped, test_trim_to_floor_returns_not_ok,
               test_other_errors_reraise, test_trim_halves_keeps_floor):
        fn()
        print(f"PASS {fn.__name__}")