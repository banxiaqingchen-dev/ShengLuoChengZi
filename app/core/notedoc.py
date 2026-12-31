"""Key 笔记 Markdown → 结构块 → HTML / OOXML（纯函数，零 IO）。

覆盖笔记提示词骨架实际用到的元素：
`#` 到 `#####` 五级标题、`##标签` 话题标签行、有序列表、无序列表、加粗，
以及 `#### 论证M+论据（数据+案例）：` 这类行内说明。其余 Markdown 标记
（斜体、行内代码、链接、删除线、引用、分割线、代码围栏）一并降级为
Word 里对应的真实格式或纯文本，导出的 DOCX 中不残留 ``#`` ``**`` ``-`` 等符号。

同一份 blocks 同时喂给 `render_html()` 与 `build_parts()`，保证界面预览与
DOCX 的标题层级、列表类型、加粗位置一一对应。

OOXML 只用标准库字符串拼装，不依赖 python-docx / markdown / pandoc：
packaging 白名单与 venv 无这些包，且沙箱禁出站 HTTPS。
"""

from __future__ import annotations

import html as _html
import re

__all__ = ["parse", "render_html", "render_document_xml", "build_parts", "plain_text",
           "DOCX_MIME"]

DOCX_MIME = ("application/vnd.openxmlformats-officedocument"
             ".wordprocessingml.document")

# ── 行级正则 ────────────────────────────────────────────
_HEADING = re.compile(r"^ {0,3}(#{1,6})\s+(.*?\S)\s*$")
_TAG_SPLIT = re.compile(r"#{1,6}")
_TAG_STOP = re.compile(r"[，。；：、！？,.;:!?（）()【】\[\]「」]")
_OL = re.compile(r"^ {0,3}\d{1,3}[.)]\s+(.*\S)\s*$")
_UL = re.compile(r"^ {0,3}[-*+]\s+(.*\S)\s*$")
_HR = re.compile(r"^ {0,3}(?:-{3,}|\*{3,}|_{3,})\s*$")
_QUOTE = re.compile(r"^ {0,3}>\s?(.*)$")
_FENCE = re.compile(r"^ {0,3}```")

# ── 行内正则 ────────────────────────────────────────────
_LINK = re.compile(r"\[([^\]\n]*)\]\(([^)\n]*)\)")
_INLINE = re.compile(
    r"\*\*(?P<bold>.+?)\*\*"
    r"|(?<![*\w])__(?P<bold2>.+?)__(?!\w)"
    r"|(?<!\*)\*(?P<ital>[^*\n]+?)\*(?!\*)"
    r"|(?<!\w)_(?P<ital2>[^_\n]+?)_(?!\w)"
    r"|`(?P<code>[^`\n]+?)`"
    r"|~~(?P<del>.+?)~~"
)
_BAD_XML = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]")

# ── 样式数值（半磅：sz 22 = 11pt；颜色沿用前端 v3.5.44 令牌）──
_HEADING_SIZE = {1: 40, 2: 30, 3: 26, 4: 23, 5: 22}
_HEADING_COLOR = {1: "111827", 2: "4F46E5", 3: "1F2937", 4: "374151", 5: "4B5563"}
_HEADING_BEFORE = {1: 360, 2: 300, 3: 240, 4: 180, 5: 160}


def _runs(text: str) -> list[dict]:
    """一行文本 → 行内 run 序列（已剥离所有 Markdown 标记）。"""
    body = _LINK.sub(lambda m: m.group(1) or m.group(2), text or "")
    runs: list[dict] = []
    pos = 0
    for m in _INLINE.finditer(body):
        if m.start() > pos:
            runs.append({"text": body[pos:m.start()]})
        g = m.groupdict()
        if g.get("bold") is not None:
            runs.append({"text": g["bold"], "bold": True})
        elif g.get("bold2") is not None:
            runs.append({"text": g["bold2"], "bold": True})
        elif g.get("ital") is not None:
            runs.append({"text": g["ital"], "italic": True})
        elif g.get("ital2") is not None:
            runs.append({"text": g["ital2"], "italic": True})
        elif g.get("code") is not None:
            runs.append({"text": g["code"], "code": True})
        elif g.get("del") is not None:
            runs.append({"text": g["del"]})
        pos = m.end()
    if pos < len(body):
        runs.append({"text": body[pos:]})
    out = []
    for r in runs:
        # 兜底：未闭合的 ** / ~~ 残留在文本里，直接删掉标记符
        t = r["text"].replace("**", "").replace("~~", "").replace("\\*", "*")
        if t:
            out.append({**r, "text": t})
    return out


