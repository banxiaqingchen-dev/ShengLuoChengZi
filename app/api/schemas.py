"""API 层请求 / 响应模型（Pydantic v2）。

只定义前端需要稳定依赖的结构；内部字段较多的报告类（环境、硬件、模型）
直接透传 services 的 as_dict()，避免模型与业务结构双份维护。
"""

from __future__ import annotations

from typing import Literal, Optional

from pydantic import BaseModel, Field

__all__ = [
    "PathIn",
    "OptionsIn", "JobCreateIn", "JobCreateOut", "SnapshotOut",
    "RuleIn", "RulesIn", "PreviewOut", "ActionResult",
    "JobListItem", "TextOut", "RulesetIn", "RulesetOut",
    "FixIn", "HardwareApplyIn", "MigrateIn", "DownloadIn",
    "SettingsPatchIn", "EngineModelIn", "UpdateSkipIn",
]


# ── 媒体 ────────────────────────────────────────────────
class PathIn(BaseModel):
    """本地媒体路径入参（/api/media/inspect）。"""

    path: str


# ── 转写 ────────────────────────────────────────────────
class OptionsIn(BaseModel):
    language: str = "auto"
    translate: bool = False
    audio_stream_index: int = 0
    keep_audio: bool = False
    vad: bool = True
    initial_prompt: str = ""
    temperature: float = 0.0
    beam_size: int = -1
    model_id: str = ""
    # 千问专用：是否启用强制对齐（影响时间轴粒度与耗时）
    align: bool = True
    # 术语表行业归属：留空＝自动判定（目录映射 → 标题关键词 → general）
    domain: str = ""


class JobCreateIn(BaseModel):
    source_path: str
    options: OptionsIn = Field(default_factory=OptionsIn)
    kind: Literal["audio", "video"] = "audio"
    reuse_cache: bool = True


class SnapshotOut(BaseModel):
    """转写进度快照。键集合与 transcribe_service._to_dict 一一对应。"""

    job_id: Optional[str] = None
    status: str = "idle"
    percent: float = 0.0
    detail: str = ""
    elapsed: float = 0.0
    eta: float = 0.0
    error: Optional[str] = None
    terminal: bool = False
    active: bool = False
    has_result: bool = False
    formats: list[str] = Field(default_factory=list)
    duration: float = 0.0
    # 当前推理硬件：kind 为 cpu/gpu，cores 物理核、threads 逻辑线程
    kind: str = ""
    cores: int = 0
    threads: int = 0
    backend: str = ""
    # 结果来源标注（引擎 / 模型 / 硬件），与 txt 顶部那行同源
    source_note: str = ""
    # 该任务真正用的引擎与模型。以前 _to_dict 里算了这两个键，schema 没声明，
    # 出口被 Pydantic 静默丢掉，前端拿不到任务用的模型，没法判断失败是否
    # 源自「模型已不存在」。
    engine: str = ""
    model_id: str = ""
    # 该任务推理所用硬件（cpu / gpu），出口按界面语言重算来源标注用
    source_device: str = ""
    # 真实起止时间（Unix 时间戳，0 表示未开始 / 未结束），界面直接本地化展示
    started_at: float = 0.0
    finished_at: float = 0.0


class JobCreateOut(BaseModel):
    job_id: str
    cached: bool
    snapshot: SnapshotOut


# ── 替换 ────────────────────────────────────────────────
class RuleIn(BaseModel):
    find: str = ""
    replace: str = ""
    mode: Literal["普通", "正则", "全词", "大小写"] = "普通"
    enabled: bool = True
    note: str = ""


class RulesIn(BaseModel):
    rules: list[RuleIn] = Field(default_factory=list)


class PreviewOut(BaseModel):
    total_matches: int = 0
    affected_segments: int = 0
    samples: list[dict] = Field(default_factory=list)
    invalid_rules: list[str] = Field(default_factory=list)
    html: str = ""


class ActionResult(BaseModel):
    ok: bool = False
    mode: str = ""
    message: str = ""
    matched: int = 0
    # 应用/撤销后回传最新全文与预览 HTML，前端无需二次请求
    text: str = ""
    html: str = ""


class JobListItem(BaseModel):
    id: str
    filename: str
    status: str
    created_at: float = 0.0
    duration: float = 0.0
    formats: list[str] = Field(default_factory=list)
    # 任务列表徽标用：是否已有笔记 / 精校稿 / 面试素材
    has_note: bool = False
    has_polish: bool = False
    has_interview: bool = False


