"""文本精校提示词拼装（纯函数，不发请求、不落盘）。

分层：本模块只负责把段落、档位、术语保护清单拼成 messages 的文本部分；
编排、校验、落盘在 services/polish_service 里。
"""
from __future__ import annotations

from typing import Any, Iterable, Mapping, Sequence

from app.core import prompt_guard as PG
from app.core import prompt_params as PPM
from app.core import prompt_vault as _vault

__all__ = [
    "LEVELS", "LEVEL_LABELS", "POLISH_SYSTEM", "FILLER_WORDS",
    "level_label", "system_prompt", "level_rules", "seg_text",
    "build_polish_user", "build_polish_retry_user",
]

# 三档强度。key 走接口与落盘，label 只上界面。
LEVELS: dict[str, str] = {
    "light": "只删纯语气词与结巴重复，其余一律不动",
    "standard": "删语气词、口头禅、无意义寒暄、口水话，自我纠正保留后半句",
    "strong": "在标准基础上合并段内重复重述、补全省略成分，让句子读得通",
}
LEVEL_LABELS: dict[str, str] = {"light": "轻度", "standard": "标准", "strong": "强化"}
DEFAULT_LEVEL = "standard"

# 删词统计用的词表。只用于报告里的「删掉多少语气词」，
# 不参与提示词，也不做强制删除：真正删什么由模型判断。
FILLER_WORDS: tuple[str, ...] = (
    "嗯", "啊", "呃", "哦", "唉", "诶", "欸", "哎",
    "这个", "那个", "就是", "然后", "所以", "其实", "基本上",
    "对吧", "是吧", "你知道", "就是说", "怎么说呢", "反正",
    "好的", "行吧", "那么",
)


def level_label(level: str) -> str:
    return LEVEL_LABELS.get((level or "").strip(), LEVEL_LABELS[DEFAULT_LEVEL])


def seg_text(seg: Any) -> str:
    """取段落正文，兼容 dataclass 与 dict。"""
    if isinstance(seg, dict):
        return str(seg.get("text") or "").strip()
    return str(getattr(seg, "text", "") or "").strip()


POLISH_SYSTEM = _vault.body("polish_system")


def system_prompt(params: Mapping[str, Any] | None = None) -> str:
    """精校系统提示词：正文 + 参数附录 + 数据边界条款。"""
    body = POLISH_SYSTEM.strip()
    extra = PPM.overlay("polish", params)
    return PG.harden(f"{body}\n\n{extra}" if extra else body)


def level_rules(level: str) -> str:
    """取某档的清理规则正文，档位非法回落标准档。"""
    key = level if level in LEVELS else DEFAULT_LEVEL
    body = _vault.body("polish_level_" + key).strip()
    if body:
        return body
    return _vault.body("polish_level_" + DEFAULT_LEVEL).strip()

def _term_block(terms: Sequence[str]) -> str:
    """术语保护清单：数量有上限，塞太多模型反而开始改写它们。"""
    items = [t for t in dict.fromkeys(str(x).strip() for x in terms) if t][:60]
    if not items:
        return ""
    return "\n【术语保护清单】以下词出现时必须逐字保留，不改写、不翻译、不同义替换：\n" + " / ".join(items)


# 英文原形校准的附带任务（合并方案 A）：不另起一次全文扫描，
# 让同一次精校调用顺手把被写坏的中文音译术语列在 JSON 之后，用固定标记隔开。
# 标记段由 core/latinfix 切走，正文仍走原来的 JSON 解析；标记缺失时整段当正文，降级为只跑精校。
TERMS_RULE = (
    "\n\n【附带任务】写完上面的逐行 JSON 之后，另起一段，用固定标记列出本片里「照着英文读音写成汉字」的术语。\n"
    "典型形态：说话人说的是 Function Calling，转写出来成了「方身括领」；说的是 vibecoding，成了「外比扣丁」；"
    "说的是 Kubernetes，成了「库本内提斯」。这类汉字串念出来就是英文，才算数。格式严格如下：\n\n"
    "<<<TERMS\n\n"
    "转写出来的汉字写法|建议英文原形|类型\n\n"
    ">>>\n\n"
    "类型只能取 tech / product / framework / tool / concept 之一。\n\n"
    "列之前自检一次：把那句话按中文念一遍，中文听众会觉得说话人其实是在说英文吗？只有答案是「会」，才列。\n\n"
    "下面这些一律不列：\n"
    "- 中文本来就这么说的词，哪怕它有标准英文术语：工作流、大模型、竞品、智能简史、知识库、智能体、多模态、"
    "提示词、产品、框架、模型、输出、需求、场景、指标、方案、架构、模块、迭代、复盘、对齐、闭环、落地、"
    "沉淀、算法、部署。不要写成 workflow / large model / competitor / Agent / knowledge base / multimodal / "
    "prompt / product / framework / model / output / requirement。\n"
    "- 人名、地名、公司名、产品中文名、书名、课程名、专栏名。\n"
    "- 已经是英文写法的词。\n"
    "- 缩写与型号（GPT-4、RTX 4090、v3.6.1）。\n"
    "宁可少列，也不要为了凑数把正常中文词配上英文；漏列只是少改一处，错列就是把人家说对的话改坏。\n"
    "标记段属于附加信息，不要包进 JSON 的任何字段里，也不要给它加段号。"
)


def build_polish_user(rows: Iterable[tuple[int, str]], level: str = DEFAULT_LEVEL,
                      terms: Sequence[str] = ()) -> str:
    """拼装单片的用户消息。rows 为 (pid, text)。"""
    body = "\n".join(f"{pid}|{text}" for pid, text in rows)
    head = (f"【清理档位】{level_label(level)}\n"
            f"【清理要求】{level_rules(level)}"
            f"{_term_block(terms)}\n\n"
            # 段落正文来自转写产物，整段夹进分隔符，注入语句只能当文本处理
            f"{PG.wrap(body, '待清理的段落，每行格式「段号|正文」')}\n\n"
            f"请输出一个 JSON 对象，键是段号，值是这一段改后的正文，形如 "
            f"{{\"12\": \"改后的第十二段\", \"13\": \"改后的第十三段\"}}。\n"
            f"段号与上表一一对应，不要遗漏任何一行；除下文附带任务要求的标记段外，"
            f"不要输出 JSON 以外的任何说明文字。"
            f"{TERMS_RULE}")
    return head


def build_polish_retry_user(pids: Iterable[int], reason: str = "") -> str:
    """重试提示：只说明上次哪里不合格，要求重出这一次的段号。"""
    ids = ", ".join(str(p) for p in pids)
    why = f"上次的问题：{reason}。" if reason else "上次输出无法解析。"
    return (f"{why}\n请只针对以下段号重新输出逐行 JSON，一行一条，不要任何解释文字：\n{ids}")
