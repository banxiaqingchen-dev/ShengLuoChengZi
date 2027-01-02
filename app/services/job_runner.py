"""单个转写任务的执行编排（services 层）。

职责：把 infra 的三块能力（ffmpeg_runner / whisper_client / job_store）
按状态机串起来，全程只写 Job，不碰任何 UI 概念。

★ 分层铁律：本文件禁止 import gradio，禁止出现 emoji 文案。
  阶段用 JobStatus 枚举表达，补充信息写 Progress.detail（纯文本），
  emoji / 措辞一律由 ui 层的文案表决定 —— 改文案不该动业务代码。

★ 进度分配（与旧 _transcribe_worker 保持一致，避免用户感知变化）：
    0% →  1%   探测媒体
    1% →  8%   ffmpeg 转 16k 单声道 wav（按 ffmpeg -progress 真实推进）
    8% → ~92%  上传 + GPU 推理（POST 阻塞，由 service 侧渐近曲线推进）
   94%         解析 verbose_json
   97%         一次性生成全部格式
  100%         完成

★ 致命坑（勿回退）：必须在阻塞的 POST **之前**就把状态切到 INFERRING 并
  记录 started_at，否则整个推理期进度条不动（旧版卡 10% 的根因）。
"""

from __future__ import annotations

import logging
import os
import time
from typing import Optional

from app.core import formats as fmt
from app.core import timeline
from app.core import zhsimplify as zhs
from app.core.models import Job, JobStatus, Segment
from app.i18n import get_lang, reset_lang, set_lang, t
from app.infra import ffmpeg_runner as ff
from app.infra import paths
from app.infra.config_store import get_config
from app.infra.job_store import JobStore
from app.infra.whisper_client import (
    EngineError, EngineTimeout, EngineUnavailable, WhisperClient, batch_client,
)

__all__ = ["JobRunner", "CancelledError"]

_log = logging.getLogger(__name__)

# 转码阶段占用的进度区间
_DECODE_FROM, _DECODE_TO = 1.0, 8.0
_INFER_FROM, _INFER_TO = 8.0, 92.0  # 8% → ~92% 上传 + GPU 推理（POST 阻塞段）
_PARSE_AT, _BUILD_AT, _DONE_AT = 94.0, 97.0, 100.0

# GPU 初始化失败的引擎日志特征：whisper.cpp 抢不到 GPU 时会打这一句并转 CPU 档
_GPU_FALLBACK_MARK = "no GPU found"
# 单个任务里最多为抢回 GPU 重启几次引擎，避免 GPU 真不可用时每片都重启拖死
_RECLAIM_MAX = 2

#: whisper 通道是否把术语表注入 initial_prompt。2027-01-01 起关闭。
#: 理由：whisper 的 prompt 是「接着写」的正文前文，224 token 装不下全量术语，
#: 塞进去既挤掉真实上下文，又会把术语表原文念进分段。术语纠错改由词表正文
#: 固化（_glossary_pass）与 termfix 自投票承担，两者都不依赖这条注入。
#: qwen3 不受影响，它走 set_hotwords 的 system turn 偏置，见 _glossary_hotwords。
#: 要恢复注入把这里改回 True。
GLOSSARY_PROMPT_INJECT = False


class CancelledError(Exception):
    """任务被用户取消（内部控制流，不作为错误上报）。"""


def _same_path(a, b) -> bool:
    """Windows 下路径比较：忽略盘符大小写与分隔符差异。"""
    try:
        return (os.path.normcase(os.path.abspath(str(a)))
                == os.path.normcase(os.path.abspath(str(b))))
    except Exception:  # noqa: BLE001
        return str(a) == str(b)


