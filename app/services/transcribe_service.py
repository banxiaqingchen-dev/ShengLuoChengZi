"""转写用例门面（services 层）——UI 与业务之间的唯一接口。

对外只暴露动词方法与**纯字典**快照，UI 层拿到的东西里不会有 Job 对象、
不会有锁、不会有线程。反过来本文件也绝不 import gradio。

★ 写侧唯一性：所有状态变更（进度推进 / 取消）都在这里发生，
  UI 的 Timer 只调用 tick() 拿快照。历史教训是 UI 处理器里直接算进度
  再反写状态，导致业务逻辑散落在事件回调里、无法测试。

★ 缓存复用：同一音频 + 同一语言/翻译设置再次点开始，直接复用已完成的
  Job（不再调用引擎）。指纹由 core.modelspec.task_sig 计算，包含文件
  大小与 mtime，因此换了文件内容一定会重转。
"""

from __future__ import annotations

import threading
import time
import uuid
import logging
from typing import Optional

from app.core import formats as fmt
from app.core import modelspec as mspec
from app.core import progress as prog
from app.core.models import Job, JobKind, JobStatus, TranscribeOptions
from app.i18n import get_lang, t
from app.infra import ffmpeg_runner as ff
from app.infra.config_store import get_config
from app.infra.job_store import JobStore, get_job_store
from app.services.job_runner import JobRunner

__all__ = ["TranscribeService", "get_service"]

_log = logging.getLogger(__name__)

_ACTIVE = {
    JobStatus.PENDING, JobStatus.PROBING, JobStatus.DECODING,
    JobStatus.QUEUED, JobStatus.INFERRING, JobStatus.PARSING,
}


