"""HTTP 接口层（FastAPI）。

职责：把 services 层的动词方法暴露为 REST + SSE，前端（Vue）只与本层通信。

分层红线：
- 本层可以 import services / core 的数据类型，禁止 import gradio（Gradio 已移除）。
- 本层不做业务计算，只做「参数校验 → 调 service → 序列化」。
- services 层的 dataclass 未实现 JSON 序列化，本层负责 as_dict() / to_dict() 转换。
"""

from __future__ import annotations

__all__ = ["create_app"]