def _split_tags(line: str) -> list[str] | None:
    """识别话题标签行，返回标签名列表（已剥离 # 标记）。

    兼容两种写法：`##转写 ##语音识别`（## 前缀式）与
    `AI产品 ## 大模型 ## 产品经理`（## 作分隔符，模型实际输出的写法）。
    """
    s = line.strip()
    if "#" not in s:
        return None
    parts = [p.strip() for p in _TAG_SPLIT.split(s)]
    parts = [p for p in parts if p]
    if len(parts) < 3:
        return None
    for p in parts:
        if len(p) > 20 or " " in p or _TAG_STOP.search(p):
            return None
    return parts


def parse(markdown: str) -> list[dict]:
    """Markdown → blocks。块类型：h / tags / p / quote / ul / ol。"""
    blocks: list[dict] = []
    cur: dict | None = None
    text = (markdown or "").replace("\r\n", "\n").replace("\r", "\n")
    for raw in text.split("\n"):
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped or _HR.match(line):
            cur = None
            continue
        if _FENCE.match(line):
            continue
        tag_names = _split_tags(line)
        if tag_names:
            runs = []
            for name in tag_names:
                if runs:
                    runs.append({"text": "  ·  "})
                runs.append({"text": name})
            if runs:
                blocks.append({"kind": "tags", "runs": runs})
            cur = None
            continue
        m = _HEADING.match(line)
        if m:
            blocks.append({"kind": "h", "level": min(len(m.group(1)), 5),
                           "runs": _runs(m.group(2))})
            cur = None
            continue
        q = _QUOTE.match(line)
        if q:
            blocks.append({"kind": "quote", "runs": _runs(q.group(1))})
            cur = None
            continue
        ol = _OL.match(line)
        if ol:
            item = _runs(ol.group(1))
            if cur is not None and cur["kind"] == "ol":
                cur["items"].append(item)
            else:
                cur = {"kind": "ol", "items": [item]}
                blocks.append(cur)
            continue
        ul = _UL.match(line)
        if ul:
            item = _runs(ul.group(1))
            if cur is not None and cur["kind"] == "ul":
                cur["items"].append(item)
            else:
                cur = {"kind": "ul", "items": [item]}
                blocks.append(cur)
            continue
        # 普通段落：连续非空行合并成一段（Word 里不该因原文换行而断开）
        if cur is not None and cur["kind"] == "p":
            cur["runs"].append({"text": " "})
            cur["runs"].extend(_runs(stripped))
        else:
            cur = {"kind": "p", "runs": _runs(stripped)}
            blocks.append(cur)
    return [b for b in blocks if b.get("runs") or b.get("items")]


def plain_text(blocks: list[dict]) -> str:
    """纯文本视图，用于测试与校验：段落之间一个换行，列表项各占一行。"""
    lines = []
    for b in blocks:
        if b.get("items"):
            for item in b["items"]:
                lines.append("".join(r["text"] for r in item))
        else:
            lines.append("".join(r["text"] for r in b["runs"]))
    return "\n".join(lines)


# ── HTML（界面预览，样式由前端 :deep 提供）────────────────
def _html_runs(runs: list[dict]) -> str:
    out = []
    for r in runs:
        t = _html.escape(r["text"])
        if r.get("bold"):
            t = f"<strong>{t}</strong>"
        elif r.get("italic"):
            t = f"<em>{t}</em>"
        elif r.get("code"):
            t = f"<code>{t}</code>"
        out.append(t)
    return "".join(out)


def render_html(blocks: list[dict]) -> str:
    out = []
    for b in blocks:
        kind = b["kind"]
        if kind == "h":
            lv = b["level"]
            out.append(f'<h{lv} class="nd-h{lv}">{_html_runs(b["runs"])}</h{lv}>')
        elif kind == "tags":
            out.append(f'<p class="nd-tags">{_html_runs(b["runs"])}</p>')
        elif kind == "quote":
            out.append(f'<blockquote class="nd-quote">{_html_runs(b["runs"])}</blockquote>')
        elif kind in ("ul", "ol"):
            tag = "ul" if kind == "ul" else "ol"
            items = "".join(f"<li>{_html_runs(i)}</li>" for i in b["items"])
            out.append(f"<{tag} class=\"nd-{tag}\">{items}</{tag}>")
        else:
            out.append(f'<p class="nd-p">{_html_runs(b["runs"])}</p>')
    return "".join(out)


# ── OOXML ──────────────────────────────────────────────
def _x(text: str) -> str:
    return _html.escape(_BAD_XML.sub("", text or ""), quote=False)


