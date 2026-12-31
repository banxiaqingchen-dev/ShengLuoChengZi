"""模型与任务的规格/指纹（纯函数，无 IO）。core 层：禁止 import gradio。"""
import os


def task_sig(audio_file: str, lang_code: str, do_translate: bool,
             audio_stream_index: int = 0, extra: str = "",
             model: str = "") -> str:
    """转写任务指纹：同一音频 + 同一模型 + 同一参数 → 结果可复用。

    指纹 = 绝对路径 | 大小-修改时间 | 语言 | 是否翻译 | 音轨索引 | 模型 | 额外标记
    音轨索引必须纳入：F3 多音轨视频（如双语 mkv）选不同音轨得到的是不同文案，
    若漏掉它，切音轨会错误复用另一音轨的缓存结果。
    model 必须纳入：换引擎或换模型后结果完全不同，漏掉它会直接复用别的模型
    的输出，表现为「切到 whisper 却拿到千问的结果」。
    extra 用于区分「同参数但产物不同」的开关，例如千问的强制对齐：
    关掉对齐后时间轴粒度不同，不能复用开启时的缓存。
    """
    try:
        st = os.stat(audio_file)
        stamp = f"{st.st_size}-{int(st.st_mtime)}"
    except OSError:
        stamp = "0-0"
    sig = (f"{os.path.abspath(audio_file)}|{stamp}|{lang_code}|"
           f"{bool(do_translate)}|{int(audio_stream_index)}|{model}")
    return f"{sig}|{extra}" if extra else sig