class JobRunner:
    """执行一个 Job 直到终态。实例无状态，可被多线程复用。"""

    def __init__(self, store: JobStore, client: Optional[WhisperClient] = None) -> None:
        self._store = store
        self._client = client or batch_client()

    # ── 对外唯一入口 ────────────────────────────────────
    def run(self, job_id: str, lang: Optional[str] = None) -> None:
        """阻塞执行（调用方负责放进后台线程）。任何异常都转成 Job 的终态。

        lang 由创建任务的请求线程传入：detail 文案走 t()，而 t() 读的是
        ContextVar，请求线程的上下文不会自动带进后台线程，这里显式接管，
        否则英文界面下进度里会混进简体中文。
        """
        token = set_lang(lang or get_lang())
        try:
            self._run(job_id)
        finally:
            reset_lang(token)

    def _run(self, job_id: str) -> None:
        job = self._store.get(job_id)
        if job is None:
            return
        single_wav: Optional[str] = None
        _log.info("任务开始 id=%s 文件=%s", job_id, job.source_path)
        started = time.time()
        try:
            self._store.update(job_id, status=JobStatus.PROBING)
            self._store.update_progress(job_id, percent=0.0, detail=t("正在读取媒体信息"),
                                        started_at=time.time())
            info = ff.probe_media(job.source_path)
            self._store.update(job_id, media=info)
            self._check_cancel(job_id)

            duration = info.duration or 0.0
            chunk_min = float(get_config().get("media.long_media_chunk_min", 20.0)) * 60.0
            engine = self._engine_for(job)
            # 先校正引擎模型再记硬件：重启后 spec 才反映真正在跑的后端。
            if engine != "crispasr":
                self._ensure_engine_model(job_id, job)
            # 在统一入口记录设备：单次、长视频分片、千问三条路径都要经过这里。
            # 曾经只写在 _infer() 里，分片路径直接调 client 会绕过它，
            # 快照里 kind 为空，界面就看不到「GPU推理中」。
            self._record_device(engine)
            if engine == "crispasr":
                # 千问 Qwen3-ASR（CrispASR 进程内库）：自带分段与时间轴，
                # 但整段一次前向，不做分片编排（分片会破坏其内部时间轴对齐）。
                single_wav = self._decode(job_id, job)
                raw = self._infer(job_id, job, single_wav)
                self._finish(job_id, job, raw)
            elif duration > chunk_min and duration > 0:
                # F3 长视频：分片编排 + 合并
                segments = self._transcribe_chunked(job_id, job, duration, chunk_min)
                text = "".join(s.text for s in segments)
                self._finish_segments(job_id, job, segments, text)
            else:
                # 短视频：原单次路径（行为不变）
                single_wav = self._decode(job_id, job)
                raw = self._infer(job_id, job, single_wav)
                self._finish(job_id, job, raw)
        except CancelledError:
            self._store.update_progress(job_id, detail=t("已取消"))
            self._store.update(job_id, status=JobStatus.CANCELLED,
                               finished_at=time.time())
            _log.info("任务取消 id=%s 耗时 %.1fs", job_id, time.time() - started)
        except Exception as e:  # noqa: BLE001
            _log.exception("任务失败 id=%s 耗时 %.1fs", job_id, time.time() - started)
            self._fail(job_id, self._humanize(e))
        else:
            _log.info("任务完成 id=%s 耗时 %.1fs", job_id, time.time() - started)
        finally:
            from app.infra import runtime_state

            runtime_state.clear_device()
            if single_wav and os.path.exists(single_wav):
                try:
                    os.remove(single_wav)
                except OSError:
                    pass
            # 队列清空才释放千问模型。批量转写时逐个结束会反复加载，
            # 等队列里没有未完成任务再卸载更划算。单文件转写同样适用。
            try:
                if not self._store.snapshot(include_terminal=False):
                    from app.infra.crispasr_client import crispasr_client

                    crispasr_client().close_all()
            except Exception:  # noqa: BLE001 释放失败不影响任务结果
                pass

    # ── 阶段 1：探测 + 转码 ─────────────────────────────
    def _decode(self, job_id: str, job: Job) -> str:
        src = job.source_path
        info = ff.probe_media(src)
        self._store.update(job_id, media=info)
        self._check_cancel(job_id)

        duration = info.duration or 0.0
        self._store.update(job_id, status=JobStatus.DECODING)
        self._store.update_progress(job_id, percent=_DECODE_FROM,
                                    detail=t("正在转换音频格式"))

        last = [_DECODE_FROM]

        def on_progress(done_sec: float) -> None:
            # ffmpeg -progress 的真实进度映射到 1%~8%，节流写盘
            if duration <= 0:
                return
            pct = _DECODE_FROM + (_DECODE_TO - _DECODE_FROM) * min(done_sec / duration, 1.0)
            if pct - last[0] >= 0.5:
                last[0] = pct
                self._store.update_progress(job_id, percent=pct, persist=False)

        wav_path = ff.make_temp_wav()
        ff.extract_wav(src, wav_path,
                       stream_index=self._resolve_stream_index(job_id),
                       duration=duration, on_progress=on_progress)

        # 转码后用产物本身的时长兜底（源文件时长探测失败时仍能算 ETA）
        if duration <= 0:
            duration = ff.get_duration(wav_path)
            if info is not None:
                info.duration = duration
                self._store.update(job_id, media=info)

        self._store.update_progress(job_id, percent=_DECODE_TO, detail=t("音频转换完成"))
        self._check_cancel(job_id)
        return wav_path

    def _ensure_client(self) -> bool:
        """确保 whisper-server 处于可服务状态。

        切引擎后 whisper-server 是后台异步拉起的（_SYNC_DELAY 还会再等 1 秒），
        而 sync 线程在有任务未完成时会主动跳过起停。用户来回切引擎后
        立刻点转写，就会撞上「服务没起」——只看 health() 必然失败。
        这里在真正报错前主动拉一次进程，再给 Vulkan 加载模型的时间。
        """
        if self._client.health():
            return True
        try:
            from app.services.engine_service import get_engine_service

            get_engine_service().start()
        except Exception as e:  # noqa: BLE001 拉起失败不在这里判定，交给下面统一报错
            _log.warning("whisper 服务自动拉起失败：%s", e)
        if self._client.health():
            return True
        for _ in range(20):  # large-v3 走 Vulkan 冷启约 2~5 秒，给足 10 秒
            time.sleep(0.5)
            if self._client.health():
                return True
        return False


    # ── 引擎模型校验 ────────────────────────────────────
    def _ensure_engine_model(self, job_id: str, job: Job) -> None:
        """保证引擎进程里装着的模型 == 任务所选模型。切不动就让任务失败，绝不顶替。

        !! 真实事故：前端选 ggml-large-v3.bin，引擎进程里装的是早先被拉起的
        ggml-small.bin，执行侧只做 health() 探活、不看模型，任务照跑。界面写着
        large-v3，产物是 small 的，11 分钟音频 10 分钟就跑完。
        规则：模型对不上 → 重启到目标模型；目标模型加载不起来（内存/显存不足、
        文件缺失）→ 终止引擎进程 + 任务失败，不拿别的模型顶上。
        """
        from app.infra import process_supervisor as ps

        want = str(job.options.model_id
                   or get_config().get("models.default_model", "") or "").strip()
        if not want:
            return

        sup = ps.supervisor()
        try:
            target = sup.resolve_model(want)
        except ps.ModelNotFound as e:
            raise EngineUnavailable(t("所选模型不可用：{p1}", p1=e)) from e

        running = sup.is_running()
        now = sup.loaded_model() if running else None
        if now is not None and _same_path(now, target):
            return

        if now is not None:
            _log.warning(
                "引擎模型与任务不符：任务要求 %s，引擎实际 %s；按任务要求重启引擎",
                target.name, now.name)
            self._store.update_progress(
                job_id, detail=t("切换引擎模型：{p1} → {p2}", p1=now.name, p2=target.name))
        else:
            self._store.update_progress(job_id, detail=t("启动引擎：{p1}", p1=target.name))

        try:
            ok = (sup.restart(model=str(target)) if running
                  else sup.start(model=str(target)))
        except Exception as e:  # noqa: BLE001
            sup.stop()
            raise EngineUnavailable(
                f"所选模型 {target.name} 启动失败：{e}；已终止引擎进程，"
                f"未改用它模型。请改选更小的模型后重试") from e

        if not ok:
            sup.stop()
            raise EngineUnavailable(
                f"所选模型 {target.name} 无法加载，可能内存/显存不足或文件损坏；"
                f"已终止引擎进程，未改用它模型。请改选更小的模型后重试")

        loaded = sup.loaded_model()
        if loaded is None or not _same_path(loaded, target):
            got = loaded.name if loaded else "未知"
            sup.stop()
            raise EngineUnavailable(
                f"引擎未能加载所选模型 {target.name}（实际为 {got}），"
                f"已终止引擎进程，任务已停止")
        _log.info("引擎模型核对通过：%s", target.name)

    # ── 引擎选择 ────────────────────────────────────────
    def _engine_for(self, job: Job) -> str:
        """按任务所用模型判断走哪个引擎。

        模型名来源优先级：任务显式指定的 model_id > 配置里的默认模型。
        判定口径统一走 engine_service.engine_of_model，与前端 /api/engine 一致：
        目录外的 .gguf（自训练权重）归 crispasr，其余归 whisper。
        !! 曾在这里用 catalog_by_filename 命中才取 engine、未命中一律 whisper，
        自训练 firered 权重因此在执行侧被判成 whisper，切过去后仍去连
        whisper-server，服务没拉起就报「无法连接转写引擎」。
        """
        from app.services.engine_service import engine_of_model

        name = (job.options.model_id
                or str(get_config().get("models.default_model", "") or ""))
        return engine_of_model(name)

    @staticmethod
    def _record_device(engine: str) -> None:
        """记录本次推理实际使用的硬件，供进度卡片显示。

        千问看 CrispASR 的 GPU 状态；whisper 看引擎进程实际拉起的后端，
        不是配置里的「首选」，这样降级到 CPU 时界面也如实显示 CPU。
        """
        from app.infra import runtime_state

        if engine == "crispasr":
            from app.infra.crispasr_client import gpu_status

            gpu = gpu_status()
            runtime_state.set_device("gpu" if gpu.get("use_gpu") else "cpu",
                                     backend="crispasr")
            return
        from app.infra import process_supervisor as ps

        spec = ps.supervisor().spec
        backend = str(spec.backend) if spec else str(
            get_config().get("hardware.preferred_backend", "auto"))
        runtime_state.set_device("gpu" if backend in ("vulkan", "cuda") else "cpu",
                                 backend=backend)

    # ── GPU 后端守卫 ─────────────────────────────────────
    # whisper-server 每片都要新建 context，GPU 初始化偶发失败会静默退回 CPU 档：
    # 同一台机器 large-v3 单片 42 秒，退回 CPU 的 small 反而要 80 秒，表现成
    # 小模型比大模型还慢。这里读 engine.log 判断本次推理有没有掉档，掉了就重启引擎。
    def _log_mark(self) -> int:
        try:
            p = paths.logs_dir() / "engine.log"
            return p.stat().st_size if p.exists() else 0
        except OSError:
            return 0

    def _backend_fell_back(self, mark: int) -> bool:
        try:
            p = paths.logs_dir() / "engine.log"
            if not p.exists():
                return False
            with open(p, "rb") as f:
                if mark:
                    f.seek(mark)
                tail = f.read(64 * 1024).decode("utf-8", "replace")
        except OSError:
            return False
        return _GPU_FALLBACK_MARK in tail

    def _want_model(self, job: Job) -> str:
        return str(job.options.model_id or get_config().get("models.default_model", ""))

    def _reclaim_gpu(self, job: Job) -> None:
        try:
            ps.supervisor().restart(model=self._want_model(job) or None)
            _log.info("引擎已重启，后续片段重新尝试 GPU 后端")
        except Exception as e:  # noqa: BLE001 抢不回 GPU 不该毁掉整个任务
            _log.warning("重启引擎失败，后续片段可能仍在 CPU 后端：%s", e)

    # ── 阶段 2：上传 + 推理（单片段）─────────────────────
    def _infer(self, job_id: str, job: Job, wav_path: str) -> dict:
        if self._engine_for(job) == "crispasr":
            return self._infer_crispasr(job_id, job, wav_path)
        if not self._ensure_client():
            raise EngineUnavailable(t("转写引擎未运行"))

        # ★ 必须先切状态再 POST：POST 是阻塞的，晚一步进度条整段不动。
        #   注意只写 infer_started_at，**不要动 started_at** —— 后者是任务总起点，
        #   覆盖它会让"已用时"只统计推理段（曾把 elapsed 显示成 0.0s）。
        self._store.update(job_id, status=JobStatus.INFERRING)
        self._store.update_progress(
            job_id, percent=_INFER_FROM, detail=t("正在推理"),
            infer_started_at=time.time(),
        )
        raw = self._client.transcribe(wav_path, self._prompt_injected(job))
        self._check_cancel(job_id)
        return raw

    def _prompt_injected(self, job: Job):
        """把内置词表并进 options.initial_prompt（不改 Job 本体，返回浅拷贝）。

        ★ 注入已按需求停用（GLOSSARY_PROMPT_INJECT=False），本方法现在等价于
        只返回中英提示。保留合并逻辑，开关打开即恢复。
        qwen3 的 set_ask 是「接着写」的语境，会把词表念进正文，所以 qwen3 一律
        走热词通道，见 _infer_crispasr。
        """
        import copy

        base = self._zh_hint(job.options.initial_prompt, job.options.language)
        merged = self._glossary_prompt(base)
        if merged == base:
            return job.options
        opts = copy.copy(job.options)
        opts.initial_prompt = merged
        return opts

    @staticmethod
    def _zh_hint(prompt: str, language: str) -> str:
        """中文任务先让引擎倾向简体输出。

        只在语言被明确指定为中文时注入：language=auto 时音频可能是英文，
        中文提示词反而会把语言带偏（whisper 的 prompt 会参与语言判定）。
        """
        if not zhs.is_chinese_language(language):
            return prompt
        hint = zhs.simplified_hint()
        if not prompt:
            return hint
        if hint in prompt:
            return prompt
        return f"{hint}{prompt}"

    def _domain_of(self, job: Job) -> tuple:
        """判定本次任务用哪张行业表，返回 (domain, 依据)。

        只判一次、全流程复用：热词、回吐剔除、两轮固化必须用同一张表，否则
        热词里送进去的词在收尾阶段改不到，用户看到的就是「有时灵有时不灵」。
        优先级见 glossary.resolve_domain：手选 > 目录映射 > 标题打分 > general。
        """
        try:
            from app.core import glossary as gl

            cfg = get_config().get("glossary") or {}
            title = os.path.splitext(os.path.basename(job.source_path or ""))[0]
            return gl.resolve_domain(job.source_path, title,
                                     getattr(job.options, "domain", ""), cfg)
        except Exception as e:              # noqa: BLE001 - 判定失败退回通用表
            _log.warning("术语行业表判定已跳过：%s", e)
            return "general", "fallback"

    def _glossary_hotwords(self, job: Job, domain: str = "") -> str:
        """qwen3 走的术语通道：热词串，不是自由提示词。

        set_ask 的提示词会被 ASR 当作「接着写下去」的前文，术语表连带引导语
        一起被念进正文；set_hotwords 只做解码偏置，不进正文。预算按热词通道
        单独给（默认 120 条 / 1500 字符），比 whisper 的 224 token 窗口宽松一个
        数量级，这里仍留硬上限防止极端词表把 ASR 拖慢。
        domain 决定并入哪张行业增量表：general 表永远参与，选错行业最多多带
        几十条不相关词，不会改错字（收尾固化只按 variants 匹配）。
        """
        try:
            from app.core import glossary as gl

            cfg = get_config().get("glossary") or {}
            if not cfg.get("enabled", True) or not cfg.get("prompt_autofill", True):
                return ""
            return gl.hotword_terms(
                gl.entries_from_config(cfg, domain),
                limit=int(cfg.get("hotword_limit", gl.HOTWORD_LIMIT) or gl.HOTWORD_LIMIT),
                max_chars=int(cfg.get("hotword_max_chars",
                                      gl.HOTWORD_MAX_CHARS) or gl.HOTWORD_MAX_CHARS))
        except Exception as e:              # noqa: BLE001 - 热词注入失败不影响转写
            _log.warning("术语热词注入已跳过：%s", e)
            return ""

    @staticmethod
    def _glossary_prompt(base: str) -> str:
        """whisper 系的音译拦截：让引擎一开始就倾向英文原形而不是汉字音译。

        只在用户自带提示词不长时追加（whisper 的 prompt 窗口约 224 token），
        写满就不再挤占，避免为了加词反而丢上下文。

        ★ 2027-01-01 起默认停用，见模块常量 GLOSSARY_PROMPT_INJECT。方法保留
        只为回退，开关打开即恢复原有行为。
        """
        if not GLOSSARY_PROMPT_INJECT:
            return base
        try:
            from app.core import glossary as gl

            cfg = get_config().get("glossary") or {}
            if not cfg.get("enabled", True) or not cfg.get("prompt_autofill", True):
                return base
            return gl.augment_prompt(
                base, gl.entries_from_config(cfg),
                limit=int(cfg.get("prompt_limit", 18) or 18),
                max_chars=int(cfg.get("prompt_max_chars", 200) or 200))
        except Exception as e:              # noqa: BLE001 - 提示词注入失败不影响转写
            _log.warning("术语提示词注入已跳过：%s", e)
            return base

    def _infer_crispasr(self, job_id: str, job: Job, wav_path: str) -> dict:
        """千问 Qwen3-ASR 路径（CrispASR 进程内库）。

        首次调用会加载模型（1.3GB 级 Q4_K 约数秒），由 client 内部缓存 Session，
        后续任务复用。模型加载期间先把状态切到 inferring 并给出提示，
        避免用户看到进度条长时间停在 8%。
        """
        from app.infra.crispasr_client import (CrispAsrCancelled,
                                               CrispAsrError,
                                               CrispAsrUnavailable,
                                               crispasr_client)

        model_name = (job.options.model_id
                      or str(get_config().get("models.default_model", "") or ""))

        self._store.update(job_id, status=JobStatus.INFERRING)
        self._store.update_progress(
            job_id, percent=_INFER_FROM, detail=t("CrispASR引擎正在推理"),
            infer_started_at=time.time(),
            real_done=0.0, real_total=0.0,
        )
        try:
            cli = crispasr_client()

            def _on_slice(done_sec: float, total_sec: float) -> None:
                # 真实分片进度：把已处理音频秒数写进 Progress，UI 侧据此折算百分比。
                # persist=False —— 长音频几百片，高频只改内存，不落盘。
                self._store.update_progress(job_id, real_done=done_sec,
                                            real_total=total_sec, persist=False)

            def _on_repair(done_n: int, total_n: int) -> None:
                # 收尾补跑：主片跑完后对齐失败块还要二分重跑、ASR 失败片要主进程
                # 补跑，以前这段只有一句「CrispASR引擎正在推理」，92% 一卡几十秒。
                # 这里按块数上报，detail 直接说清在补第几块；没有补跑就一次
                # 都不会回调，界面保持原样。
                self._store.update_progress(
                    job_id, repair_done=float(done_n), repair_total=float(total_n),
                    detail=(t("正在补齐对齐失败块 {p1}/{p2}", p1=done_n, p2=total_n)
                            if total_n > 0 else None),
                    persist=False)

            # 对齐模型存在且用户未关闭对齐时才细化时间轴。
            # 关闭后省 30~45% 时间，但时间轴退回 crispasr 内部的约 30 秒 chunk 粒度。
            aligner = cli.first_aligner() if job.options.align else ""
            # qwen3 的 set_ask 是「接着往下写」的语境，词表塞进 prompt 会被整段
            # 念进正文；这类模型改用 set_hotwords 做解码偏置。whisper 系仍是老办法
            # ——它的 prompt 不会被复述，塞词表最直接。
            qwen3 = "qwen3" in (model_name or "").lower()
            # 行业表在推理前定一次：热词要按它取，收尾固化也要按它取
            domain, domain_basis = self._domain_of(job)
            if domain != "general":
                _log.info("术语行业表：%s（依据 %s）", domain, domain_basis)
            base_prompt = self._zh_hint(job.options.initial_prompt,
                                        job.options.language)
            raw = cli.transcribe(
                wav_path, model_name,
                language=job.options.language,
                prompt=base_prompt if qwen3 else self._glossary_prompt(base_prompt),
                hotwords=(self._glossary_hotwords(job, domain) if qwen3 else ""),
                aligner_filename=aligner,
                on_slice=_on_slice,
                on_repair=_on_repair,
                # 取消信号下传给片循环：进程池 worker 里没有别的可中断点。
                # 必须实时查 store —— 这里的 job 是进函数时的 deepcopy 快照，
                # 用户点取消改的是 store 里的对象，读快照永远拿到 False，
                # 结果就是状态已「已取消」而进程还在跑。
                cancel_check=lambda: self._store.cancel_requested(job_id))
        except CrispAsrCancelled as e:
            # 用户点了停止：走 CancelledError 的既有终态收尾
            raise CancelledError(str(e)) from e
        except CrispAsrUnavailable as e:
            raise EngineUnavailable(str(e)) from e
        except CrispAsrError as e:
            raise EngineUnavailable(str(e)) from e
        self._check_cancel(job_id)
        return raw

    # ── 阶段 2b：长视频分片编排（F3）──────────────────
    def _transcribe_chunked(self, job_id: str, job: Job,
                            duration: float, chunk_min: float) -> list:
        """超过阈值的长视频：切成带重叠的片段，逐片转写后合并。

        进度在 [DECODE_TO, INFER_TO] 间按片数均分，避免整段卡死；
        每片独立 POST，取消响应快（分片任务天然支持中途取消）。
        """
        overlap = float(get_config().get("media.chunk_overlap_sec", 2.0))
        chunks = ff.split_into_chunks(
            job.source_path, chunk_sec=chunk_min, overlap_sec=overlap,
            stream_index=self._resolve_stream_index(job_id))
        total = len(chunks) or 1
        all_segs: list = []
        reclaims = 0
        try:
            audio_total = sum(max(float(e) - float(s), 0.0)
                              for s, e, _w in chunks)
            done_sec = 0.0
            for idx, (start, end, wav) in enumerate(chunks):
                self._check_cancel(job_id)
                self._store.update(job_id, status=JobStatus.DECODING)
                # percent 一律交给 TranscribeService.tick()：它按已处理音频秒
                # 折算（真实进度）。这里再按片序号写一版会两套刻度打架 ——
                # 片序号 2/38 折出 16%，音频秒 290/11121 折出 10%，进度条每片
                # 开头先跳上去再被 tick 拉回来，用户看到的是回退。
                self._store.update_progress(
                    job_id, detail=t("解码片段 {p1}/{p2}", p1=idx + 1, p2=total))
                if not self._ensure_client():
                    raise EngineUnavailable(t("转写引擎未运行"))
                self._store.update(job_id, status=JobStatus.INFERRING)
                # ★ 推理计时基准只在首片建立一次，后续片绝不能重写。
                #   旧实现在每片开头都写 infer_started_at=now()，tick 里的「已用时间」
                #   因此永远只反映当前片内跑了多久（一片约 250 秒），而估算总时长是
                #   按整段音频算的（约 610 秒），于是 ETA 恒在「估总时长减片内耗时」
                #   附近摆动：开跑显示 9 分多，跑 40 分钟还是 9 分多，永不收敛。
                #   （2026-12-26 large-v3 实测：11121 秒音频，3 分 05 秒的片子跑 41 分钟）
                # ★ 同时补 real_done / real_total：whisper 分片路径此前从不写真实进度，
                #   tick 的「真实分片进度优先」分支对 whisper 完全失效，只剩时间曲线，
                #   而时间曲线的基数用的是按 turbo 校准的常量，V3 上又低估 4 倍。
                if idx == 0:
                    self._store.update_progress(
                        job_id, detail=t("推理片段 {p1}/{p2}", p1=idx + 1, p2=total),
                        infer_started_at=time.time(),
                        real_done=0.0, real_total=audio_total)
                else:
                    self._store.update_progress(
                        job_id, detail=t("推理片段 {p1}/{p2}", p1=idx + 1, p2=total))
                mark = self._log_mark()
                raw = self._client.transcribe(wav, self._prompt_injected(job))
                # 这一片掉到 CPU 后端的话单片速度能差一倍，重启引擎把后续片抢回 GPU
                if reclaims < _RECLAIM_MAX and self._backend_fell_back(mark):
                    reclaims += 1
                    _log.warning("片段 %d/%d 掉到 CPU 后端，重启引擎抢回 GPU（第 %d 次）",
                                 idx + 1, total, reclaims)
                    self._store.update_progress(
                        job_id, detail=t("片段 {p1}/{p2} 走了 CPU，正在重启引擎", p1=idx + 1, p2=total))
                    self._reclaim_gpu(job)
                    if not self._ensure_client():
                        raise EngineUnavailable(t("转写引擎未运行"))
                segs = [
                    Segment(start=float(s.get("start", 0.0)), end=float(s.get("end", 0.0)),
                            text=(s.get("text") or ""))
                    for s in (raw.get("segments", []) or [])
                ]
                all_segs.append(segs)
                # 片完成即记账，tick 用 real_done/real_total 算真实进度与 ETA
                done_sec += max(float(end) - float(start), 0.0)
                self._store.update_progress(
                    job_id, real_done=min(done_sec, audio_total))
                self._check_cancel(job_id)
        finally:
            # 分片在 split_into_chunks 里一次性全切好，逐片删除原本写在循环体内，
            # 一旦中途取消或抛异常（引擎掉线、外部强杀），未轮到的片就永久留在
            # 系统 TEMP 里，单次长视频可达数 GB。统一放 finally 按清单清干净。
            if not job.options.keep_audio:
                for _s, _e, _w in chunks:
                    try:
                        if os.path.exists(_w):
                            os.remove(_w)
                    except OSError:
                        _log.warning("分片临时音频删除失败：%s", _w)
        self._store.update_progress(job_id, percent=_INFER_TO, detail=t("片段转写完成"))
        # 每个分片边界都是 overlap 秒重叠（长度 = 片数-1，与 merge_overlap 约定一致）。
        # 注意：不能用「首片 0、其余 overlap」——那是把片索引当边界索引，会让第一道
        # 接缝（chunk0→chunk1）的重叠被填成 0，导致相邻片头尾重复句无法去重。
        boundaries = max(len(all_segs) - 1, 0)
        overlaps = [overlap] * boundaries
        return timeline.merge_overlap(all_segs, overlaps=overlaps)

    # ── 阶段 3：解析 + 生成全部格式 ─────────────────────
    def _finish(self, job_id: str, job: Job, raw: dict) -> None:
        raw_segs = raw.get("segments", []) or []
        segments = [
            Segment(start=float(s.get("start", 0.0)), end=float(s.get("end", 0.0)),
                    text=(s.get("text") or ""))
            for s in raw_segs
        ]
        text = raw.get("text", "") or ""
        self._finish_segments(job_id, job, segments, text)

    def _finish_segments(self, job_id: str, job: Job,
                         segments: list, text: str) -> None:
        # ★ 中文繁简统一：large-v3 系列模型会在同一份稿子里把部分句子吐成繁体，
        #   中文输出统一压成简体。放在术语处理之前 —— 先定字形，再定写法，
        #   后面的精校、字幕、笔记都不必再操心繁简。
        segments, text = self._zh_pass(job_id, segments, text)
        # ★ 行业表定一次，后面三步共用：回吐剔除、固化、再固化必须与热词同一张表
        domain, domain_basis = self._domain_of(job)
        # ★ 词表回吐剔除：后端偶尔把注入的热词串当正文吐出来（实测一次 14 段、
        #   1.54 秒、23 个术语，顺序与注入词表完全一致）。这类纯术语段不是人说的
        #   话，必须赶在固化之前剔掉——固化会把它改得更像正文，之后再判就难了。
        segments, text = self._leak_pass(job_id, segments, text, domain)
        # ★ 术语词典固化（形态 + 音译）：termfix 只能按本文自投票，解决不了
        #   「整篇写法都错」的情况（氛围编程 / WebCoding / Pass / Reg / RAM），
        #   所以先用内置词典做一遍确定性改写，再交给 termfix 做变体统一。
        segments, text = self._glossary_pass(job_id, segments, text, False, domain)
        # ★ 术语变体自动归一（无需术语表）：中英混说时同一术语常被写成多种形态
        #   （vibe coding / vibecoding / Vibe-Coding），这里按全片自投票统一。
        #   Whisper 与 CrispASR 都从这个出口落盘，两条引擎天然共用。
        segments, text = self._termfix_pass(job_id, segments, text, domain)
        # ★ 再固化一次收尾：termfix 统一过的形态再过一遍词表锁死一致性，
        #   避免归一和固化两个环节各自为政。
        segments, text = self._glossary_pass(job_id, segments, text, True, domain)
        # ★ 统一分段：Job 的 text 统一按段换行，界面预览、文本精校、落盘
        #   三者共用同一份文本。旧版 text 是各段硬拼成一整块，只在上游某些
        #   路径上补了换行，导致界面和 txt 不一致。
        text = fmt.to_paragraphs([s.__dict__ for s in segments], text)
        self._store.update(job_id, status=JobStatus.PARSING)
        self._store.update_progress(job_id, percent=_PARSE_AT, detail=t("正在解析转写结果"))
        self._store.set_segments(job_id, segments, text=text)

        self._store.update_progress(job_id, percent=_BUILD_AT,
                                    detail=t("正在生成全部格式文件"))
        base = os.path.splitext(os.path.basename(job.source_path))[0][:40] or "transcript"
        # 设备随 Job 落盘：任务结束后 runtime_state 会清空，替换重建时还要用
        from app.infra import runtime_state

        device = runtime_state.get_device().get("kind", "") or ""
        if device:
            self._store.update(job_id, device=device)
        # core.formats 以 dict 为契约（纯函数、无状态），这里做一次适配再写回 Job
        seg_dicts = [s.__dict__ for s in segments]
        cache: dict = {"json": {"text": text, "segments": seg_dicts},
                       "text": text, "segments": seg_dicts}
        header = fmt.source_header(self._engine_for(job), job.options.model_id, device)
        # 产物持久化到 data/jobs/<id>/output/，而非系统临时目录（重启后仍可查看）
        fmt.build_all_formats(cache, base, str(paths.job_output_dir(job_id)), header)
        for code, files in (cache.get("files") or {}).items():
            self._store.set_artifacts(job_id, code, files)
        for code, content in (cache.get("contents") or {}).items():
            self._store.set_contents(job_id, code, content)

        self._store.update_progress(job_id, percent=_DONE_AT, detail=t("转写完成"),
                                    eta_seconds=0.0)
        self._record_rtf(job, time.time())
        self._store.update(job_id, status=JobStatus.DONE, text=text,
                           finished_at=time.time())

    def _record_rtf(self, job: Job, finished_at: float) -> None:
        """把本次任务的实测推理速度记进档案，供后续任务的 ETA 估算使用。

        口径：推理段墙钟（infer_started_at → finished_at）减去尾处理开销，
        分母用媒体时长。这个比值同时含模型加载与强制对齐的开销，正是用户在
        界面上感受到的那段时间，所以直接用端到端口径更贴合「预计剩」。
        """
        try:
            from app.infra import rtf_stats

            p = job.progress
            media = float(job.media.duration if job.media else 0.0) or 0.0
            base = float(p.infer_started_at or p.started_at or 0.0)
            if media <= 0.0 or base <= 0.0 or finished_at <= base:
                return
            infer = finished_at - base
            rtf_stats.record(self._engine_for(job), job.options.model_id, media, infer)
        except Exception as e:              # noqa: BLE001 - 档案写失败不影响任务收尾
            _log.warning("实测推理速度记录已跳过：%s", e)

    # ── 辅助 ────────────────────────────────────────────
    def _zh_pass(self, job_id: str, segments: list, text: str) -> tuple:
        """中文繁简统一：把繁体字形压成简体，非中文原样返回。

        两条引擎共用这个出口，所以 whisper 与 CrispASR 都从这里拿到简化后的字。
        只在真的命中繁体时才逐段重建，纯简体/英文文本零成本。
        """
        try:
            hit = sum(1 for s in segments if zhs.has_traditional(getattr(s, "text", "")))
            if not hit and not zhs.has_traditional(text):
                return segments, text
            fixed = []
            for s in segments:
                old = getattr(s, "text", "")
                new = zhs.to_simplified(old)
                fixed.append(s if new == old else
                             Segment(start=s.start, end=s.end, text=new))
            _log.info("中文繁简统一：命中 %d/%d 段", hit, len(segments))
            return fixed, ""            # 文本由 _finish_segments 统一按段重建
        except Exception as e:          # noqa: BLE001 - 字形统一失败不能拖垮转写
            _log.warning("中文繁简统一已跳过（异常）：%s", e)
            return segments, text

    def _leak_pass(self, job_id: str, segments: list, text: str,
                   domain: str = "") -> tuple:
        """剔除被模型照抄进正文的词表串。

        判定口径见 glossary.strip_prompt_leak：整段／整组只剩术语与分隔符、
        命中词表至少四处，且顺序与注入词表递增一致或密度高到念不完。
        正常发言里连说几个术语（「确实会比 Chatbot 或者 CherryStudio」）原文保留。
        domain 与热词通道保持同一张表，否则回吐检测认不出本行业刚送进去的词。
        """
        try:
            from app.core import glossary as gl

            cfg = get_config().get("glossary") or {}
            entries = gl.entries_from_config(cfg, domain)
            new_segs, stats = gl.strip_prompt_leak(segments, entries)
            if stats.get("segments", 0) > 0:
                _log.warning("词表回吐剔除：%s 段 / %s 个术语 / %s 串",
                             stats.get("segments"), stats.get("terms"),
                             stats.get("runs"))
                return new_segs, ""     # 文本由 _finish_segments 统一按段重建
            return segments, text
        except Exception as e:          # noqa: BLE001 - 剔除失败不能拖垮转写
            _log.warning("词表回吐剔除已跳过（异常）：%s", e)
            return segments, text

    def _glossary_pass(self, job_id: str, segments: list, text: str,
                       final: bool = False, domain: str = "") -> tuple:
        """转写出口的词典固化：把已知的误识形态与中文音译改回英文原形。

        与 _termfix_pass 的顺序关系：本步在前。termfix 是从本文自己身上投票，
        整篇都写成「氛围编程 / WebCoding / Pass / Reg」时它无从纠正；词典是外部
        正确答案，先改对，再让 termfix 统一剩下的分隔符/大小写差异。
        final=True 是 termfix 之后的收尾轮，把自学习刚写进词表的新词条落到本期
        文本上，让「学到的」不用等下一期。
        失败一律降级为"不处理"，绝不影响转写主流程。
        """
        try:
            from app.core import glossary as gl
            from app.core import glossary_store as gs

            cfg = get_config().get("glossary") or {}
            if not cfg.get("enabled", True):
                return segments, text
            entries = gl.entries_from_config(cfg, domain)
            new_segs, stats = gl.apply_segments(
                segments, entries, force_guard=bool(cfg.get("force_guard", False)))
            stats["final"] = final
            stats["domain"] = domain
            self._write_glossary_report(job_id, stats, entries, cfg, domain)
            if stats.get("matched", 0) > 0:
                _log.info("词典固化：%s 处 / %s 段 / %s 个术语（domain=%s）",
                          stats.get("matched"), stats.get("segments"),
                          stats.get("entries"), domain or "general")
                # 晋升闸只在第一轮固化时记账：final 轮命中的是同一批已经改过的词，
                # 再记一次等于把命中次数翻倍，两期就够升 auto 了。
                if not final:
                    try:
                        gs.tally(stats.get("detail"), domain, cfg)
                    except Exception as e:   # noqa: BLE001 - 记账失败不影响转写
                        _log.warning("术语晋升闸计数已跳过：%s", e)
                return new_segs, ""     # 文本由 _finish_segments 统一按段重建
        except Exception as e:          # noqa: BLE001 - 固化失败不能拖垮转写
            _log.warning("词典固化已跳过（异常）：%s", e)
        return segments, text

    @staticmethod
    def _write_glossary_report(job_id: str, stats: dict, entries: list,
                               cfg: dict, domain: str = "") -> None:
        """把固化结果落盘到 data/jobs/<id>/glossary.json，供替换页回看。"""
        import json

        from app.core import glossary as _gl

        try:
            data = {
                "applied": list(stats.get("detail") or []),
                "samples": list(stats.get("samples") or []),
                "matched": stats.get("matched", 0),
                "segments": stats.get("segments", 0),
                "entries": stats.get("entries", 0),
                "force_guard": bool(stats.get("force_guard")),
                "final": bool(stats.get("final")),
                # 本次用了哪张行业表、一共多少条词条：选错行业时用户能当场看出来
                "domain": domain or "general",
                "entries_in_play": len(entries),
                "suggested_prompt": _gl.prompt_terms(entries),
                "prompt_terms": [e.canonical for e in entries if e.prompt],
                # 实际送进 qwen3 热词通道的词序（与 _glossary_hotwords 同一口径）
                "hotword_terms": _gl.hotword_budget(entries)["words"],
                "prompt_inject": GLOSSARY_PROMPT_INJECT,
                "custom": dict(cfg.get("custom") or {}),
                "scanned_at": time.time(),
            }
            p = paths.job_dir(job_id) / "glossary.json"
            p.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                         encoding="utf-8")
        except Exception as e:          # noqa: BLE001
            _log.warning("词典固化报告写入失败：%s", e)

    def _termfix_pass(self, job_id: str, segments: list, text: str,
                      domain: str = "") -> tuple:
        """转写出口的术语归一：全片自投票，不依赖任何外部术语表。

        只自动改写两类低风险变体（连写/分隔差异 merge、驼峰品牌写法 brand）；
        拼写近似（near，如 curser → cursor）只写进报告，留到替换页由用户确认，
        避免把 good/god、ai/AI 这类正常词误合并。
        失败一律降级为"不处理"，绝不影响转写主流程。
        """
        try:
            from app.core import termfix as tf

            cfg = get_config().get("termfix") or {}
            if not cfg.get("enabled", True):
                return segments, text
            # 已经被词典固化的术语不再让 termfix 自投票改写（Vibe Coding 六种写法
            # 投票时，10 处「氛围编程」会被选成规范形，反而把刚改对的又改回去）
            protect = list(cfg.get("protect") or [])
            try:
                from app.core import glossary as gl

                gl_cfg = get_config().get("glossary") or {}
                if gl_cfg.get("enabled", True):
                    protect = sorted({*protect,
                                      *gl.protect_keys(gl.entries_from_config(gl_cfg, domain))})
            except Exception:                  # noqa: BLE001 - 词表不可用则只用配置
                pass
            plan = tf.build_plan(
                segments,
                near=bool(cfg.get("near", True)),
                ratio=float(cfg.get("near_ratio", 90.0) or 90.0),
                protect_extra=protect,
            )
            kinds = [k for k in (cfg.get("auto_kinds") or list(tf.AUTO_KINDS))]
            new_segs, stats = tf.normalize_segments(segments, plan, kinds)
            applied = int(stats.get("matched") or 0) > 0
            report_plan, report_segs = plan, (new_segs or segments)
            if applied:
                # 报告必须按归一后的段落重算：把归一前的 plan 落盘，替换页会一直显示
                # 刚被统一掉的那批建议（3.6.9 之前的现象），用户点「统一」只会得到
                # 「已是统一写法」。重算失败则退回原 plan，不拖垮转写。
                try:
                    report_plan = tf.build_plan(
                        new_segs,
                        near=bool(cfg.get("near", True)),
                        ratio=float(cfg.get("near_ratio", 90.0) or 90.0),
                        protect_extra=protect,
                    )
                    report_segs = new_segs
                except Exception as e:             # noqa: BLE001
                    _log.warning("术语归一报告重算失败：%s", e)
            self._write_termfix_report(job_id, report_plan, kinds, stats, report_segs,
                                       applied=applied)
            if stats.get("matched", 0) > 0:
                _log.info("术语归一：%s 处 / %s 段 / %s 组（%s）",
                          stats.get("matched"), stats.get("segments"),
                          stats.get("groups"), ",".join(kinds))
                text = ""      # 由 _finish_segments 统一按段重建，避免二次格式化
                return new_segs, text
        except Exception as e:                     # noqa: BLE001 - 归一失败不能拖垮转写
            _log.warning("术语归一已跳过（异常）：%s", e)
        return segments, text

    @staticmethod
    def _write_termfix_report(job_id: str, plan, kinds: list, stats: dict,
                              segments: list, applied: bool = False) -> None:
        """把扫描结果落盘到 data/jobs/<id>/termfix.json，供替换页回看/二次应用。

        applied=True 表示本次转写已按归一后的段落改写文本：报告必须是重算后的结果，
        并带上 applied_at / scanned_after_apply，否则替换页读缓存会一直显示已统一掉的建议。
        segments 传的是与 plan 对应的那批段落，指纹（text_sig）按它算，供替换页校验是否过期。
        """
        import json

        from app.core import termfix as _tf

        try:
            data = plan.as_dict()
            data.update({"auto_kinds": list(kinds), "auto_stats": stats,
                         "suggested_prompt": _tf.suggest_prompt(segments or []),
                         "text_sig": _tf.text_signature(segments or []),
                         "scanned_at": time.time()})
            if applied:
                data.update({"applied_kinds": list(kinds), "applied_at": time.time(),
                             "scanned_after_apply": True})
            data["groups"] = [g for g in (data.get("groups") or [])
                              if int(g.get("changed") or 0) > 0]
            p = paths.job_dir(job_id) / "termfix.json"
            p.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                         encoding="utf-8")
        except Exception as e:                     # noqa: BLE001
            _log.warning("术语归一报告写入失败：%s", e)

    def _resolve_stream_index(self, job_id: str) -> int:
        """把请求的音轨索引解析成有效流索引。

        F3 健壮性修漏：默认 audio_stream_index=0 对**视频**是视频流（音轨在 1/2…），
        直接 -map 0:0 会选到视频导致 wav 无音频流、解码失败。若请求的索引不在
        音轨列表里（默认 0 且 0 非音频、或越界），回落到第一条音轨。
        音频文件（stream 0 即音频）不受影响。UI 显式选中的索引一定在列表里，照旧。

        ★ 必须从 store 现取活的 Job：run() 持有的局部 job 是 JobStore 的深拷贝，
          store.update(media=...) 只改存储内对象，局部引用拿不到 media（会回落到 0）。
        """
        job = self._store.get(job_id)
        if job is None:
            return 0
        idx = job.options.audio_stream_index
        streams = (job.media.audio_streams if job.media else []) or []
        if not streams:
            return idx
        known = {int(s.get("index")) for s in streams}
        if int(idx) in known:
            return int(idx)
        return int(streams[0].get("index", idx))

    def _check_cancel(self, job_id: str) -> None:
        job = self._store.get(job_id)
        if job is not None and job.cancel_flag:
            raise CancelledError()

    def _fail(self, job_id: str, message: str) -> None:
        job = self._store.get(job_id)
        if job is not None and job.cancel_flag:
            # 取消导致的连带异常不算失败
            self._store.update_progress(job_id, detail=t("已取消"))
            self._store.update(job_id, status=JobStatus.CANCELLED, finished_at=time.time())
            return
        self._store.update_progress(job_id, detail=message)
        self._store.update(job_id, status=JobStatus.FAILED, error=message,
                           finished_at=time.time())

    @staticmethod
    def _humanize(e: Exception) -> str:
        """把底层异常翻成用户能看懂的一句话（纯文本，不带 emoji）。"""
        if isinstance(e, EngineUnavailable):
            # 底层带了具体原因（端口占用 / 进程被杀 / 模型未加载）就照实透出，
            # 一律翻成「请先启动服务」会把真正的故障吞掉，用户看不到可行动信息
            detail = str(e).strip()
            if detail:
                return t("无法连接转写引擎：{p1}", p1=detail)
            return t("无法连接转写引擎，请先启动服务后重试")
        if isinstance(e, EngineTimeout):
            return str(e) or t("转写超时，可换用精准转写或 GPU 后端")
        if isinstance(e, EngineError):
            return t("转写引擎返回错误：{p1}", p1=e)
        if isinstance(e, ff.FFmpegError):
            return t("音频转换失败：{p1}", p1=e)
        if isinstance(e, FileNotFoundError):
            return t("文件不存在：{p1}", p1=e)
        return t("转写失败：{p1}", p1=e)
