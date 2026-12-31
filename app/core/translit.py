# -*- coding: utf-8 -*-
"""可疑汉字串发现（术语固化的第 3 层：L3）。

链路位置（见「术语固化-更优方案研究」第 4 节）：
    ASR 原始转写 → ①瘦身提示词 → ②_glossary_pass → ③本模块找可疑串
    → ④LLM 反向解析 → ⑤高置信改写 + 写回 aliases → ⑥_termfix_pass
    → ⑦_glossary_pass 锁一致性 → 替换页展示

本模块只做「筛」，不做判断：把「词典里没有、又可能真是英文术语音译」的汉字串
捞出来，交给 termlearn_service 的 LLM 反向解析。漏掉的串后面没有任何机会被修，
所以这里宁宽勿窄；误报由 L4 的 LLM 判定 + 读音阈值回收。

筛选口径：
  1. 分词后取词（jieba 精确模式）。滑动窗口不行——中文没有词边界，
     3~8 字窗口会把整句切成「我们这次用了」这种噪音。
  2. 词频为 0（词典未收录）才是候选。jieba 里的「氛围」「编程」有词频，
     不会被当可疑串；音译自造的「柯丁」「瑞格」词频为 0，正好被捞出。
  3. 证据分级：邻近 ±20 字有 ASCII 英文，或与词表里某个英文术语读音相近
     → strong（优先送 LLM）；只有重复出现 → weak（预算不够可跳过）。

读音工具另供 L4 做硬校验：LLM 给出的英文术语必须与被改写的汉字串读音相近，
否则只进「待确认」而不自动改写。
"""

from __future__ import annotations

import re
from typing import Iterable, Optional

try:                                    # 可选依赖：缺失时降级为窗口 + 常用词切分
    from pypinyin import Style, lazy_pinyin
    _HAS_PINYIN = True
except Exception:                       # noqa: BLE001
    _HAS_PINYIN = False

try:
    import jieba
    _HAS_JIEBA = True
except Exception:                       # noqa: BLE001
    _HAS_JIEBA = False

#: 兜底窗口（无分词器时用）
MIN_RUN = 3
MAX_RUN = 8
#: 词的合理长度（含两字音译，如「派森」「沃克」）
MIN_WORD = 2
MAX_WORD = 8

_CJK_WORD_RE = re.compile(r"^[\u4e00-\u9fff]+$")
_LATIN_RE = re.compile(r"[A-Za-z][A-Za-z0-9+#.\-]{0,}")
_SYL_RE = re.compile(r"[a-z0-9]+")
_ONSET_RE = re.compile(r"^(zh|ch|sh|[bpmfdtnlgkhjqxrzcsyw])")

#: 虚词/语气词收尾或起头的串不算术语候选
_STOP_TAIL = set("的了呢吧吗啊呀嘛哦啦着过们么这那和与及或是就都也还又把被给对从个些")

#: jieba 常把音译词和紧跟的动词黏成一个新词（「柯丁来开发」→「柯丁来」），
#: 尾巴是这些常用单字时先剥掉再判词频
_TAIL_STRIP = set("来说做用是的了去做会要就把给对从在")

#: 词频低于该值视为「词典基本不认识」，进候选。jieba 里「瑞格」词频 4，
#: 「氛围」689 —— 阈值卡在中间正好把低频怪词和正常词分开
DEFAULT_MAX_FREQ = 6