class TextOut(BaseModel):
    text: str = ""


class RulesetIn(BaseModel):
    name: str
    rules: list[RuleIn] = Field(default_factory=list)


class RulesetOut(BaseModel):
    ok: bool = False
    name: str = ""
    rules: list[RuleIn] = Field(default_factory=list)
    message: str = ""


# ── 术语变体自动归一 ────────────────────────────────────
class TermFixSurfaceOut(BaseModel):
    text: str = ""
    count: int = 0
    seg: int = -1


class TermFixGroupOut(BaseModel):
    key: str = ""
    #: merge（连写/分隔差异）/ brand（驼峰品牌写法）/ case（仅大小写）/ near（拼写近似）
    kind: str = ""
    canonical: str = ""
    total: int = 0
    confidence: float = 0.0
    changed: int = 0
    surfaces: list[TermFixSurfaceOut] = Field(default_factory=list)


class TermFixOut(BaseModel):
    ok: bool = True
    message: str = ""
    cached: bool = False
    tokens: int = 0
    chars: int = 0
    auto_kinds: list[str] = Field(default_factory=list)
    applied_kinds: list[str] = Field(default_factory=list)
    applied_stats: dict = Field(default_factory=dict)
    #: 从本文高频英文词自举的提示词，可直接填入下一次转写的「术语提示词」
    suggested_prompt: str = ""
    groups: list[TermFixGroupOut] = Field(default_factory=list)


class TermFixApplyIn(BaseModel):
    #: 要应用的类别，空则用配置里的默认类别（merge + brand）
    kinds: list[str] = Field(default_factory=list)
    #: 只应用指定的术语键（勾选单条时用），空则按类别全量
    keys: list[str] = Field(default_factory=list)
    #: 手动指定某组术语的正确写法（key -> 目标写法），优先级高于自动投票结果
    overrides: dict[str, str] = Field(default_factory=dict)
    dry_run: bool = False


class TermFixApplyOut(BaseModel):
    ok: bool = False
    mode: str = ""
    message: str = ""
    stats: dict = Field(default_factory=dict)
    samples: list[dict] = Field(default_factory=list)
    applied_kinds: list[str] = Field(default_factory=list)
    groups: list[TermFixGroupOut] = Field(default_factory=list)
    text: str = ""


# ── 术语词典固化（形态 + 音译）──────────────────────────
class GlossaryOut(BaseModel):
    ok: bool = True
    message: str = ""
    #: 本次转写已自动固化的明细（find / replace / count / tag）
    applied: list[dict] = Field(default_factory=list)
    applied_count: int = 0
    #: 仍可固化的处数（含 guard 级，需要用户点「固化」才改）
    pending_count: int = 0
    #: 其中按当前档位可直接固化的处数（其余需要 force_guard）
    auto_count: int = 0
    samples: list[dict] = Field(default_factory=list)
    entries: int = 0
    force_guard: bool = False
    custom: dict = Field(default_factory=dict)
    #: 词表自举出的术语提示词，可直接复制进下一次转写的「术语提示词」
    suggested_prompt: str = ""
    #: 提示词名额：已进几条 / 候选几条
    prompt_used: int = 0
    prompt_total: int = 0


class GlossaryApplyIn(BaseModel):
    #: 只固化指定的误识形态（样本里的 find），空则按配置档位全量
    keys: list[str] = Field(default_factory=list)
    #: 连 guard 级（reg / pass 这类无上下文证据的短词）一起改
    force_guard: bool = False
    dry_run: bool = False


class GlossaryApplyOut(BaseModel):
    ok: bool = False
    mode: str = ""
    message: str = ""
    stats: dict = Field(default_factory=dict)
    samples: list[dict] = Field(default_factory=list)
    detail: list[dict] = Field(default_factory=list)
    text: str = ""


class GlossaryEntryIn(BaseModel):
    """新增 / 更新词条入参（落到 config/glossary/user.json）。"""

    canonical: str
    variants: list[str] = Field(default_factory=list)
    tier: Literal["auto", "guard"] = "auto"
    contexts: list[str] = Field(default_factory=list)
    tag: str = "custom"
    prompt: bool = True
    # 行业归属：缺省 general（所有任务都参与）
    domain: str = "general"