class TranscribeService:
    def __init__(self, store: Optional[JobStore] = None,
                 runner: Optional[JobRunner] = None) -> None:
        self._store = store or get_job_store()
        self._runner = runner or JobRunner(self._store)
        self._lock = threading.Lock()
        self._thread: Optional[threading.Thread] = None
        self._current: Optional[str] = None

    # ── 查询 ────────────────────────────────────────────
    @property
    def store(self) -> JobStore:
        return self._store

    def probe(self, source_path: str):
        """探测媒体信息（音轨列表 / 时长），供 UI 上传后列出音轨。

        放在 service 层而非 UI 层直接调 infra：守住「UI 只经 service 访问业务」
        的分层铁律。UI 拿到 MediaInfo 后自己做下拉选项映射（纯展示逻辑）。
        """
        return ff.probe_media(source_path)

    @property
    def current_id(self) -> Optional[str]:
        return self._current

    def is_busy(self) -> bool:
        job = self._get(self._current)
        return bool(job and job.status in _ACTIVE)

    def busy_job_info(self) -> dict:
        """在跑任务的引擎与固化的模型。

        /api/models/default 用它判断「这次换模型是不是任务正在用的那套」：
        同一套直接放行；换成别的模型会中止引擎进程池、把当前这片算废，必须拦住。
        判不出来就返回空字典，调用方按「不是同一套」处理。
        """
        job = self._get(self._current)
        if job is None or job.status not in _ACTIVE:
            return {}
        try:
            engine = self._runner._engine_for(job)  # noqa: SLF001
        except Exception:  # noqa: BLE001 判不出来交给调用方按不一致处理
            engine = ""
        return {
            "job_id": job.id,
            "engine": engine,
            "model_id": str(getattr(job.options, "model_id", "") or ""),
        }

    def find_cached(self, source_path: str, options: TranscribeOptions) -> Optional[Job]:
        """找一个可直接复用的已完成任务（指纹一致且产物文件仍在）。

        可能有多个等价的历史任务（同一文件转过好几次），取**最近完成**的那个：
        越旧的任务，其临时目录产物越可能已被系统清理。
        """
        sig = self._sig(source_path, options)
        hits = []
        for job in self._store.snapshot():
            if job.status is not JobStatus.DONE or not job.artifacts:
                continue
            # 早期任务没记录 model_id，无法确认当时用的哪个模型。若拿当前配置
            # 冒充它的模型，会把「千问的产物」当成「whisper 的产物」复用。
            # 这类历史任务一律不参与匹配，让它重转一次即可。
            if not (job.options.model_id or "").strip():
                continue
            if self._sig(job.source_path, job.options) != sig:
                continue
            if any(fmt.pick_format(self._as_cache(job), c)[1] for c in job.artifacts):
                hits.append(job)
        if not hits:
            return None
        return max(hits, key=lambda j: j.finished_at or j.created_at)

    def list_jobs(self):
        """列出全部任务（Job 对象），供文本精校等需要遍历历史任务的场景。"""
        try:
            return list(self._store.snapshot())
        except Exception:  # noqa: BLE001 探索期：JobStore 演进可能抛差异
            return []

    def list_job_refs(self):
        """列出全部任务的只读引用，不深拷贝 segments。

        任务列表接口只读 id / 文件名 / 状态 / 时长 / 产物标记。走 list_jobs 等于把
        十几万个段落对象整份复制一遍（实测 49 个任务 1.9~2.2 秒），每次进页面都白等。
        调用方严禁修改返回值。
        """
        try:
            return list(self._store.refs())
        except Exception:  # noqa: BLE001 探索期：JobStore 演进可能抛差异
            return []

    # ── 单任务清理 / 索引重载（免重启） ─────────────────
    def delete_job(self, job_id: str, remove_files: bool = True) -> dict:
        """删除单个任务：内存索引 + 落盘目录。

        此前清理任务只能删磁盘目录再重启进程，否则内存里的记录会继续被
        GET /jobs 列出来。运行中的任务拒绝删除，先取消再删。
        """
        if not job_id:
            raise ValueError(t("未提供任务 ID"))
        job = self._get(job_id)
        if job is None:
            raise KeyError(job_id)
        if not job.is_terminal:
            raise RuntimeError(t("任务尚未结束，请先取消再删除"))

        removed = self._store.remove(job_id, remove_files=remove_files)
        if self._current == job_id:
            self._current = None
        return {"ok": bool(removed), "job_id": job_id,
                "files_removed": bool(remove_files), "found": True}

    def reload_jobs(self) -> dict:
        """按磁盘现状重建任务索引，清掉内存里已删任务的残留。"""
        before = self._store.count()
        after = self._store.reload()
        if self._current and self._get(self._current) is None:
            self._current = None
        return {"ok": True, "before": before, "after": after,
                "removed": max(0, before - after)}

    # ── 启动 / 取消 ────────────────────────────────────
    def start(self, source_path: str, options: TranscribeOptions,
              kind: JobKind = JobKind.AUDIO, reuse_cache: bool = True) -> tuple[str, bool]:
        """启动转写。返回 (job_id, 是否命中缓存)。命中缓存时不开线程。"""
        if not source_path:
            raise ValueError(t("未提供音频文件"))
        with self._lock:
            if self.is_busy():
                raise RuntimeError(t("已有转写任务进行中"))

            # 固化实际生效的模型。前端不传 model_id 时由 global 配置决定，
            # 若不固化，任务记录里看不出它用的哪个模型，后续改配置还会让
            # 历史任务的指纹跟着漂移。
            if not options.model_id:
                options.model_id = str(
                    get_config().get("models.default_model", "") or "").strip()

            if reuse_cache:
                hit = self.find_cached(source_path, options)
                if hit is not None:
                    self._current = hit.id
                    return hit.id, True

            job = Job(
                id=uuid.uuid4().hex[:12],
                kind=kind,
                source_path=source_path,
                options=options,
                status=JobStatus.PENDING,
                created_at=time.time(),
            )
            self._store.create(job)
            self._current = job.id
            # 语言要跟着任务进后台线程，否则进度 detail 会退回简体中文
            th = threading.Thread(target=self._runner.run,
                                  args=(job.id, get_lang()), daemon=True)
            self._thread = th
            th.start()
            return job.id, False

    def cancel(self, job_id: Optional[str] = None, wait: float = 5.0) -> bool:
        """请求取消并等待线程收敛。返回是否已进入终态。"""
        jid = job_id or self._current
        job = self._get(jid)
        if job is None:
            return True
        if job.is_terminal:
            return True
        self._store.update(jid, cancel_flag=True)
        self._store.update_progress(jid, detail=t("正在停止"))

        # 只置标志不够：两条引擎路径在 Python 侧都没有可中断点。
        # CrispASR 的单片推理跑在独立子进程里；whisper 的 /inference 是整段阻塞
        # 调用，一次能算几十秒到几分钟。不把推理进程真正收掉，GPU 会一直转，
        # 前端却已经显示「已停止」（实测 2026-12-26：点停止后 GPU 又空转 77 秒）。
        try:
            if self._is_crispasr(job):
                from app.infra.crispasr_client import crispasr_client

                killed = crispasr_client().abort_running()
            else:
                killed = self._stop_whisper_engine(job)
            if killed:
                self._store.update_progress(jid, detail=t("正在停止（已终止推理进程）"))
        except Exception as e:  # noqa: BLE001 中止失败不阻断取消流程
            _log.warning("中止推理进程失败：%s", e)

        # 这里不能叫 t：本方法上面已经用 i18n 的 t() 做文案，同名赋值会让 Python
        # 把 t 判成局部变量，第一处 t("正在停止") 就抛 UnboundLocalError，
        # abort_running 永远走不到，表现为「点了取消，状态变了但转写还在跑」。
        th = self._thread
        if th is not None and th.is_alive():
            th.join(timeout=wait)
        job = self._get(jid)
        if job is not None and not job.is_terminal:
            # 线程仍未收敛：落终态避免 UI 永远转圈。此时进程已被强杀，
            # 残留线程只会在下一次检查点自行退出，不再占 CPU。
            self._store.update(jid, status=JobStatus.CANCELLED, finished_at=time.time())
            self._store.update_progress(jid, detail=t("已取消"))
        return True

    # ── 引擎进程收尾 ────────────────────────────────────
    def _is_crispasr(self, job: Job) -> bool:
        """任务走的是千问（进程内库）还是 whisper（独立 server 进程）。"""
        try:
            return self._runner._engine_for(job) == "crispasr"  # noqa: SLF001
        except Exception:  # noqa: BLE001 判不出来按 whisper 处理，收进程更保险
            return False

    def _stop_whisper_engine(self, job: Job) -> bool:
        """把 whisper 引擎进程收掉。whisper-server 没有 abort 接口，这是唯一确定有效的手段。

        收进程让那条阻塞的 /inference 连接断开，Python 侧线程才能从 post() 里退出。
        """
        try:
            from app.infra.process_supervisor import supervisor

            if supervisor().stop(wait_sec=8.0):
                return True
        except Exception as e:  # noqa: BLE001 收不掉时如实记录，别让取消流程崩掉
            _log.warning("结束 whisper 引擎失败：%s", e)
        _log.warning("whisper 引擎仍未退出，GPU 可能继续占用")
        return False

    # ── 进度推进（写侧唯一入口，由 UI Timer 驱动）───────
    def tick(self, job_id: Optional[str] = None) -> dict:
        """推进推理阶段的渐近进度并返回最新快照。非推理阶段不写任何状态。"""
        jid = job_id or self._current
        job = self._get(jid)
        if job is None:
            return self._empty_snapshot()
        if job.status is JobStatus.INFERRING:
            eff = self._effective(job)
            engine = self._engine(job)
            # 实测 RTF 优先：同一引擎+模型的历次任务中位数，比写死常量准得多
            # （见 app.infra.rtf_stats 的说明）。没有样本时退回 progress 里的常量。
            total = prog.est_total_from_duration(
                self._duration(job), engine, self._measured_rtf(job, engine),
                model=(job.options.model_id if job.options else None))

            # ① 真实分片进度优先：infra 层每处理完一片回调一次，这里按已处理
            #    音频秒直接折算。时间曲线只认墙钟、看不见分片走到哪，超长音频
            #    必然提前贴顶（实测 155 分钟视频 40 分钟就顶到 91.9%，然后静止
            #    近半小时，直到任务结束才跳到 100%）。
            real_total = float(job.progress.real_total or 0.0)
            if real_total > 0.0:
                base_done = min(max(float(job.progress.real_done or 0.0), 0.0),
                                real_total)
                base_frac = base_done / real_total
                # 片内插值：real_done 是阶跃量，一片跑完才跳一次。只按它算，
                # 片内 ETA 逐秒都不动 —— 用户实测「开跑 9 分多，跑 40 分钟
                # 还是 9 分多」的另一半原因就在这里。这里用「本片已跑时长 ÷
                # 实测 RTF」折出当前片已处理音频秒，ETA 才能平滑递减。
                # chunk_elapsed 只在 tick 真的被调到时累加，任务停下就不再走，
                # 所以闲置期间 ETA 不会因为墙钟继续流逝而虚减。
                now = time.time()
                prev_tick = float(job.progress.updated_at or 0.0)
                dt = max(min(now - prev_tick, 5.0), 0.0) if prev_tick else 0.0
                seen = float(job.progress.chunk_seen_done or 0.0)
                if abs(base_done - seen) > 1e-6:
                    # 片切换：重置片内计时，并用「已用 ÷ 真实完成比例」刷新
                    # 平均总耗。均值只在片边界更新，片内是常数。
                    chunk_elapsed, seen = 0.0, base_done
                    eta_avg = (eff / base_frac) if base_frac > 1e-4 else total
                    eta_avg = max(float(eta_avg or 0.0), 0.0)
                else:
                    # 片内：只累加本片已跑时长。tick 不被调用就不累加，
                    # 所以闲置期间 ETA 不会因墙钟流逝而虚减。
                    chunk_elapsed = float(job.progress.chunk_elapsed or 0.0) + dt
                    eta_avg = float(job.progress.eta_avg or 0.0) or total
                done_disp = base_done
                if eta_avg > 0.0 and chunk_elapsed > 0.0:
                    # 片内平均 RTF 由均值反推（秒/音频秒），比滚动 eff/base_done
                    # 稳定：后者把片间的解码与对齐空档算进分子、分母却不动。
                    rtf_live = eta_avg / real_total
                    if 0.0 < rtf_live < 10.0:
                        done_disp = min(base_done + chunk_elapsed / rtf_live,
                                        real_total)
                frac = min(done_disp / real_total, 1.0)
                rep_total = float(job.progress.repair_total or 0.0)
                # 收尾补跑只看真实进度：插值可能提前把 frac 顶到 1，
                # 用它判断会在最后一片还没跑完时就切到补跑分支
                if base_frac >= 1.0 and rep_total > 0.0:
                    # 收尾补跑段：主片全跑完了，92% 之后就是死等——对齐失败块
                    # 要二分重跑、ASR 失败片要主进程补跑，这段实测能到 106 秒。
                    # 按块数把进度从 BAR_CEIL 推到 BAR_TAIL；没有补跑时
                    # repair_total 恒为 0，根本进不来这个分支。
                    rep_frac = min(max(float(job.progress.repair_done or 0.0)
                                       / rep_total, 0.0), 1.0)
                    pct = prog.BAR_CEIL + (prog.BAR_TAIL - prog.BAR_CEIL) * rep_frac
                    if abs(pct - job.progress.percent) > 1e-6:
                        self._store.update_progress(jid, percent=pct, persist=False,
                                                    eta_seconds=0.0)
                        job = self._get(jid) or job
                    return self._to_dict(job)
                pct = prog.BAR_BASE + (prog.BAR_CEIL - prog.BAR_BASE) * frac
                # 真实进度是权威值，允许回退：曲线早期虚高的值必须被覆盖掉，
                # 否则会重现「只增不减把虚高值锁死」。分片单调推进，回退只发生
                # 在切换瞬间一次。
                if abs(pct - job.progress.percent) > 1e-6:
                    eta = (max((1.0 - frac) * eta_avg, 0.0)
                           if eta_avg > 0 else None)
                    self._store.update_progress(jid, percent=pct, persist=False,
                                                eta_seconds=eta,
                                                chunk_elapsed=chunk_elapsed,
                                                chunk_seen_done=seen,
                                                eta_avg=eta_avg)
                    job = self._get(jid) or job
                return self._to_dict(job)

            # ② 无真实进度时退回时间曲线（模型加载、非分片引擎等）
            # 估算总时长相较上一帧变化超过 20%，说明 duration 从兜底值变成了真实值。
            # 此时必须按新估算重算并允许回退：progress 只增不减的策略会把早期
            # 虚高的进度永久锁死（实测 154 分钟音频卡在 91.9% 长达数十分钟）。
            prev_total = job.progress.est_total or 0.0
            reset = bool(prev_total > 0 and total > 0
                         and abs(total - prev_total) / prev_total > 0.2)

            pct = prog.inference_progress(eff, total, job.progress.percent,
                                         allow_reset=reset)
            eta = max(total - eff, 0.0)
            needs_write = (reset or pct > job.progress.percent
                           or abs(prev_total - total) > 0.5)
            if needs_write:
                # 高频轮询不落盘（见 JobStore.update_progress 的 persist 说明）
                self._store.update_progress(jid, percent=pct, persist=False,
                                            eta_seconds=eta, est_total=total)
                job = self._get(jid) or job
            else:
                job.progress.eta_seconds = eta
        return self._to_dict(job)

    def snapshot(self, job_id: Optional[str] = None) -> dict:
        """只读快照（不推进进度）。轻量：不含结果全文与文件列表。"""
        job = self._get(job_id or self._current)
        return self._to_dict(job) if job else self._empty_snapshot()

    def pick(self, fmt_code: str, job_id: Optional[str] = None):
        """取某格式的 (预览文本, 文件列表)；未命中返回 (None, None)。"""
        job = self._get(job_id or self._current)
        if job is None:
            return None, None
        return fmt.pick_format(self._as_cache(job), fmt_code)

    def has_result(self, job_id: Optional[str] = None) -> bool:
        job = self._get(job_id or self._current)
        return bool(job and job.status is JobStatus.DONE and job.artifacts)

    def reset(self) -> None:
        """回到空闲态（UI 点停止后调用），不删除历史任务。"""
        self._current = None
        self._thread = None

    # ── 内部 ────────────────────────────────────────────
    def _get(self, job_id: Optional[str]) -> Optional[Job]:
        return self._store.get(job_id) if job_id else None

    @staticmethod
    def _sig(source_path: str, options: TranscribeOptions) -> str:
        """任务指纹。必须包含实际生效的模型名。

        前端不传 model_id 时，真正用哪个模型由 models.default_model 决定；
        切换引擎就是改这个配置。旧版指纹不含模型，导致同一文件切到 whisper
        后仍命中千问的缓存，直接返回了别的模型的结果。
        """
        model = (options.model_id
                 or str(get_config().get("models.default_model", "") or "")).strip()
        # 关闭对齐时加标记，避免复用开启对齐（时间轴粒度不同）的旧缓存
        extra = "" if options.align else "noalign"
        return mspec.task_sig(source_path, options.language, options.translate,
                              options.audio_stream_index, extra, model)

    @staticmethod
    def _as_cache(job: Job) -> dict:
        """把 Job 适配成 core.formats 需要的 cache 契约。"""
        return {"files": job.artifacts, "contents": job.contents, "text": job.text}

    @staticmethod
    def _duration(job: Job) -> float:
        return (job.media.duration if job.media else 0.0) or 60.0

    @staticmethod
    def _engine(job: Job) -> str:
        """该任务实际使用的引擎，决定推理速度基准。

        whisper 与千问的 RTF 相差 2~3 倍（0.2~0.3 对 0.66），
        用同一系数估算会让千问任务的进度提前贴顶。
        判定口径与 job_runner、前端一致：统一走 engine_of_model。
        """
        from app.services.engine_service import engine_of_model

        name = (job.options.model_id
                or str(get_config().get("models.default_model", "") or ""))
        return engine_of_model(name)

    @staticmethod
    def _measured_rtf(job: Job, engine: str):
        """该引擎+模型的实测 RTF 中位数；无样本返回 None（调用方退回常量）。

        用「模型名」而不是只用引擎做键：同为 whisper，tiny 与 large-v3-turbo
        的速度能差几倍，混在一起取中位数没有意义。
        """
        try:
            from app.infra import rtf_stats

            name = (job.options.model_id
                    or str(get_config().get("models.default_model", "") or ""))
            return rtf_stats.rtf_for(engine, name)
        except Exception:                   # noqa: BLE001 - 估速失败不该影响进度推进
            return None

    @staticmethod
    def _effective(job: Job) -> float:
        """推理有效时长。

        基准取 infer_started_at（推理段起点），不是 started_at（任务总起点）——
        否则转码耗时会被算进推理曲线，进度一进推理阶段就虚高。
        """
        p = job.progress
        base = p.infer_started_at or p.started_at or time.time()
        return max(time.time() - base, 0.0)

    def _to_dict(self, job: Job) -> dict:
        p = job.progress
        return {
            "job_id": job.id,
            "status": job.status.value,
            "percent": round(p.percent, 1),
            "detail": p.detail or "",
            "elapsed": round(job.elapsed, 1),
            "eta": round(p.eta_seconds or 0.0, 1),
            "error": job.error,
            "terminal": job.is_terminal,
            "active": job.status in _ACTIVE,
            "has_result": bool(job.status is JobStatus.DONE and job.artifacts),
            "formats": sorted(job.artifacts.keys()),
            "duration": round(job.media.duration, 1) if job.media else 0.0,
            "source_note": self._source_note(job),
            # 任务真正用的推理硬件，供快照出口按界面语言重算来源标注
            "source_device": (job.device or "").strip(),
            # 该任务真正用的引擎与模型，与站点当前配置比对时用
            "engine": self._engine(job),
            "model_id": (job.options.model_id
                         or str(get_config().get("models.default_model", "") or "")).strip(),
            # 真实起止：started_at 取任务总起点（含转码），finished_at 只在终态有值
            "started_at": round(p.started_at or 0.0, 3),
            "finished_at": round(job.finished_at or 0.0, 3),
            **self._device_fields(),
        }

    @staticmethod
    def _source_note(job: Job) -> str:
        """结果来源标注，与 txt 顶部那行同源，供界面加粗展示。

        只在任务完成且有文本时生成，避免未转写时显示一句「未知模型」。
        """
        if job.status is not JobStatus.DONE or not job.text:
            return ""
        from app.core import formats as fmt
        from app.services.engine_service import engine_of_model

        return fmt.source_header(engine_of_model(job.options.model_id or ""),
                                 job.options.model_id, job.device or "")

    @staticmethod
    def _device_fields() -> dict:
        """当前推理硬件。只在推理阶段有值，供进度卡片如实显示。"""
        from app.infra import runtime_state

        return runtime_state.get_device()

    @staticmethod
    def _empty_snapshot() -> dict:
        return {
            "job_id": None, "status": JobStatus.IDLE.value, "percent": 0.0,
            "detail": "", "elapsed": 0.0, "eta": 0.0,
            "error": None, "terminal": False, "active": False,
            "has_result": False, "formats": [], "duration": 0.0,
            "kind": "", "cores": 0, "threads": 0, "backend": "",
            "source_note": "", "source_device": "",
            "engine": "", "model_id": "",
            "started_at": 0.0, "finished_at": 0.0,
        }


# 进程内单例：UI 与后续的批量/实时模块共用同一份任务视图
_shared: Optional[TranscribeService] = None


def get_service() -> TranscribeService:
    global _shared
    if _shared is None:
        _shared = TranscribeService()
    return _shared
