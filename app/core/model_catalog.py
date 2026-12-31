"""已知模型目录（core 层，纯数据、无副作用）。

供 F2 展示「可用模型」与驱动下载/更新检查。每项携带仓库 id 与文件名，
下载器据此拼出远端 URL（各镜像源前缀见 services/model_service._mirror_hosts）。

★ 多引擎支持：条目带 engine 字段。
  - whisper ：ggml-*.bin，由 whisper-server.exe 加载（Vulkan/CPU）
  - crispasr：*.gguf，由进程内 crispasr 库加载（Vulkan/CPU），如千问 Qwen3-ASR
  两者权重格式互不兼容。CrispASR 的 GGUF 是单文件，不需要额外 mmproj。
"""

from __future__ import annotations

from dataclasses import dataclass

__all__ = ["CatalogEntry", "CATALOG", "catalog_by_filename", "catalog_by_key", "ENGINES"]

# whisper.cpp 权重默认仓库（经典 canonical，HF 上真实存在）；VAD 走独立仓库
_WHISPER_REPO = "ggerganov/whisper.cpp"
_VAD_REPO = "ggml-org/whisper-vad"
# Qwen3-ASR 的 CrispASR 版 GGUF（cstr 仓库，与 crispasr 的 registry 一致）
_QWEN_ASR_17B_REPO = "cstr/qwen3-asr-1.7b-GGUF"
_QWEN_ASR_06B_REPO = "cstr/qwen3-asr-0.6b-GGUF"
# 强制对齐模型：给千问转写补 80ms 精度的字级时间轴（字幕用）
_QWEN_ALIGNER_REPO = "cstr/qwen3-forced-aligner-0.6b-gguf"

# 引擎标识
ENGINES = {
    "whisper": "whisper.cpp",
    "crispasr": "CrispASR",
}


@dataclass(frozen=True)
class CatalogEntry:
    key: str                 # 稳定标识，UI/下载任务引用
    filename: str            # 远端与本地文件名一致
    repo: str                # HF 仓库 id
    quantization: str        # 量化描述
    use: str                 # 用途标签
    approx_mb: int           # 预估大小（MB），仅展示用；精确值取远端 Content-Length
    recommend: bool = False  # 是否推荐（驱动「检出未安装推荐模型」）
    vad: bool = False        # 是否 VAD 模型
    engine: str = "whisper"  # whisper | crispasr
    sidecars: tuple = ()     # 必须一起下载的附属文件（CrispASR 的 GGUF 无需，保留字段备用）
    sidecar_mb: int = 0      # 附属文件合计大小（MB）
    languages: str = ""      # 语言能力简述，供 UI 展示
    note: str = ""           # 使用提示（如时间轴能力）
    bundled: bool = False    # 必备项：不在模型管理页展示、无需用户下载，
                             # 首次启动自动补齐，打包时随安装包内置（如 VAD）
    aligner: bool = False    # 对齐模型：只补时间轴，不能当作转写模型使用

    def resolve_url(self, base: str) -> str:
        """base 为镜像源 host，如 https://hf-mirror.com。"""
        return f"{base.rstrip('/')}/{self.repo}/resolve/main/{self.filename}"

    def resolve_sidecar_url(self, base: str, name: str) -> str:
        return f"{base.rstrip('/')}/{self.repo}/resolve/main/{name}"

    def all_filenames(self) -> tuple:
        """主文件 + 附属文件的完整清单（下载与存在性检查都用它）。"""
        return (self.filename, *self.sidecars)

    def total_mb(self) -> int:
        return int(self.approx_mb) + int(self.sidecar_mb)

    def as_dict(self) -> dict:
        return {
            "key": self.key,
            "filename": self.filename,
            "repo": self.repo,
            "quantization": self.quantization,
            "use": self.use,
            "approx_mb": self.approx_mb,
            "recommend": self.recommend,
            "vad": self.vad,
            "engine": self.engine,
            "engine_label": ENGINES.get(self.engine, self.engine),
            "sidecars": list(self.sidecars),
            "sidecar_mb": self.sidecar_mb,
            "total_mb": self.total_mb(),
            "languages": self.languages,
            "note": self.note,
            "bundled": self.bundled,
            "aligner": self.aligner,
        }