class GlossaryEntryResult(BaseModel):
    ok: bool = True
    #: 是否覆盖了同名旧条目
    updated: bool = False
    removed: bool = False
    canonical: str = ""
    tier: str = ""
    variants: list[str] = Field(default_factory=list)
    file: str = ""
    total: int = 0
    reason: str = ""
    # 行业表与撤销结果：撤销是自动写回的前置动作，返回体要能看清降到哪一级
    domain: str = ""
    revoked: bool = False
    dropped: bool = False
    neg: int = 0
    disabled: bool = False


# ── 英文原形校准（精校附带清单）────────────────────────
class LatinPickIn(BaseModel):
    """一条勾选的校准项：只带怎么写与改成什么，kind 由后端按 find 回查候选表。"""

    find: str = ""
    replace: str = ""


class LatinFixCandidateOut(BaseModel):
    find: str = ""
    replace: str = ""
    kind: str = "tech"
    #: 本地统计的出现次数，不采信模型自报
    count: int = 0
    #: 真实上下文片段，用来判断是不是人名地名
    contexts: list[str] = Field(default_factory=list)


class LatinFixOut(BaseModel):
    ok: bool = True
    #: 有精校稿才为 true；false 时界面提示先跑精校
    ready: bool = False
    message: str = ""
    candidates: list[LatinFixCandidateOut] = Field(default_factory=list)
    applied: list[dict] = Field(default_factory=list)
    applied_count: int = 0
    #: 存在校准备份 = 可撤销精校版
    undoable: bool = False
    source: str = ""
    model: str = ""
    level: str = ""
    created_at: float = 0.0
    chars: int = 0


class LatinFixApplyIn(BaseModel):
    picks: list[LatinPickIn] = Field(default_factory=list)
    #: 同时写进词表，下次转写就能直接识别
    also_glossary: bool = False
    #: 同时改原转写。默认关：这一步写即生效、不能撤销，由用户每次主动选
    also_original: bool = False


class LatinFixApplyOut(BaseModel):
    ok: bool = False
    mode: str = ""
    message: str = ""
    count: int = 0
    segments: int = 0
    picks: list[dict] = Field(default_factory=list)
    #: 原文回写结果：ok / count / segments / warning
    original: dict = Field(default_factory=dict)
    glossary: list[dict] = Field(default_factory=list)
    candidates: list[LatinFixCandidateOut] = Field(default_factory=list)
    applied_count: int = 0
    undoable: bool = False


class FixIn(BaseModel):
    action: str
    port: Optional[int] = None


class HardwareApplyIn(BaseModel):
    backend: str = "auto"


class MigrateIn(BaseModel):
    source_dir: str
    dest_dir: str = ""
    mode: Literal["move", "copy", "register"] = "move"


class DownloadIn(BaseModel):
    key: str


class SettingsPatchIn(BaseModel):
    """点路径补丁，如 {"models.default_model": "ggml-base.bin"}。

    走 ConfigStore.set() 逐个写，避免 update() 不解析点号导致的扁平键缺陷。
    """

    patch: dict = Field(default_factory=dict)


class EngineModelIn(BaseModel):
    model: Optional[str] = None


# ── F11 Key 笔记 ────────────────────────────────────────────
class NoteChunkOut(BaseModel):
    index: int = 0
    total: int = 0
    start_pid: str = ""
    end_pid: str = ""
    chars: int = 0


class NotePromptsOut(BaseModel):
    """素材弹窗的提示词区：只给就绪状态与可调参数，不返回正文。"""

    ready: bool = True
    dir: str = ""
    items: list[dict] = Field(default_factory=list)
    params: dict = Field(default_factory=dict)


class PromptParamsIn(BaseModel):
    """改某条链路的生成参数。section 取 note / polish / interview。"""

    section: str
    values: dict = Field(default_factory=dict)


class PromptParamsOut(BaseModel):
    ok: bool = True
    sections: list[dict] = Field(default_factory=list)


class NoteMaterialOut(BaseModel):
    ok: bool = False
    job_id: str = ""
    # 取材来源：original=转写原文，polished=精校文本
    source: str = "original"
    topic: str = ""
    duration: float = 0.0
    duration_text: str = ""
    segments: int = 0
    chars: int = 0
    chunk_count: int = 0
    chunks: list[NoteChunkOut] = Field(default_factory=list)
    material: str = ""
    export_text: str = ""
    prompts: NotePromptsOut = Field(default_factory=NotePromptsOut)


