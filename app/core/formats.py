"""转写结果的格式派生（纯函数，无 IO 依赖、无全局状态）。

所有输出格式都由同一份 segments / text / json 派生，因此“文本精校”一旦作用于
segments，五种格式同步重建（见 PLAN F9）。

本模块属于 core 层：禁止 import gradio 或任何业务/基础设施模块。
"""
import json
import os
import tempfile


def _fmt_t(t: float) -> str:
    h = int(t // 3600)
    m = int((t % 3600) // 60)
    s = int(t % 60)
    ms = int(round((t - int(t)) * 1000))
    if ms == 1000:
        ms = 999
    return f"{h:02}:{m:02}:{s:02},{ms:03d}"


def to_srt(segs) -> str:
    lines = []
    for i, seg in enumerate(segs, 1):
        lines.append(str(i))
        lines.append(f"{_fmt_t(seg['start'])} --> {_fmt_t(seg['end'])}")
        lines.append((seg.get("text") or "").strip())
        lines.append("")
    return "\n".join(lines)


def to_vtt(segs) -> str:
    lines = ["WEBVTT", ""]
    for seg in segs:
        lines.append(
            f"{_fmt_t(seg['start']).replace(',', '.')} --> {_fmt_t(seg['end']).replace(',', '.')}"
        )
        lines.append((seg.get("text") or "").strip())
        lines.append("")
    return "\n".join(lines)


def _write_tmp(content: str, suffix: str, base=None, out_dir=None) -> str:
    """把内容写入文件并返回路径。base 用于保持可读的文件名前缀。

    out_dir 给定时写入该目录并使用稳定文件名（同 base 会被覆盖重建），
    用于把产物持久化到 data/jobs/<id>/output/ 下，避免系统临时目录被清理后
    job.json 里记录的历史产物路径集体失效。未给 out_dir 时退回系统临时文件，
    保持 core 层无路径依赖（本模块不 import infra，路径由 services 传入）。
    """
    if out_dir:
        os.makedirs(out_dir, exist_ok=True)
        p = os.path.join(out_dir, (base or "transcript") + suffix)
        with open(p, "w", encoding="utf-8") as f:
            f.write(content)
        return p
    prefix = (base or "whisper") + "_"
    fd, p = tempfile.mkstemp(suffix=suffix, prefix=prefix)
    os.close(fd)
    with open(p, "w", encoding="utf-8") as f:
        f.write(content)
    return p


def source_header(engine: str, model: str, device: str = "",
                  localized: bool = False) -> str:
    """来源标注。engine 传 whisper / crispasr，device 传 cpu / gpu。

    默认写进 .txt 首行，不进 contents["text"]：界面预览与文本精校都基于纯正文，
    混入这行会让用户替换规则误命中它。localized=True 时按界面语言输出，
    只给界面展示用，落盘产物一律保持原样，跟随任务自身语言。
    """
    label = {"whisper": "Whisper", "crispasr": "CrispASR"}.get(engine, engine or "")
    name = (model or "").strip()
    hw = {"cpu": "CPU", "gpu": "GPU"}.get((device or "").lower(), "")
    if localized:
        from app import i18n

        label = label or i18n.t("未知")
        name = name or i18n.t("未知模型")
        if hw:
            return i18n.t("本结果由 {label} 引擎使用 {name} 模型经 {hw} 推理所得",
                          label=label, name=name, hw=hw)
        return i18n.t("本结果由 {label} 引擎使用 {name} 模型转写所得",
                      label=label, name=name)
    label = label or "未知"
    name = name or "未知模型"
    tail = f"经 {hw} 推理所得" if hw else "转写所得"
    return f"本结果由 {label} 引擎使用 {name} 模型{tail}"


def to_paragraphs(segments, fallback: str = "") -> str:
    """把分段拼成一行一段的正文，供 txt / json 落盘。

    转写结果是按句或按字幕段切好的，直接 ''.join 会挤成一整块，
    几十万字的文件根本没法读。这里保持原始分段边界，每段一行。
    没有分段时退回整段文本（例如只拿到纯 text 的历史缓存）。
    """
    lines: list[str] = []
    for s in segments or []:
        t = (s.get("text") if isinstance(s, dict) else getattr(s, "text", "")) or ""
        t = t.strip()
        if t:
            lines.append(t)
    if lines:
        return "\n".join(lines)
    return fallback or ""


def build_all_formats(cache: dict, base_name=None, out_dir=None,
                      header: str = "") -> int:
    """★ 一次转写 → 生成【全部】输出格式并写入 cache['files']/['contents']。

    此后切换输出格式只需从缓存取，绝不重新调用 whisper-server。返回生成的格式数量。
    cache 必须由调用方显式传入（无全局状态）。
    out_dir 见 _write_tmp：services 层传 data/jobs/<id>/output 以持久化产物。
    header 非空时只加到 .txt 顶部，其余格式保持纯内容。
    txt 与 json 使用按段换行的正文；contents["text"] 仍是拼接原文，
    因为界面预览与文本精校都按原文处理。
    """
    text = cache.get("text") or ""
    segs = cache.get("segments") or []
    raw = cache.get("json") or {}
    base = base_name or "transcript"
    body = to_paragraphs(segs, text)

    srt_c = to_srt(segs) if segs else text
    vtt_c = to_vtt(segs) if segs else text
    json_c = json.dumps({"text": body}, ensure_ascii=False, indent=2)
    vjson_c = json.dumps(raw, ensure_ascii=False, indent=2)

    txt_c = f"{header}\n{body}" if header else body
    p_txt = _write_tmp(txt_c, ".txt", base, out_dir)
    p_srt = _write_tmp(srt_c, ".srt", base, out_dir)
    p_vtt = _write_tmp(vtt_c, ".vtt", base, out_dir)
    p_json = _write_tmp(json_c, ".json", base, out_dir)
    p_vjson = _write_tmp(vjson_c, ".verbose.json", base, out_dir)

    cache["files"] = {
        "text": [p_txt],
        "srt": [p_srt],
        "vtt": [p_vtt],
        "json": [p_json],
        # 详细 JSON 打包：原始 JSON + 纯文本 + 字幕，供查看文件一次拿到全套
        "verbose_json": [p_vjson, p_txt, p_srt],
    }
    cache["contents"] = {
        "text": text,
        "srt": srt_c,
        "vtt": vtt_c,
        "json": json_c,
        "verbose_json": vjson_c,
    }
    return len(cache["files"])


def pick_format(cache: dict, fmt_code: str):
    """★ 从缓存取指定格式，返回 (预览文本, [文件路径])。缓存未命中返回 (None, None)。"""
    files = (cache.get("files") or {}).get(fmt_code)
    if not files:
        return None, None
    # 校验文件仍存在（临时目录可能被清理）
    alive = [p for p in files if os.path.exists(p)]
    if not alive:
        return None, None
    content = (cache.get("contents") or {}).get(fmt_code) or (cache.get("text") or "")
    return content, alive


def cache_valid(cache: dict, sig=None) -> bool:
    """缓存是否可用；给定 sig 时还要求指纹一致。"""
    if not (cache.get("files") and cache.get("text") is not None):
        return False
    if sig is not None and cache.get("sig") != sig:
        return False
    return any(os.path.exists(p) for lst in cache["files"].values() for p in lst)
