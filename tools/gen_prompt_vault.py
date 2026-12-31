"""生成 app/core/prompt_vault.py：把提示词正文加密成常量。

用法（在项目根目录）：
    python tools/gen_prompt_vault.py

读取来源：
    config/prompts/key_note.{system,map,merge}.md（已归档，见下方说明）
    app/core/polish_prompt.py 的 POLISH_SYSTEM
    app/core/polish_prompt.py 的三档 level 规则
    app/core/interview_prompt.py 的 SYSTEM

注意：Key 笔记三份 md 源料已从源码树移出，归档在
backups/stage_prompt_encrypt_20261225_110427/config/prompts/。
要改这三份正文，先把它拷回 config/prompts/ 再跑本脚本，跑完再删掉，
否则明文会重新进入仓库与打包白名单（build/package.py 已不再带 config/prompts）。

加密：纯标准库。主密钥由三段常量拼接后 PBKDF2 派生，
每段用 HMAC 派生子密钥做 HMAC-SHA256 keystream 异或 + HMAC 完整性校验。
不是密码学意义上的强加密，只用于让正文不出现在磁盘明文与 py 源码里。
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

SALT = b"WhisperStudio/prompt-vault/v1"
ITERATIONS = 120000
SEED_PARTS = ("wsk-v1:9f2a", "note-body:", "7c1d84be", "-seal", "2026")


def master_key() -> bytes:
    seed = "".join(SEED_PARTS).encode("utf-8")
    return hashlib.pbkdf2_hmac("sha256", seed, SALT, ITERATIONS, dklen=64)


def _subkeys(name: str) -> tuple[bytes, bytes]:
    key = master_key()
    enc = hmac.new(key, (name + ":enc").encode(), hashlib.sha256).digest()
    mac = hmac.new(key, (name + ":mac").encode(), hashlib.sha256).digest()
    return enc, mac


def _keystream(enc: bytes, name: str, size: int) -> bytes:
    out = bytearray()
    counter = 0
    tag = name.encode("utf-8")
    while len(out) < size:
        block = hmac.new(enc, tag + counter.to_bytes(4, "big"), hashlib.sha256).digest()
        out.extend(block)
        counter += 1
    return bytes(out[:size])


def seal(name: str, text: str) -> str:
    raw = text.encode("utf-8")
    enc, mac = _subkeys(name)
    ct = bytes(a ^ b for a, b in zip(raw, _keystream(enc, name, len(raw))))
    tag = hmac.new(mac, ct, hashlib.sha256).digest()
    return base64.b85encode(tag + ct).decode("ascii")


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8").strip()


def _extract_const(path: Path, const: str) -> str:
    """从 py 文件里抠出 XXX = \"\"\"...\"\"\" 的正文。"""
    text = path.read_text(encoding="utf-8")
    m = re.search(const + r'\s*=\s*"""(.*?)"""', text, re.S)
    if not m:
        raise SystemExit(f"未找到常量 {const} in {path}")
    return m.group(1)


def _unescape(piece: str) -> str:
    """只还原源码里的转义序列，中文原样保留（不能用 unicode_escape 整体走）。"""
    return (piece.replace('\\n', '\n').replace('\\t', '\t')
                 .replace('\\"', '"').replace('\\\\', '\\'))


def _extract_level_rules(path: Path) -> dict[str, str]:
    """抠出 _level_rules 里的三段 return 字符串。"""
    text = path.read_text(encoding="utf-8")
    out: dict[str, str] = {}
    for level in ("light", "strong"):
        m = re.search(r'if level == "%s":\s*\n\s*return \((.*?)\)\n' % level, text, re.S)
        if m:
            parts = re.findall(r'"((?:[^"\\]|\\.)*)"', m.group(1))
            out[level] = "".join(_unescape(p) for p in parts)
    # 标准档是函数末尾没有 if 前缀的兜底 return
    m = re.search(r'\n    return \((.*?)\)\n\n\ndef _term_block', text, re.S)
    if m:
        parts = re.findall(r'"((?:[^"\\]|\\.)*)"', m.group(1))
        out["standard"] = "".join(_unescape(p) for p in parts)
    return out


def _vault_bodies() -> dict[str, str]:
    """读旧 vault 里的全部正文，作为增量重生成的基底。"""
    out = ROOT / "app" / "core" / "prompt_vault.py"
    if not out.exists():
        return {}
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    from app.core import prompt_vault as vault
    return {name: vault.body(name) for name in vault.BODY_NAMES}