#: 无分词器时的兜底常用词表
_COMMON_WORDS = set("""
我们 你们 他们 她们 它们 咱们 大家 自己 别人 人家 各位 每个 这个 那个 这些 那些 这里 那里
这样 那样 这种 那种 怎么 怎样 什么 多么 多少 几个 一些 一样 一起 一直 一定 一般 一边
现在 以前 以后 之前 之后 当时 刚才 马上 立刻 已经 曾经 正在 将要 终于 忽然 突然 逐渐
今天 明天 昨天 今年 明年 去年 上午 下午 晚上 中午 早上 时间 时候 分钟 小时 星期 月份
可以 能够 需要 应该 必须 想要 希望 觉得 认为 知道 明白 理解 记住 忘记 注意 小心 担心
很多 不少 众多 大量 少量 部分 全部 整个 其他 其它 另外 反正 到底 究竟 上面 下面 里面
外面 前面 后面 左边 右边 中间 旁边 附近 周围 内部 外部 工作 项目 产品 需求 功能 问题
情况 内容 信息 数据 文件 文档 文章 报告 方案 计划 目标 结果 公司 团队 部门 领导 同事
客户 用户 学生 老师 朋友 家庭 孩子 父母 男人 女人 开始 结束 完成 继续 停止 暂停 恢复
改变 修改 增加 减少 提高 降低 加强 优化 调整 处理 解决 发现 出现 发生 存在 包含 属于
变成 成为 形成 产生 造成 导致 影响 决定 选择 判断 分析 第一 第二 第三 最后 首先 其次
然后 接着 总结 总之 因此 所以 但是 可是 不过 而且 并且 虽然 尽管 如果 假如 除非 只要
只有 无论 不管 即使 因为 由于 为了 关于 对于 根据 按照 通过 非常 特别 十分 相当 比较
稍微 有点 更加 最为 最好 真正 实际 基本 主要 重要 关键 核心 双方 对方 之间 期间 过程
阶段 步骤 环节 流程 东西 事情 事件 事实 现象 特点 特色 优点 缺点 优势 劣势 机会 风险
挑战 困难 压力 能力 水平 质量 效率 速度 成本 价格 价值 意义 作用 效果 成果 经验 教训
方法 方式 手段 工具 平台 系统 软件 硬件 网络 电脑 手机 屏幕 键盘 鼠标 目录 路径 版本
界面 页面 按钮 菜单 窗口 图标 设置 配置 参数 选项 默认 自定义 输入 输出 显示 隐藏 打开
关闭 保存 删除 复制 粘贴 撤销 账号 密码 登录 注册 下载 上传 安装 卸载 更新 升级 启动
运行 重启 连接 断开 视频 音频 图片 声音 文字 字幕 语言 中文 英文 日语 翻译 识别 转换
格式 编码 解析 会议 讨论 分享 汇报 沟通 交流 表达 说明 介绍 解释 描述 提问 回答 回复
反馈 建议 意见 观点 学习 知识 课程 教学 培训 考试 分数 成绩 论文 研究 实验 理论 实践
案例 示例 例子 场景 生活 健康 医院 医生 药物 治疗 身体 运动 锻炼 睡觉 休息 吃饭 喝水
天气 温度 季节 环境 上班 下班 加班 工资 收入 支出 消费 购买 支付 订单 快递 物流 库存
生产 制造 销售 服务
""".split())

_COMMON_CHARS = set("我你他她它们的了着过吧吗呢啊呀嘛哦这那哪是不有在和与就都也还又把被给对从"
                    "上下前后里外中个些点儿一二三四五六七八九十百千万两几多小大多少来去说做用")