def _x_runs(runs: list[dict]) -> str:
    out = []
    for r in runs:
        rpr = ""
        parts = []
        if r.get("bold"):
            parts.append("<w:b/><w:bCs/>")
        if r.get("italic"):
            parts.append("<w:i/><w:iCs/>")
        if r.get("code"):
            parts.append('<w:rFonts w:ascii="Consolas" w:hAnsi="Consolas"/>')
        if parts:
            rpr = f"<w:rPr>{''.join(parts)}</w:rPr>"
        out.append(f'<w:r>{rpr}<w:t xml:space="preserve">{_x(r["text"])}</w:t></w:r>')
    return "".join(out)


def _para(runs: list[dict], style: str = "", num_id: int = 0) -> str:
    ppr = ""
    if style:
        ppr += f'<w:pStyle w:val="{style}"/>'
    if num_id:
        ppr += (f'<w:numPr><w:ilvl w:val="0"/><w:numId w:val="{num_id}"/></w:numPr>')
    ppr_xml = f"<w:pPr>{ppr}</w:pPr>" if ppr else ""
    return f"<w:p>{ppr_xml}{_x_runs(runs)}</w:p>"


def _list_numbers(blocks: list[dict]) -> list[int]:
    """每个块分配 numId：无序统一 1，有序各占一个 2..N（保证各自从 1 起编）。"""
    ids: list[int] = []
    next_ol = 2
    for b in blocks:
        if b["kind"] == "ol":
            ids.append(next_ol)
            next_ol += 1
        elif b["kind"] == "ul":
            ids.append(1)
        else:
            ids.append(0)
    return ids


def render_document_xml(blocks: list[dict], nums: list[int] | None = None) -> str:
    ids = nums if nums is not None else _list_numbers(blocks)
    body: list[str] = []
    for b, num_id in zip(blocks, ids):
        kind = b["kind"]
        if kind == "h":
            body.append(_para(b["runs"], style=f"Heading{b['level']}"))
        elif kind == "tags":
            body.append(_para(b["runs"], style="NoteTags"))
        elif kind == "quote":
            body.append(_para(b["runs"], style="NoteQuote"))
        elif kind in ("ul", "ol"):
            for item in b["items"]:
                body.append(_para(item, style="ListParagraph", num_id=num_id))
        else:
            body.append(_para(b["runs"]))
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"'
        ' xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        "<w:body>" + "".join(body) +
        '<w:sectPr><w:pgSz w:w="11906" w:h="16838"/>'
        '<w:pgMar w:top="1440" w:right="1247" w:bottom="1440" w:left="1247"'
        ' w:header="851" w:footer="992" w:gutter="0"/></w:sectPr>'
        "</w:body></w:document>"
    )


def _heading_style(level: int) -> str:
    sz = _HEADING_SIZE[level]
    before = _HEADING_BEFORE[level]
    return (
        f'<w:style w:type="paragraph" w:styleId="Heading{level}">'
        f'<w:name w:val="heading {level}"/><w:basedOn w:val="Normal"/>'
        '<w:next w:val="Normal"/><w:qFormat/>'
        '<w:pPr><w:keepNext/><w:keepLines/>'
        f'<w:spacing w:before="{before}" w:after="120" w:line="300" w:lineRule="auto"/>'
        f'<w:outlineLvl w:val="{level - 1}"/></w:pPr>'
        f'<w:rPr><w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="微软雅黑"/>'
        f'<w:b/><w:bCs/><w:color w:val="{_HEADING_COLOR[level]}"/>'
        f'<w:sz w:val="{sz}"/><w:szCs w:val="{sz}"/></w:rPr></w:style>'
    )


def _styles_xml() -> str:
    headings = "".join(_heading_style(i) for i in range(1, 6))
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:docDefaults>"
        '<w:rPrDefault><w:rPr>'
        '<w:rFonts w:ascii="Calibri" w:hAnsi="Calibri" w:eastAsia="宋体" w:cs="Calibri"/>'
        '<w:sz w:val="22"/><w:szCs w:val="22"/>'
        "</w:rPr></w:rPrDefault>"
        '<w:pPrDefault><w:pPr>'
        '<w:spacing w:before="0" w:after="120" w:line="360" w:lineRule="auto"/>'
        "</w:pPr></w:pPrDefault>"
        "</w:docDefaults>"
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
        '<w:name w:val="Normal"/><w:qFormat/></w:style>'
        + headings +
        '<w:style w:type="paragraph" w:styleId="ListParagraph">'
        '<w:name w:val="List Paragraph"/><w:basedOn w:val="Normal"/><w:qFormat/>'
        '<w:pPr><w:spacing w:after="60" w:line="336" w:lineRule="auto"/></w:pPr></w:style>'
        '<w:style w:type="paragraph" w:styleId="NoteTags">'
        '<w:name w:val="Note Tags"/><w:basedOn w:val="Normal"/><w:qFormat/>'
        '<w:pPr><w:spacing w:before="60" w:after="240"/></w:pPr>'
        '<w:rPr><w:color w:val="6B7280"/><w:sz w:val="19"/><w:szCs w:val="19"/></w:rPr>'
        "</w:style>"
        '<w:style w:type="paragraph" w:styleId="NoteQuote">'
        '<w:name w:val="Note Quote"/><w:basedOn w:val="Normal"/><w:qFormat/>'
        '<w:pPr><w:ind w:left="420"/><w:spacing w:after="120"/></w:pPr>'
        '<w:rPr><w:color w:val="4B5563"/><w:i/></w:rPr></w:style>'
        "</w:styles>"
    )