class NoteGenerateIn(BaseModel):
    """生成参数。三项都可省略，省略时取 config/llm.json 与 settings.json 的值。"""

    base_url: Optional[str] = None
    model: Optional[str] = None
    api_key: Optional[str] = None
    stream: bool = False
    timeout: Optional[float] = None
    max_retries: Optional[int] = None
    # 取材来源：original=转写原文（默认），polished=精校文本
    source: str = "original"


class NoteStartOut(BaseModel):
    ok: bool = False
    started: bool = False
    job_id: str = ""
    # 串行队列：queued 为真表示前面还有任务在跑，position 是排队位置（1 为下一个）
    queued: bool = False
    position: int = 0


class NoteTaskOut(BaseModel):
    """单个任务的轻量状态（批量轮询用，不带正文）。"""

    job_id: str = ""
    status: str = "idle"
    percent: float = 0.0
    step: str = ""
    error: str = ""
    exists: bool = False
    path: str = ""
    docx: str = ""
    chars: int = 0
    created_at: float = 0.0
    position: int = 0


class NoteTasksOut(BaseModel):
    ok: bool = False
    tasks: list[NoteTaskOut] = Field(default_factory=list)


class NoteDeleteOut(BaseModel):
    """删除结果：removed 是被真正删掉的绝对路径清单。

    删掉最近一版后若有历史版本，会把上一版提回原位并写进 restored；
    has_more 说明界面接下来该显示上一版，不必回到空白提示。
    """

    ok: bool = False
    job_id: str = ""
    count: int = 0
    removed: list[str] = Field(default_factory=list)
    restored: str = ""
    has_more: bool = False
    left: int = 0


class NoteResultOut(BaseModel):
    """结果 + 进度合一的响应：status 为 idle / running / done / error。

    `html` 是按 Word 版式渲染的预览片段（标题层级/列表/加粗已落到标签上，
    无 Markdown 标记符），`docx` 是同时落盘的 DOCX 绝对路径。
    """

    exists: bool = False
    path: str = ""
    docx: str = ""
    markdown: str = ""
    html: str = ""
    chars: int = 0
    created_at: float = 0.0
    dir: str = ""
    dir_rel: str = ""
    dir_name: str = ""
    count: int = 0
    status: str = "idle"
    percent: float = 0.0
    step: str = ""
    error: str = ""


class NotePromptFileOut(BaseModel):
    key: str = ""
    name: str = ""
    exists: bool = False
    bytes: int = 0


class NotePromptReportOut(BaseModel):
    dir: str = ""
    ready: bool = False
    items: list[NotePromptFileOut] = Field(default_factory=list)


class NoteConfigOut(BaseModel):
    base_url: str = ""
    model: str = ""
    api_key_configured: bool = False
    api_key_masked: str = ""
    timeout: float = 0.0
    prompts: NotePromptReportOut = Field(default_factory=NotePromptReportOut)


class NoteConfigIn(BaseModel):
    base_url: Optional[str] = None
    model: Optional[str] = None
    api_key: Optional[str] = None
    clear_key: bool = False


# ── 文本精校（阶段 3）──────────────────────────────────────
class PolishStartIn(BaseModel):
    """精校参数。level 取 light / standard / strong，非法值回落到 standard。

    dry_run 只跑前 3 片看效果，不落盘；model 相关的几项省略时复用 Key 笔记的配置。
    """

    level: str = "standard"
    dry_run: bool = False
    base_url: Optional[str] = None
    model: Optional[str] = None
    api_key: Optional[str] = None
    timeout: Optional[float] = None
    max_retries: Optional[int] = None


class PolishStartOut(BaseModel):
    ok: bool = False
    started: bool = False
    job_id: str = ""
    dry_run: bool = False
    queued: bool = False
    position: int = 0


class PolishCancelOut(BaseModel):
    ok: bool = False
    canceled: bool = False


class PolishFileOut(BaseModel):
    kind: str = ""
    name: str = ""
    path: str = ""


class PolishRowOut(BaseModel):
    """对照行：before 为原文，after 为精校后，fallback 表示这段回退了原文。"""

    pid: int = 0
    before: str = ""
    after: str = ""
    changed: bool = False
    fallback: bool = False
    diffs: list[dict] = Field(default_factory=list)


