"""声落成字应用包。

四层结构：core（纯数据与计算）/ infra（外部世界）/ services（用例编排）
/ api（HTTP 接口）。ui 层为旧 Gradio 实现，迁移完成后移除。
"""

from __future__ import annotations

from app.__version__ import __version__

__all__ = ["__version__"]