CATALOG: list[CatalogEntry] = [
    CatalogEntry(
        key="large-v3-turbo-q8_0", filename="ggml-large-v3-turbo-q8_0.bin",
        repo=_WHISPER_REPO, quantization="Q8_0", use="高精度·推荐",
        approx_mb=870, recommend=True, languages="99 种语言",
    ),
    CatalogEntry(
        key="large-v3-turbo", filename="ggml-large-v3-turbo.bin",
        repo=_WHISPER_REPO, quantization="F16", use="高精度·通用",
        approx_mb=1620, recommend=True, languages="99 种语言",
    ),
    CatalogEntry(
        key="large-v3", filename="ggml-large-v3.bin",
        repo=_WHISPER_REPO, quantization="F16", use="最高精度·慢",
        approx_mb=3090, languages="99 种语言",
    ),
    CatalogEntry(
        key="medium", filename="ggml-medium.bin",
        repo=_WHISPER_REPO, quantization="F16", use="平衡·通用",
        approx_mb=1540, languages="99 种语言",
    ),
    CatalogEntry(
        key="small", filename="ggml-small.bin",
        repo=_WHISPER_REPO, quantization="F16", use="轻量·实时",
        approx_mb=466, recommend=True, languages="99 种语言",
    ),
    CatalogEntry(
        key="base", filename="ggml-base.bin",
        repo=_WHISPER_REPO, quantization="F16", use="快速·通用",
        approx_mb=142, languages="99 种语言",
    ),
    # ── 千问 Qwen3-ASR（CrispASR 引擎，单文件 GGUF，自带 CTC 时间轴）──
    CatalogEntry(
        key="qwen3-asr-1.7b-q8", filename="qwen3-asr-1.7b-q8_0.gguf",
        repo=_QWEN_ASR_17B_REPO, quantization="Q8_0", use="千问3·中文强·准",
        approx_mb=2500, engine="crispasr",
        languages="30 语言 + 22 种中文方言",
        note="自带分段与词级时间轴，字幕可用；配合字幕对齐模型可获得 80ms 精度的字级时间轴",
    ),
    CatalogEntry(
        key="qwen3-asr-1.7b-q4k", filename="qwen3-asr-1.7b-q4_k.gguf",
        repo=_QWEN_ASR_17B_REPO, quantization="Q4_K", use="千问3·体积优先",
        approx_mb=1300, engine="crispasr",
        languages="30 语言 + 22 种中文方言",
        note="自带分段与词级时间轴，字幕可用；配合字幕对齐模型可获得 80ms 精度的字级时间轴",
    ),
    CatalogEntry(
        key="qwen3-asr-0.6b-q4k", filename="qwen3-asr-0.6b-q4_k.gguf",
        repo=_QWEN_ASR_06B_REPO, quantization="Q4_K", use="千问3·轻量快速",
        approx_mb=500, engine="crispasr", recommend=False,
        languages="30 语言 + 22 种中文方言",
        note="体积最小，适合短音频与低配机器；配合字幕对齐模型可获得 80ms 精度的字级时间轴",
    ),
    CatalogEntry(
        key="qwen3-aligner-0.6b-q8", filename="qwen3-forced-aligner-0.6b-q8_0.gguf",
        repo=_QWEN_ALIGNER_REPO, quantization="Q8_0", use="字幕时间轴对齐",
        approx_mb=940, engine="crispasr",
        languages="中·英·粤·法·德·意·日·韩·葡·俄·西",
        note="配合千问其它模型一起使用可转写产出 80ms 精度的字级时间轴，"
             "srt/vtt 字幕依赖它，你必须下载本模型",
        aligner=True,
    ),
    CatalogEntry(
        key="silero-vad", filename="ggml-silero-v5.1.2.bin",
        repo=_VAD_REPO, quantization="F32", use="语音活动检测(VAD)",
        approx_mb=1, recommend=True, vad=True, languages="不适用",
        bundled=True,   # 必备：静音切分依赖它，自动下载并随安装包内置
    ),
]


def catalog_by_filename(filename: str) -> CatalogEntry | None:
    for e in CATALOG:
        if e.filename == filename:
            return e
    return None


def catalog_by_key(key: str) -> CatalogEntry | None:
    for e in CATALOG:
        if e.key == key:
            return e
    return None