#: 高频字集合：整串都由这些字组成的基本是日常短语（「很好」「这样说」），
#: 词典未必收录（jieba 里「很好」词频就是 0），只能靠字形分布再拦一遍。
#: 音译词几乎总带生僻字（柯丁、瑞格、派森），不会被这条误杀。
_HIGH_FREQ_CHARS = _COMMON_CHARS | set(
    "很非常好多少高低快慢新旧难易真假对错长短远近早晚刚正已经曾将要会能可该应必须需"
    "想希望觉得知道明白看听说读写走跑站坐想爱恨怕累忙闲冷热干净漂亮差强厉害棒糟糕"
    "事情东西时候地方样子办法问题情况内容意思结果原因条件方向目标计划工作生活学习"
    "公司团队部门领导同事客户用户朋友家人父母孩子男女老少年月日周天钟秒刻分时间"
    "次回遍趟场项条款段落句子文字语句词语音中文英文数字代码程序软件硬件系统"
    "网络电脑手机屏幕键盘鼠标文件目录路径版本界面页面按钮菜单窗口图标设置配置参数"
    "大家自己别人各位每个那个哪些怎样什么为什么如何这样那样这种那种一些一样一直"
    "开始结束完成继续停止暂停恢复变化改进增加减少提高降低加强优化调整处理解决问题"
    "第一第二第三最后首先其次然后接着总结总之因此所以但是可是不过而且并且虽然如果"
    "因为由于为了关于对于根据按照通过与否是否可能应该可以需要值得确实实在真的更是"
    "主要重要关键核心基本实际真正最好更加稍微有点比较相当特别十分非常尤其其中另外"
    "之间期间过程阶段步骤环节流程双方对方整体部分全部整个其他其它上下左右前后内外"
    "没不要别非无未不能不会没有并不不是就是还有还是而且或者以及同时而是就是才刚又"
    "请谢谢您咱俺您咱俩您们大家各自本每某各该此彼其之乎者也已矣焉哉")


# ── 读音工具 ───────────────────────────────────────────
def _syllables(text: str) -> list[str]:
    """汉字 → 无声调拼音音节。"""
    if not _HAS_PINYIN or not text:
        return []
    out: list[str] = []
    try:
        for chunk in lazy_pinyin(text, style=Style.NORMAL, errors=lambda x: [x]):
            out.extend(_SYL_RE.findall(str(chunk).lower()))
    except Exception:                   # noqa: BLE001 - 转拼音失败不影响主流程
        return []
    return out


def pinyin_of(text: str) -> str:
    """汉字串的无声调拼音（连写，便于日志与界面展示）。"""
    return "".join(_syllables(text))


def _onset(syl: str) -> str:
    m = _ONSET_RE.match(syl or "")
    return m.group(1) if m else (syl or "")[:1]


def skeleton(text: str) -> str:
    """汉字串的声母骨架（「瑞格」→ rg）。"""
    return "".join(_onset(s) for s in _syllables(text))


_VOWELS = set("aeiouy")


def _fold_latin(word: str) -> str:
    """英文音形归一：把同一个音的不同拼法收敛到同一组辅音。

    coding 的 c 发 /k/、city 的 c 发 /s/、ph 发 /f/、ck 发 /k/——不归一的话
    「柯丁」(kd) 和 coding(cdng) 会因为 c 与 k 不同而被判成不相似。
    """
    w = "".join(re.findall(r"[a-z]", (word or "").lower()))
    w = re.sub(r"c(?=[eiy])", "s", w)               # city → siti
    w = w.replace("ch", "\x01")                     # 先钉住 ch，别被后面的 c→k 吃掉
    w = w.replace("ph", "f").replace("th", "t")
    w = w.replace("sh", "\x02").replace("ck", "k")
    w = w.replace("qu", "kw").replace("x", "ks")
    w = w.replace("z", "s").replace("c", "k")
    return w.replace("\x01", "c").replace("\x02", "s")


def latin_skeleton(word: str) -> str:
    """英文术语的辅音骨架（reg → rg，coding → kdng）。"""
    return "".join(c for c in _fold_latin(word) if c not in _VOWELS)


def _lev(a: str, b: str) -> int:
    if a == b:
        return 0
    if not a or not b:
        return max(len(a), len(b))
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1,
                           prev[j - 1] + (0 if ca == cb else 1)))
        prev = cur
    return prev[-1]


def _is_subsequence(short: str, long_: str) -> bool:
    it = iter(long_)
    return all(ch in it for ch in short)


