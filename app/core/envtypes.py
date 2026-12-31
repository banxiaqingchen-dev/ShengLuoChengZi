"""环境检查数据类型（core 层）。

纯数据契约，不依赖 gradio、不依赖 infra。EnvReport 同时是服务层返回给 UI 的
唯一载体：UI 拿到的东西里不会有 subprocess、不会有 socket、不会有文件路径对象，
只有纯字典 / 列表 / 字符串。
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Optional

__all__ = ["CheckLevel", "CheckItem", "EnvReport"]


class CheckLevel(IntEnum):
    """严重程度，数值越大越严重，overall 取最大值（SKIP 不参与竞争）。"""

    SKIP = 0
    OK = 1
    INFO = 2
    WARN = 3
    FAIL = 4

    @property
    def symbol(self) -> str:
        return {0: "➖", 1: "✅", 2: "ℹ️", 3: "⚠️", 4: "❌"}[self.value]

    @property
    def label_zh(self) -> str:
        return {0: "跳过", 1: "正常", 2: "提示", 3: "警告", 4: "异常"}[self.value]


@dataclass
class CheckItem:
    """单条检查项。fix_action 非空时，UI 据此渲染修复按钮。"""

    key: str
    label: str
    level: CheckLevel
    summary: str
    detail: str = ""
    fix_action: Optional[str] = None
    fix_label: Optional[str] = None


@dataclass
class EnvReport:
    """一次完整环境检查的产物。"""

    items: list[CheckItem] = field(default_factory=list)
    generated_at: float = 0.0

    @property
    def overall(self) -> CheckLevel:
        if not self.items:
            return CheckLevel.SKIP
        return max(self.items, key=lambda i: int(i.level)).level

    def counts(self) -> dict[CheckLevel, int]:
        c = {lv: 0 for lv in CheckLevel}
        for it in self.items:
            c[it.level] += 1
        return c

    def to_rows(self) -> list[list]:
        """转成 Gradio DataFrame 的行（列：状态灯/项目/结论/详情/操作）。"""
        rows: list[list] = []
        for it in self.items:
            rows.append([
                it.level.symbol,
                it.label,
                it.summary,
                it.detail or "—",
                it.fix_label or "—",
            ])
        return rows

    def as_dict(self) -> dict:
        """服务层快照（纯字典，供 UI/测试消费）。"""
        return {
            "overall": self.overall.name,
            "generated_at": self.generated_at,
            "counts": {lv.name: v for lv, v in self.counts().items()},
            "items": [
                {
                    "key": i.key, "label": i.label, "level": i.level.name,
                    "symbol": i.level.symbol, "summary": i.summary,
                    "detail": i.detail,
                    "fix_action": i.fix_action, "fix_label": i.fix_label,
                }
                for i in self.items
            ],
        }


def make_report(items: list[CheckItem]) -> EnvReport:
    return EnvReport(items=items, generated_at=time.time())
