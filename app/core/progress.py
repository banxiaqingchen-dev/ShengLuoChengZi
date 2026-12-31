"""推理进度与 ETA 估算（纯函数）。core 层：禁止 import gradio。

进度与「预计剩余时间」用的是同一个总时长估算，所以这里的系数直接决定
用户看到的 ETA 准不准。

经验教训（2026-11-04）：
1. 不同引擎速度差一个数量级，必须分开估算。千问 Qwen3-ASR 是逐 token 自回归，
   实测 RTF 约 0.66；whisper 的速度取决于模型档位。
2. 估算值可能在任务进行中才变准。此时必须允许按新估算重算并回退，否则早期
   算出的虚高值会被「只增不减」永久锁死，出现 154 分钟音频卡在 92% 的现象。

2026-12-20 修正（ETA 严重失真）：
旧版把 whisper 的 RTF 写成 0.5，标注为「0.15~0.3，偏保守」。实测 large-v3-turbo
在 Radeon 780M 上处理 9301 秒（2 小时 35 分）音频，端到端只用 483.6 秒，RTF 约
0.052 —— 旧常量把 ETA 放大了近 10 倍，界面显示「预计剩 01:16:24」，实际 8 分钟
就跑完了。现在：
- 常量按实测校准到 0.055（略保守，留约 6% 余量）；
- 更准的来源是 app.infra.rtf_stats 里每次任务的实测中位数，调用方通过
  est_total_from_duration(..., rtf=实测值) 传进来，换模型换机器自动跟上；
- 进度曲线由「渐近式」改为「按估算线性」，与线性 ETA 保持同一口径，
  避免出现「ETA 归零了进度条还在 70%」的错位。
"""
import math

BAR_BASE = 8.0
BAR_CEIL = 92.0
# 收尾补跑段（对齐失败块二分重跑、ASR 失败片主进程补跑）的进度上限。
# 主片跑完时进度顶在 BAR_CEIL，补跑期间按块数往 BAR_TAIL 爬，解析阶段
# 从 _PARSE_AT=94 起步，所以这里必须略低于 94，否则两段会打架。
BAR_TAIL = 93.5

# whisper 端到端 RTF 默认值（含模型加载与强制对齐开销）。
# 2026-12-20 实测 0.052（9301 秒音频 483.6 秒跑完），取 0.055 留一点余量。
# 这只是一次性的兜底：跑过一次之后由 rtf_stats 的实测中位数接管。
RTF_WHISPER = 0.055
# 千问实测 RTF 约 0.66（6 分钟音频 239 秒）。取 0.8 留 20% 余量：
# 用 1.8 这类过度保守值会让进度长期偏低、结尾从 45% 猛跳到 100%，观感更差。
RTF_QWEN = 0.8
# 分模型 RTF 兜底表（2026-12-26 本机实测校准）。
# 单一常量 RTF_WHISPER 是按 large-v3-turbo 校准的（9301 秒音频 483 秒），
# 但 ggml-large-v3 在 Vulkan 上慢一个量级：11121 秒音频端到端 2596 秒
# （扣掉解码/重叠/收尾，纯推理约 0.22~0.24），是 turbo 的 4 倍多。
# 用 turbo 的常量去算 V3，估总时长只剩真实值的 1/4，ETA 从第一秒起就是假的。
# 只给有实测的档位写数值，其余模型继续走 RTF_WHISPER，不凭猜测加条目。
RTF_WHISPER_LARGE_V3 = 0.24
_MODEL_RTF_RULES = (
    ("large-v3-turbo", RTF_WHISPER),
    ("large-v3", RTF_WHISPER_LARGE_V3),
    ("large_v3", RTF_WHISPER_LARGE_V3),
)


def rtf_default_for(engine: str, model: str = None) -> float:
    """按引擎+模型名取兜底 RTF。命中不了就回落到引擎级常量。"""
    if engine == "crispasr":
        return RTF_QWEN
    name = str(model or "").strip().lower()
    if name:
        # turbo 必须先判：它是 large-v3 的子串，顺序反了会被判成慢速档
        for key, val in _MODEL_RTF_RULES:
            if key in name:
                return val
    return RTF_WHISPER


def est_total_from_duration(duration: float, engine: str = "whisper",
                            rtf: float = None, model: str = None) -> float:
    """音频时长 → 推理时长估算。

    duration : 音频/视频时长（秒）
    engine   : whisper | crispasr，决定缺省 RTF
    rtf      : 实测 RTF（秒/音频秒）。传了就用它，否则按引擎+模型取常量。
               非正数或超出合理区间视为无效，退回常量。
    model    : 模型 id/文件名，用于分档兜底（large-v3 与 turbo 差 4 倍）。
    最小 8 秒，避免极短音频估算失真。
    """
    if rtf is not None:
        try:
            rtf = float(rtf)
        except (TypeError, ValueError):
            rtf = None
        if rtf is not None and not (0.002 <= rtf <= 10.0):
            rtf = None
    if rtf is None:
        rtf = rtf_default_for(engine, model)
    return max(duration * rtf, 8.0)


def inference_progress(effective: float, est_total: float, prev_prog: float = 0.0,
                       allow_reset: bool = False) -> float:
    """推理阶段的进度（0~100），与 ETA 同口径的线性映射。

    effective   : 已推理有效秒数（只计推理段）
    est_total   : 估算总时长（见 est_total_from_duration）
    prev_prog   : 上一帧进度，用于保底增量
    allow_reset : 为 True 时忽略 prev_prog 直接按曲线取值，允许进度回退。
                  调用方在「估算值明显变化」时置 True，让进度回到真实水平。

    为什么要线性：估算来自实测 RTF 后已经足够准，线性映射能让「进度条走完」
    与「预计剩时间归零」发生在同一时刻。旧的渐近曲线在估算准确时反而拖后腿
    —— 任务真跑完的那一刻进度条才走到七成，然后直接跳到 100%。
    估算偏短（真实比预估慢）时线性会先贴到上限，此时靠保底增量继续缓爬，
    与旧行为的收尾表现一致。
    """
    total = max(est_total, 1e-6)
    ratio = max(effective, 0.0) / total
    # 留 2% 给收尾：满打满算也只到 BAR_CEIL 的 98%，剩余由完成态直接置 100
    pct = BAR_BASE + (BAR_CEIL - BAR_BASE) * min(ratio, 1.0) * 0.98
    if ratio > 1.0:
        # 超出估算：按超出倍数渐近逼近上限，避免无限增长
        over = ratio - 1.0
        pct = BAR_BASE + (BAR_CEIL - BAR_BASE) * (0.98 + 0.02 * (1.0 - math.exp(-over)))
    if allow_reset:
        return min(pct, BAR_CEIL - 0.1)
    # 保底增量：每次 tick 至少前进 0.03%，数值层面不会看起来"停住"。
    pct = max(pct, min(prev_prog + 0.03, BAR_CEIL - 0.1))
    return pct