def read_alike(cjk: str, latin: str) -> float:
    """汉字串与英文术语的读音相似度（0~1），用于 L4 的硬校验。

    口径：汉字取拼音声母骨架，英文取辅音骨架。相等 1.0；互为子序列 0.85；
    其余按编辑相似度折算。最后按两侧长度比例打折——声母骨架太短时会和
    很多英文撞车（「张三」zhs 与 IaaS 的 s），不打折会把这些当强证据。
    只做粗筛，复核仍靠 LLM。
    """
    sk = skeleton(cjk)
    lb = latin_skeleton(latin)
    if not sk or not lb:
        return 0.0
    if sk == lb:
        base = 1.0
    elif _is_subsequence(sk, lb) or _is_subsequence(lb, sk):
        base = 0.85
    else:
        base = max(0.0, 1.0 - _lev(sk, lb) / max(len(sk), len(lb)))
    short, long_ = sorted((len(sk), len(lb)))
    if short <= 1:
        factor = 0.4
    else:
        factor = 0.6 + 0.4 * (short / max(long_, 1))
    return round(base * factor, 3)


# ── 分词 ───────────────────────────────────────────────
def _merge_singles(tokens: list) -> list:
    """把被切成单字的连续汉字重新拼成候选。

    jieba 对未登录词不总能合并（「瑞格」常被切成「瑞」「格」两个单字），
    这类词按单字过滤就永远看不见。只在「孤立短串」上做合并——一段连续单字
    长度不超过 4 时才拼，长段说明整句没有词边界，拼出来全是噪音。
    """
    extra: list = []
    run: list = []

    def flush() -> None:
        nonlocal run
        if MIN_WORD <= len(run) <= 4:
            size = len(run)
            word = "".join(t[0] for t in run)
            extra.append((word, run[0][1], run[-1][2]))
            if size > MIN_WORD:
                for i in range(size - MIN_WORD + 1):
                    chunk = run[i:i + MIN_WORD]
                    extra.append(("".join(t[0] for t in chunk),
                                  chunk[0][1], chunk[-1][2]))
        run = []

    for tok in tokens:
        if len(tok[0]) == 1 and _CJK_WORD_RE.match(tok[0]):
            run.append(tok)
            if len(run) > 4:
                run = []
        else:
            flush()
    flush()
    return extra


def _cjk_windows(text: str, bounds: Optional[set] = None) -> list[tuple]:
    """连续中文字符串的 2~4 字滑动窗口，补回被 jieba 切碎的音译串。

    bounds 是 jieba 切分得到的边界点集合：窗口起止都落在边界上，
    才不会切出「脑力劳」「识库」这类跨词碎片。
    """
    out: list[tuple] = []
    for m in re.finditer(r"[\u4e00-\u9fff]{%d,}" % MIN_WORD, text):
        run, base = m.group(0), m.start()
        for size in range(MIN_WORD, min(4, MAX_WORD) + 1):
            for i in range(0, len(run) - size + 1):
                s, e = base + i, base + i + size
                if bounds is not None and (s not in bounds or e not in bounds):
                    continue
                out.append((run[i:i + size], s, e))
    return out


def _merge_phrase(word: str) -> bool:
    """两个以上成词片段拼起来的串（模型选型、交互逻辑）是正常中文短语。

    音译被 jieba 切碎时总会留下单字残片（维|布扣|丁），所以只要出现单字
    片段就不判为正常短语。
    """
    if not _HAS_JIEBA:
        return _segmentation_ok(word)
    try:
        parts = [p for p in jieba.lcut(word) if p and p.strip()]
    except Exception:                   # noqa: BLE001
        return _segmentation_ok(word)
    if len(parts) < 2:
        return False
    if any(len(p) == 1 for p in parts):
        return False
    return all(_word_freq(p) > 0 for p in parts)


def _words(text: str) -> list[tuple]:
    """返回 [(词, 起, 止)]。优先 jieba 精确模式，再补连续中文窗口。"""
    if _HAS_JIEBA:
        try:
            jieba.initialize()
            tokens = [(w, s, e) for w, s, e in jieba.tokenize(text)
                      if w and w.strip()]
            bounds = {0, len(text)}
            for _, s, e in tokens:
                bounds.add(s)
                bounds.add(e)
            return tokens + _merge_singles(tokens) + _cjk_windows(text, bounds)
        except Exception:               # noqa: BLE001 - 分词失败退到窗口
            pass
    return [(m.group(0), m.start(), m.end())
            for m in re.finditer(r"[\u4e00-\u9fff]{%d,%d}" % (MIN_RUN, MAX_RUN), text)]