class PolishResultOut(BaseModel):
    """进度与结果合一：status 取 idle / queued / running / done / error。"""

    ok: bool = False
    job_id: str = ""
    status: str = "idle"
    percent: float = 0.0
    step: str = ""
    error: str = ""
    exists: bool = False
    level: str = ""
    level_label: str = ""
    dry_run: bool = False
    chars_before: int = 0
    chars_after: int = 0
    fallback: int = 0
    changed: int = 0
    suspicious: int = 0
    removed: int = 0
    removed_words: dict = Field(default_factory=dict)
    chunks: int = 0
    elapsed: float = 0.0
    model: str = ""
    files: list[PolishFileOut] = Field(default_factory=list)
    dir: str = ""
    rows: list[PolishRowOut] = Field(default_factory=list)
    rows_total: int = 0
    segments_total: int = 0
    started_at: float = 0.0
    finished_at: float = 0.0


class PolishRowsOut(BaseModel):
    ok: bool = False
    job_id: str = ""
    offset: int = 0
    total: int = 0
    rows: list[PolishRowOut] = Field(default_factory=list)


class PolishReportOut(BaseModel):
    """精校报告：删词统计、字数对比、回退段与可疑段、耗时与模型。

    ok=false 表示该任务还没跑过精校，message 里给原因。
    """

    ok: bool = False
    job_id: str = ""
    message: str = ""
    level: str = ""
    level_label: str = ""
    model: str = ""
    segments: int = 0
    chars_before: int = 0
    chars_after: int = 0
    ratio: float = 0.0
    removed_total: int = 0
    removed_words: dict = Field(default_factory=dict)
    fallback_count: int = 0
    changed_count: int = 0
    fallback: list[dict] = Field(default_factory=list)
    suspicious_count: int = 0
    suspicious: list[dict] = Field(default_factory=list)
    elapsed: float = 0.0
    finished_at: float = 0.0


class PolishTaskOut(BaseModel):
    """单个任务的轻量状态（批量轮询用，不带正文）。"""

    job_id: str = ""
    status: str = "idle"
    percent: float = 0.0
    step: str = ""
    error: str = ""
    exists: bool = False
    level: str = ""
    dry_run: bool = False
    chars_before: int = 0
    chars_after: int = 0
    fallback: int = 0
    elapsed: float = 0.0
    position: int = 0


class PolishTasksOut(BaseModel):
    ok: bool = False
    tasks: list[PolishTaskOut] = Field(default_factory=list)


class PolishDeleteOut(BaseModel):
    ok: bool = False
    job_id: str = ""
    count: int = 0
    removed: list[str] = Field(default_factory=list)


# ── 面试素材（3.6.0 阶段 4）─────────────────────────────
class InterviewConfigOut(BaseModel):
    """面试提炼的模型配置：默认继承 Key 笔记的地址与 Key，只允许单独改模型名。"""

    base_url: str = ""
    model: str = ""
    api_key_configured: bool = False
    api_key_masked: str = ""
    timeout: float = 300.0
    max_retries: int = 2
    inherited: bool = True
    shared_model: str = ""
    path: str = ""


class InterviewConfigIn(BaseModel):
    base_url: Optional[str] = None
    model: Optional[str] = None
    api_key: Optional[str] = None
    clear_key: bool = False
    timeout: Optional[float] = None
    max_retries: Optional[int] = None


class InterviewKeywordsOut(BaseModel):
    """关键词表：core 命中即算，related 默认启用，noise 需与核心词同窗口。"""

    core: list[str] = Field(default_factory=list)
    related: list[str] = Field(default_factory=list)
    noise: list[str] = Field(default_factory=list)
    enable_related: bool = True
    before: int = 5
    after: int = 5
    path: str = ""


class InterviewKeywordsIn(BaseModel):
    core: Optional[list[str]] = None
    related: Optional[list[str]] = None
    noise: Optional[list[str]] = None
    enable_related: Optional[bool] = None
    before: Optional[int] = None
    after: Optional[int] = None


class InterviewScanIn(BaseModel):
    source: str = "original"
    before: Optional[int] = None
    after: Optional[int] = None
    extra_keywords: list[str] = Field(default_factory=list)
    force_full: bool = False
    enable_related: Optional[bool] = None