def _level_xml(fmt: str, text: str, font: str = "") -> str:
    rpr = (f'<w:rPr><w:rFonts w:ascii="{font}" w:hAnsi="{font}" w:hint="default"/></w:rPr>'
           if font else "")
    return (
        '<w:lvl w:ilvl="0">'
        '<w:start w:val="1"/>'
        f'<w:numFmt w:val="{fmt}"/>'
        f'<w:lvlText w:val="{text}"/>'
        '<w:lvlJc w:val="left"/>'
        '<w:pPr><w:ind w:left="425" w:hanging="425"/></w:pPr>'
        f"{rpr}</w:lvl>"
    )


def _numbering_xml(ol_count: int) -> str:
    """bullet 用 Symbol 字体的 U+F0B7（Word 自身导出同款），ordered 用 %1. 自动编号。

    `w:nsid` 与 `w:multiLevelType` 都要有：缺 nsid 时 Word 会忽略 abstractNum
    的编号格式，只保留缩进（表现为没有项目符号）。
    """
    nums = ['<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>']
    for i in range(ol_count):
        nums.append(f'<w:num w:numId="{i + 2}"><w:abstractNumId w:val="1"/></w:num>')
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<w:numbering xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:abstractNum w:abstractNumId="0">'
        '<w:nsid w:val="0DA88201"/>'
        '<w:multiLevelType w:val="hybridMultilevel"/>'
        '<w:tmpl w:val="0DA88202"/>'
        + _level_xml("bullet", "\u2022", "Calibri") +
        "</w:abstractNum>"
        '<w:abstractNum w:abstractNumId="1">'
        '<w:nsid w:val="0DA88203"/>'
        '<w:multiLevelType w:val="hybridMultilevel"/>'
        '<w:tmpl w:val="0DA88204"/>'
        + _level_xml("decimal", "%1.") +
        "</w:abstractNum>" + "".join(nums) + "</w:numbering>"
    )


def _content_types() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>'
        '<Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>'
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>'
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>'
        "</Types>"
    )


def _root_rels() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
        "</Relationships>"
    )


def _doc_rels() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/>'
        "</Relationships>"
    )


def _core_xml(title: str, created: str) -> str:
    stamp = created or "2026-01-01T00:00:00Z"
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<cp:coreProperties'
        ' xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"'
        ' xmlns:dc="http://purl.org/dc/elements/1.1/"'
        ' xmlns:dcterms="http://purl.org/dc/terms/"'
        ' xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"<dc:title>{_x(title)}</dc:title>"
        "<dc:creator>声落成字</dc:creator>"
        "<cp:lastModifiedBy>声落成字</cp:lastModifiedBy>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{_x(stamp)}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{_x(stamp)}</dcterms:modified>'
        "</cp:coreProperties>"
    )


def _app_xml() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties"'
        ' xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">'
        "<Application>声落成字</Application></Properties>"
    )


def build_parts(blocks: list[dict], title: str = "", created: str = "") -> dict[str, str]:
    """返回 OOXML 包内全部部件（部件名 → XML 文本），落盘由 infra 完成。"""
    nums = _list_numbers(blocks)
    ol_count = sum(1 for b in blocks if b["kind"] == "ol")
    return {
        "[Content_Types].xml": _content_types(),
        "_rels/.rels": _root_rels(),
        "docProps/core.xml": _core_xml(title, created),
        "docProps/app.xml": _app_xml(),
        "word/document.xml": render_document_xml(blocks, nums),
        "word/styles.xml": _styles_xml(),
        "word/numbering.xml": _numbering_xml(ol_count),
        "word/_rels/document.xml.rels": _doc_rels(),
    }