def main() -> None:
    # 密文化之后，精校与面试提示词的正文只存在 vault 里，源码中是
    # `POLISH_SYSTEM = _vault.body("polish_system")` 这类调用，抓不到字面量。
    # 所以以旧 vault 为基底，本次有明文源的就覆盖，没有的原样带过去。
    sources: dict[str, str] = _vault_bodies()

    prompts_dir = ROOT / "config" / "prompts"
    for key, filename in (
        ("note_system", "key_note.system.md"),
        ("note_map", "key_note.map.md"),
        ("note_merge", "key_note.merge.md"),
    ):
        path = prompts_dir / filename
        text = _read(path) if path.exists() else ""
        if text.strip():
            sources[key] = text

    polish = ROOT / "app" / "core" / "polish_prompt.py"
    try:
        sources["polish_system"] = _extract_const(polish, "POLISH_SYSTEM") or sources.get("polish_system", "")
    except SystemExit:
        pass
    try:
        for level, body in _extract_level_rules(polish).items():
            sources[f"polish_level_{level}"] = body
    except SystemExit:
        pass

    interview = ROOT / "app" / "core" / "interview_prompt.py"
    try:
        sources["interview_system"] = _extract_const(interview, "SYSTEM") or sources.get("interview_system", "")
    except SystemExit:
        pass

    missing = [k for k, v in sources.items() if not v.strip()]
    if missing:
        raise SystemExit("以下正文为空，停止生成：" + "、".join(missing))

    lines = [
        '"""提示词正文保险库（纯常量解密，零 IO）。',
        "",
        "正文以密文形式存放在本文件，运行期解密后交给 core 拼装。",
        "本文件由 tools/gen_prompt_vault.py 生成，不要手改。",
        '"""',
        "from __future__ import annotations",
        "",
        "import base64",
        "import hashlib",
        "import hmac",
        "",
        "__all__ = [\"body\", \"BODY_NAMES\"]",
        "",
        "SALT = b\"WhisperStudio/prompt-vault/v1\"",
        "ITERATIONS = 120000",
        "SEED_PARTS = (\"wsk-v1:9f2a\", \"note-body:\", \"7c1d84be\", \"-seal\", \"2026\")",
        "",
        "",
        "def _subkeys(name: str):",
        "    seed = \"\".join(SEED_PARTS).encode(\"utf-8\")",
        "    key = hashlib.pbkdf2_hmac(\"sha256\", seed, SALT, ITERATIONS, dklen=64)",
        "    enc = hmac.new(key, (name + \":enc\").encode(), hashlib.sha256).digest()",
        "    mac = hmac.new(key, (name + \":mac\").encode(), hashlib.sha256).digest()",
        "    return enc, mac",
        "",
        "",
        "def _keystream(enc: bytes, name: str, size: int) -> bytes:",
        "    out = bytearray()",
        "    counter = 0",
        "    tag = name.encode(\"utf-8\")",
        "    while len(out) < size:",
        "        out.extend(hmac.new(enc, tag + counter.to_bytes(4, \"big\"), hashlib.sha256).digest())",
        "        counter += 1",
        "    return bytes(out[:size])",
        "",
        "",
        "_CACHE: dict[str, str] = {}",
        "",
        "_SEALED: dict[str, str] = {",
    ]
    for key in sorted(sources):
        lines.append(f'    "{key}": "{seal(key, sources[key])}",')
    lines += [
        "}",
        "",
        "BODY_NAMES = tuple(_SEALED)",
        "",
        "",
        "def body(name: str) -> str:",
        '    """解密取正文。名字不存在返回空串，校验失败也返回空串（由调用方回落）。"""',
        "    if name in _CACHE:",
        "        return _CACHE[name]",
        "    sealed = _SEALED.get(name)",
        "    if not sealed:",
        "        return \"\"",
        "    try:",
        "        raw = base64.b85decode(sealed.encode(\"ascii\"))",
        "    except Exception:",
        "        return \"\"",
        "    tag, ct = raw[:32], raw[32:]",
        "    enc, mac = _subkeys(name)",
        "    if not hmac.compare_digest(tag, hmac.new(mac, ct, hashlib.sha256).digest()):",
        "        return \"\"",
        "    text = bytes(a ^ b for a, b in zip(ct, _keystream(enc, name, len(ct)))).decode(\"utf-8\")",
        "    _CACHE[name] = text",
        "    return text",
        "",
    ]

    out = ROOT / "app" / "core" / "prompt_vault.py"
    out.write_text("\n".join(lines), encoding="utf-8")
    print(f"已写出 {out}，共 {len(sources)} 段：")
    for k in sorted(sources):
        print(f"  {k:26s} {len(sources[k]):6d} 字")


if __name__ == "__main__":
    main()