class InterviewHitOut(BaseModel):
    pid: int = 0
    index: int = 0
    start: float = 0.0
    end: float = 0.0
    time: str = ""
    keyword: str = ""
    surface: str = ""
    group: str = ""
    variant: bool = False
    context: str = ""


class InterviewWindowOut(BaseModel):
    index: int = 0
    pid_start: int = 0
    pid_end: int = 0
    pids: list[int] = Field(default_factory=list)
    keywords: list[str] = Field(default_factory=list)
    chars: int = 0
    start: float = 0.0
    time: str = ""
    end: float = 0.0
    hits: list[dict] = Field(default_factory=list)
    segments: list[dict] = Field(default_factory=list)


class InterviewHitsOut(BaseModel):
    """命中预览：不调模型，零命中时 windows 为空，前端据此隐藏「提炼素材」。"""

    ok: bool = False
    job_id: str = ""
    hits: list[InterviewHitOut] = Field(default_factory=list)
    windows: list[InterviewWindowOut] = Field(default_factory=list)
    stats: dict = Field(default_factory=dict)


class InterviewStartIn(BaseModel):
    source: str = "original"
    before: Optional[int] = None
    after: Optional[int] = None
    extra_keywords: list[str] = Field(default_factory=list)
    force_full: bool = False
    enable_related: Optional[bool] = None
    base_url: Optional[str] = None
    model: Optional[str] = None
    api_key: Optional[str] = None
    timeout: Optional[float] = None
    max_retries: Optional[int] = None


class InterviewStartOut(BaseModel):
    ok: bool = False
    started: bool = False
    job_id: str = ""
    queued: bool = False
    position: int = 0
    hit_count: int = 0
    window_count: int = 0
    coverage: float = 0.0
    chars: int = 0
    batches: int = 0


class InterviewCancelOut(BaseModel):
    ok: bool = False
    canceled: bool = False


class InterviewFileOut(BaseModel):
    kind: str = ""
    name: str = ""
    path: str = ""


class InterviewResultOut(BaseModel):
    ok: bool = False
    job_id: str = ""
    status: str = "idle"
    percent: float = 0.0
    step: str = ""
    error: str = ""
    exists: bool = False
    source: str = "original"
    hit_count: int = 0
    window_count: int = 0
    coverage: float = 0.0
    chars: int = 0
    tips: int = 0
    materials: int = 0
    questions: int = 0
    terms: int = 0
    rejected: int = 0
    elapsed: float = 0.0
    model: str = ""
    files: list[InterviewFileOut] = Field(default_factory=list)
    dir: str = ""
    dir_rel: str = ""
    dir_name: str = ""
    count: int = 0
    result: dict = Field(default_factory=dict)
    windows: list[dict] = Field(default_factory=list)
    stats: dict = Field(default_factory=dict)
    started_at: float = 0.0
    finished_at: float = 0.0


class InterviewLibraryEntryOut(BaseModel):
    kind: str = ""
    topic: str = ""
    title: str = ""
    detail: str = ""
    quotes: list[str] = Field(default_factory=list)
    count: int = 1
    sources: list[dict] = Field(default_factory=list)
    created_at: float = 0.0
    updated_at: float = 0.0


class InterviewLibraryOut(BaseModel):
    ok: bool = False
    entries: list[InterviewLibraryEntryOut] = Field(default_factory=list)
    stats: dict = Field(default_factory=dict)
    files: list[InterviewFileOut] = Field(default_factory=list)
    dir: str = ""


class InterviewLibraryRebuildOut(BaseModel):
    ok: bool = False
    jobs: int = 0
    total: int = 0


class InterviewLibraryMergeOut(BaseModel):
    ok: bool = False
    job_id: str = ""
    added: int = 0


class InterviewDeleteOut(BaseModel):
    """删除结果：只删最近一份，restored 是回落到的上一份路径。

    left 是删完后还剩下的份数，0 表示这个媒体已经没有面试材料了。
    """

    ok: bool = False
    job_id: str = ""
    count: int = 0
    removed: list[str] = Field(default_factory=list)
    restored: str = ""
    has_more: bool = False
    left: int = 0


# ── 程序更新 ────────────────────────────────────────────
class UpdateSkipIn(BaseModel):
    """记录「取消更新」的版本号：同一版本下次启动不再弹窗。"""

    version: str = ""