def _word_freq(word: str) -> int:
    """词典词频；0 表示词典未收录（音译自造词正是这种）。"""
    if not _HAS_JIEBA:
        return 0 if not _segmentation_ok(word) else 100
    try:
        return int(jieba.get_FREQ(word) or 0)
    except Exception:                   # noqa: BLE001
        return 0


def _segmentation_ok(run: str) -> bool:
    """兜底：能否用内置常用词表把整串切完（能切完就是正常中文）。"""
    n = len(run)
    reachable = [False] * (n + 1)
    reachable[0] = True
    for i in range(n):
        if not reachable[i]:
            continue
        for size in (1, 2, 3):
            j = i + size
            if j > n:
                break
            piece = run[i:j]
            if size == 1 and piece in _COMMON_CHARS:
                reachable[j] = True
            elif size > 1 and piece in _COMMON_WORDS:
                reachable[j] = True
    return reachable[n]


# ── 候选发现 ───────────────────────────────────────────
def _contexts(text: str, start: int, end: int, width: int = 20) -> str:
    return text[max(0, start - width):min(len(text), end + width)].replace("\n", " ")


def _has_latin_near(text: str, start: int, end: int, width: int = 6) -> bool:
    """紧邻位置有没有拉丁字母。宽度必须小，否则中英混说的句子处处命中。"""
    left = text[max(0, start - width):start]
    right = text[end:min(len(text), end + width)]
    return bool(_LATIN_RE.search(left) or _LATIN_RE.search(right))


def _in_dict(word: str) -> bool:
    """jieba 词典里有没有这个词。有就是正常中文，哪怕词频很低。"""
    if not _HAS_JIEBA:
        return _segmentation_ok(word)
    try:
        return jieba.get_FREQ(word) is not None
    except Exception:                   # noqa: BLE001
        return False


def _normal_phrase(word: str) -> bool:
    """能用 jieba 切成两个以上正常词，说明是日常中文短语，不是音译自造词。"""
    if not _HAS_JIEBA:
        return _segmentation_ok(word)
    try:
        parts = [p for p in jieba.lcut(word) if p and p.strip()]
    except Exception:                   # noqa: BLE001
        return _segmentation_ok(word)
    if len(parts) < 2:
        return False
    return all((len(p) == 1 and p in _COMMON_CHARS) or _word_freq(p) > 0
               for p in parts)


def _known_surface(entries: Optional[Iterable]) -> set:
    """词表里已经认识的所有写法（canonical / aliases / variants）。"""
    known: set = set()
    for e in (entries or []):
        canon = getattr(e, "canonical", "") or ""
        if canon:
            known.add(canon.lower())
        for field in ("aliases", "variants"):
            for v in (getattr(e, field, ()) or ()):
                if v:
                    known.add(str(v).lower())
    return known


