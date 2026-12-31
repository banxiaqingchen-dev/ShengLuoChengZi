---
AIGC:
    Label: "1"
    ContentProducer: 001191440300708461136T1XGW3
    ProduceID: 69005e86c1b863861dd6b80dcbeeb356_288e6e87fb4111f191f5525400f8a581
    ReservedCode1: 6DFuQGPcnddIYblDbg7xhZ+2U7xQT4n2wEf4MVCVNhG+W/vqZ5h0k1YCUNAhc9nGHgSQJ8VXQFAh0zJFsaXpXnsKiPfcN5xzWln+fbNBGHEUTq9FjO4da04Of5w5qOaU8goekAAFFFMnlRM7jlPg30ewALq3jAFk+oeDHGzq0VLEE6Oq5YOywtu1+Rw=
    ContentPropagator: 001191440300708461136T1XGW3
    PropagateID: 69005e86c1b863861dd6b80dcbeeb356_288e6e87fb4111f191f5525400f8a581
    ReservedCode2: 6DFuQGPcnddIYblDbg7xhZ+2U7xQT4n2wEf4MVCVNhG+W/vqZ5h0k1YCUNAhc9nGHgSQJ8VXQFAh0zJFsaXpXnsKiPfcN5xzWln+fbNBGHEUTq9FjO4da04Of5w5qOaU8goekAAFFFMnlRM7jlPg30ewALq3jAFk+oeDHGzq0VLEE6Oq5YOywtu1+Rw=
---

# 词表（术语固化）目录

放在本目录的任意 `*.json` 都会被自动加载，**不需要改代码、不需要重启程序**。
改完文件（或新增文件）后，下一次转写 / 下一次点「重新固化」就会用上新词表。

## 加载顺序（后者补充前者，同名词条自动合并变体）

1. 内置词表：`app/core/glossary.py` 的 `DEFAULT_ENTRIES`（64 条，不建议改）
2. 本目录下的 `*.json`，按文件名排序，`user.json` 排最后
3. `config/settings.json` 里的 `glossary.custom`（旧写法，仍兼容）

## 文件格式（三种写法都认）

标准写法：

```json
{
  "name": "ai-terms",
  "default_tier": "auto",
  "entries": [
    {"canonical": "PaaS", "variants": ["pass", "帕斯"], "tier": "guard",
     "contexts": ["平台", "层", "云", "部署"], "tag": "cloud", "prompt": true}
  ]
}
```

简写写法（只有标准写法 + 误写）：

```json
{
  "PaaS": ["pass", "帕斯"],
  "Vibe Coding": ["外比扣丁", "外比扣的"]
}
```

## 字段说明

| 字段 | 必填 | 说明 |
| --- | --- | --- |
| `canonical` | 是 | 标准写法，也是最终改写目标 |
| `variants` | 否 | 误写 / 别名；省略时用标准写法自身去匹配 |
| `tier` | 否 | `auto`＝看到就改；`guard`＝命中处前后 8 字内要出现 `contexts` 之一才改（防止 pass / reg 这类常用词误伤） |
| `contexts` | 否 | `guard` 级的邻域证据词 |
| `tag` | 否 | 分组标签，省略取文件名 |
| `prompt` | 否 | 是否进 ASR 提示词（默认 true，帮助模型一开始就写对） |

变体写法：普通字面量会自动转义，且空格 / 下划线 / 连字符宽松匹配；
若需要正则，写成 `"re:xxx"`，例如 `"re:vibe[\\s_\\-]*coding"`。

## 三种加词方式

1. 直接在本目录新建 / 编辑 json（推荐一个主题一个文件，如 `ai-terms.json`、`medical.json`）
2. 页面：替换页 →「术语固化」卡片 → 未固化项点「加入词表」
3. 命令行（在项目根执行）：

```bat
web\venv\Scripts\python.exe tools\glossary_add.py add "PaaS" "pass,帕斯" --tier guard --contexts 平台,层,云
web\venv\Scripts\python.exe tools\glossary_add.py batch terms.json
web\venv\Scripts\python.exe tools\glossary_add.py list -q 编程
web\venv\Scripts\python.exe tools\glossary_add.py sources
```

页面 / 命令行新增的条目统一写进 `user.json`，不会改动内置词表。
单个 json 解析失败只会跳过该文件，不影响其它词表与转写主流程。
*（内容由AI生成，仅供参考）*
