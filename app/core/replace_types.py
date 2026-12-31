"""文本精校相关的纯数据类型（core 层，无副作用）。

仅承载「替换规则 / 预览 / 结果」的数据结构，供 services 组装、ui 只读消费。
实际的文本替换与格式重建在 core/replace.py（纯函数）与 services/replace_service.py。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class ReplaceRule:
    """单条替换规则。

    mode 取值（ui 层传入）："普通" | "正则" | "全词" | "大小写"
    解析为 (regex, whole_word, case_sensitive)：
      - 普通：regex=False, case_sensitive=False
      - 正则：regex=True
      - 全词：regex=False, 但加 \\b 词边界（对拉丁文有效）
      - 大小写：regex=False, case_sensitive=True
    """

    find: str = ""
    replace: str = ""
    mode: str = "普通"           # 普通 / 正则 / 全词 / 大小写
    enabled: bool = True
    note: str = ""

    def as_dict(self) -> dict:
        return {
            "find": self.find, "replace": self.replace, "mode": self.mode,
            "enabled": self.enabled, "note": self.note,
        }

    @staticmethod
    def from_row(row) -> "ReplaceRule":
        """从 UI Dataframe 的一行（[查找, 替换, 模式, 启用]）构造。"""
        find, replace, mode, enabled = (list(row) + ["", "", "普通", True])[:4]
        return ReplaceRule(
            find=str(find or ""),
            replace=str(replace or ""),
            mode=str(mode or "普通"),
            enabled=bool(enabled),
        )


@dataclass
class ReplacePreview:
    """替换预览：将替换 N 处 + 上下文样例 + 非法规则。"""

    total_matches: int = 0
    affected_segments: int = 0
    samples: list = field(default_factory=list)     # [{"seg":i,"before":..,"after":..,"context":..}]
    invalid_rules: list = field(default_factory=list)  # [str]

    def as_dict(self) -> dict:
        return {
            "total_matches": self.total_matches,
            "affected_segments": self.affected_segments,
            "samples": self.samples[:20],
            "invalid_rules": self.invalid_rules,
        }


@dataclass
class ReplaceResult:
    """替换执行结果。"""

    ok: bool = False
    mode: str = ""              # applied / undone / error
    message: str = ""
    matched: int = 0

    def as_dict(self) -> dict:
        return {"ok": self.ok, "mode": self.mode, "message": self.message, "matched": self.matched}