def find_candidates(segments: list,
                    entries: Optional[Iterable] = None,
                    min_count: int = 2,
                    limit: int = 40,
                    max_freq: int = DEFAULT_MAX_FREQ) -> list[dict]:
    """扫描全部段落，返回可疑汉字串候选（按证据强弱排序）。

    segments 元素只需有 .text 属性（Job 的 Segment）。
    entries 是词表条目，已收录的写法不再重复学习。
    返回 [{find, count, level, score, guess, pinyin, contexts, seg_indexes, latin_near}]
    """
    known = _known_surface(entries)
    latin_pool = sorted({str(getattr(e, "canonical", "") or "")
                         for e in (entries or []) if getattr(e, "canonical", "")})
    bucket: dict = {}
    for idx, seg in enumerate(segments or []):
        text = getattr(seg, "text", "") or ""
        if len(text) < MIN_WORD:
            continue
        for word, start, end in _words(text):
            if not (MIN_WORD <= len(word) <= MAX_WORD):
                continue
            if not _CJK_WORD_RE.match(word):
                continue
            # 剥掉黏上来的动词尾巴再判词频（「柯丁来」→「柯丁」）
            if len(word) > MIN_WORD and word[-1] in _TAIL_STRIP:
                trimmed = word[:-1]
                if _word_freq(trimmed) < max_freq:
                    word, end = trimmed, end - 1
            if not (MIN_WORD <= len(word) <= MAX_WORD):
                continue
            key = word.lower()
            if key in known:
                continue
            if word[-1] in _STOP_TAIL or word[0] in _STOP_TAIL:
                continue
            if all(ch in _HIGH_FREQ_CHARS for ch in word):
                continue                # 全是高频字的日常短语，不是术语
            if len(word) < 3:
                continue                # 两字串误报率太高，收益不抵噪声
            if _word_freq(word) >= max_freq:
                continue                # 词典认识：正常中文
            if _in_dict(word):
                continue                # 词典收录的低频词（碳水、丧尸）也是正常中文
            item = bucket.get(key)
            if item is None:
                item = bucket[key] = {"find": word, "count": 0, "contexts": [],
                                      "seg_indexes": [], "latin_near": False,
                                      "score": 0.0, "guess": ""}
            item["count"] += 1
            if idx not in item["seg_indexes"] and len(item["seg_indexes"]) < 8:
                item["seg_indexes"].append(idx)
            if len(item["contexts"]) < 3:
                ctx = _contexts(text, start, end)
                if ctx not in item["contexts"]:
                    item["contexts"].append(ctx)
            if not item["latin_near"]:
                item["latin_near"] = _has_latin_near(text, start, end)

    out: list[dict] = []
    for item in bucket.values():
        run = item["find"]
        best, best_word = 0.0, ""
        for word in latin_pool:
            sim = read_alike(run, word)
            if sim > best:
                best, best_word = sim, word
        item["score"] = round(best, 3)
        # 读音相近只认「骨架够长且分数很高」的情况：两字词与缩写英文撞车太多
        strong_by_sound = (best >= 0.9 and len(run) >= 4
                           and bool(item["latin_near"])
                           and not _in_dict(run))
        item["guess"] = best_word if strong_by_sound else ""
        # 罕用字占比：音译串几乎全是低频字，日常短语一般只有一个非高频字
        rare = sum(1 for ch in run if ch not in _HIGH_FREQ_CHARS) / len(run)
        # 强候选：紧邻拉丁字母、词典里没有这个串、且基本由罕用字组成
        strong = (bool(item["latin_near"]) and not _in_dict(run)
                  and not _merge_phrase(run)
                  and rare >= 0.8 and item["count"] >= 2) or strong_by_sound
        if not strong:
            # 纯中文串、跨词粘连窗口（包括你、告诉你）一律不进清单：
            # 宁可少而准，漏掉的音译可以靠词表手工补
            continue
        item["level"] = "strong" if strong else "weak"
        item["pinyin"] = pinyin_of(run)
        out.append(item)

    out.sort(key=lambda x: (0 if x["level"] == "strong" else 1,
                            -x["score"], -x["count"], x["find"]))
    # 同一串的碎片（维布 / 布扣 / 维布扣 / 维布扣丁）合成最长形态，别都列出来
    kept: list[dict] = []
    for item in sorted(out, key=lambda x: -len(x["find"])):
        if any(item["find"] in k["find"] for k in kept):
            continue
        kept.append(item)
    kept.sort(key=lambda x: (0 if x["level"] == "strong" else 1,
                             -x["score"], -x["count"], x["find"]))
    return kept[:max(1, limit)]


def variant_forms(found: str, canonical: str) -> list[str]:
    """写回词表用的变体形态：原文与去空格版本，去掉与规范形重复的。"""
    forms: list[str] = []
    for v in (found, (found or "").replace(" ", "")):
        v = (v or "").strip()
        if v and v != canonical and v not in forms:
            forms.append(v)
    return forms
