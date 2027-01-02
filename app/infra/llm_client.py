"""OpenAI 兼容 /v1/chat/completions 客户端（F11 Key 笔记的模型出口）。

只做三件事：拼请求、发请求、把异常归成四类（网络 / 鉴权 / 限流 / 超长），
让 services 层能据此给出可读提示，而不是把 HTTP 原文抛给用户。

设计约束：
- 不读配置文件，base_url / model / api_key 全部由调用方注入（便于测试与换供应商）；
- 不写日志里的 key，也不把 key 放进异常消息；
- 流式与非流式共用同一套错误分类。
"""
from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Iterable, Iterator, Optional

import requests

from app.infra.net import proxies_for_url

log = logging.getLogger(__name__)

__all__ = [
    "LLMError", "LLMNetworkError", "LLMAuthError", "LLMRateLimitError",
    "LLMContextError", "LLMContentPolicyError", "LLMResponseError",
    "LLMTruncatedError", "LLMConfigError",
    "LLMClient",
]

# 提示词超长时各家返回的措辞不同，统一按关键字识别
_CONTEXT_HINTS = (
    "context length", "context_length", "maximum context", "too many tokens",
    "context window", "reduce the length", "too long", "max_tokens",
    "maximum number of tokens", "exceeds the maximum",
)

# 上游内容安全策略拒绝的措辞，同样按关键字识别。命中这类错误重试没有意义，
# 素材不改、模型不换，换多少次都是同一个 400。
_POLICY_HINTS = (
    "content_policy_violation", "content_policy", "content policy",
    "content_filter", "content filter", "moderation_blocked", "moderation",
    "无法生成该内容", "内容安全策略", "内容审核不通过",
)

# 上游错误体里的请求号，报障时服务商要靠它定位，日志里留一份
_REQUEST_ID_RE = re.compile(
    r"request[\s_]*id[\s:：]*([A-Za-z0-9_.\-]{6,})", re.IGNORECASE)


class LLMError(Exception):
    """模型调用失败基类。kind 供 API 层映射状态码与文案。"""

    kind = "error"

    def __init__(self, message: str, status: int = 0, detail: str = "") -> None:
        super().__init__(message)
        self.message = message
        self.status = status
        self.detail = detail


class LLMConfigError(LLMError):
    kind = "config"


class LLMNetworkError(LLMError):
    kind = "network"


class LLMAuthError(LLMError):
    kind = "auth"


class LLMRateLimitError(LLMError):
    kind = "rate_limit"


class LLMContextError(LLMError):
    kind = "context"


class LLMContentPolicyError(LLMError):
    """上游内容安全策略拒绝了这次请求（通常是 400 content_policy_violation）。

    与超长/限流不同，这类失败跟长度和额度无关：素材或要求本身被判定为不能生成。
    原样重试不会通过，只能改素材、改要求或换模型，所以单独成类，好让上层把
    「哪一段素材被拦」说清楚，而不是丢一句 HTTP 400。
    """

    kind = "content_policy"


class LLMResponseError(LLMError):
    kind = "response"


class LLMTruncatedError(LLMResponseError):
    """模型撞到输出上限被硬截断（finish_reason=length）。

    与普通响应错误的区别在于错误里带着已经生成的那部分正文（partial）：
    半截内容本身是可用的素材，上层可以据此续写补全，不该让整个任务失败。
    """

    def __init__(self, message: str, status: int = 0, detail: str = "",
                 partial: str = "") -> None:
        super().__init__(message, status, detail)
        self.partial = partial or ""


def _is_context_error(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in _CONTEXT_HINTS)


def _is_policy_error(text: str) -> bool:
    low = (text or "").lower()
    return any(h in low for h in _POLICY_HINTS)


def _upstream_request_id(text: str) -> str:
    """从上游错误体里抠请求号，抠不到返回空串。"""
    m = _REQUEST_ID_RE.search(text or "")
    return m.group(1) if m else ""


# 界面上显示的是好读的名字，真正发给接口的仍是厂商约定的 model id。
# 用户在设置页看到「DeepSeek V4.1 flash」，请求时映射成 deepseek-chat。
_MODEL_ALIASES = {
    "deepseek v4.1 flash": "deepseek-chat",
    "deepseek v4.1": "deepseek-chat",
    "deepseek flash": "deepseek-chat",
}
MODEL_LABEL = "DeepSeek V4.1 flash"


def resolve_model_id(model: str) -> str:
    """把界面友好名映射回真实 model id；认不出的原样传。"""
    key = (model or "").strip().lower()
    return _MODEL_ALIASES.get(key, (model or "").strip())


class LLMClient:
    """最小可用的 chat 客户端。

    base_url 允许三种写法：`https://host`、`https://host/v1`、`https://host/v1/chat/completions`，
    统一归一成完整端点，避免用户少写或多写 /v1 就报 404。
    """

    def __init__(self, base_url: str, model: str, api_key: str = "",
                 timeout: float = 180.0, max_retries: int = 2) -> None:
        self.base_url = (base_url or "").strip()
        self.model = resolve_model_id(model)
        self.api_key = (api_key or "").strip()
        self.timeout = float(timeout or 180.0)
        self.max_retries = max(0, int(max_retries))
        # 最近一次流式调用的收尾原因，供调用方判断是否被长度上限截断
        self.last_finish_reason = ""
        # 词元用量：任务开始时 reset_usage()，结束时 usage() 取本次累计。
        # 上游回 usage 就记真实值；没回就按字符估一份并用 estimated 计数标出来，
        # 界面按「约」显示，免得把估算值当账单看。
        self._usage = {"prompt_tokens": 0, "completion_tokens": 0,
                       "total_tokens": 0, "calls": 0, "estimated": 0}
        self._usage_lock = threading.Lock()
        if not self.base_url:
            raise LLMConfigError("未配置模型地址（base_url）")
        if not self.model:
            raise LLMConfigError("未配置模型名（model）")

    # ── 端点与请求头 ────────────────────────────────────
    def endpoint(self) -> str:
        base = self.base_url.rstrip("/")
        if base.endswith("/chat/completions"):
            return base
        if base.endswith("/v1"):
            return base + "/chat/completions"
        return base + "/v1/chat/completions"

    def _headers(self) -> dict:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def _payload(self, messages: list[dict], temperature: float,
                 max_tokens: Optional[int], stream: bool) -> dict:
        payload: dict = {
            "model": self.model,
            "messages": messages,
            "temperature": temperature,
            "stream": stream,
        }
        if max_tokens:
            payload["max_tokens"] = int(max_tokens)
        return payload

    # ── 错误归因 ────────────────────────────────────────
    @staticmethod
    def _classify(status: int, body: str) -> LLMError:
        text = (body or "")[:500]
        if status in (401, 403):
            return LLMAuthError("模型鉴权失败，请检查 API Key 是否正确、是否有该模型权限", status, text)
        if status == 429:
            return LLMRateLimitError("模型限流或余额不足，请稍后再试或检查账户额度", status, text)
        if status == 404:
            return LLMResponseError(
                "模型接口不存在（HTTP 404），请确认地址是否为 OpenAI 兼容的 /v1 端点", status, text)
        # 内容策略拦截也是 400，但成因与超长完全相反：素材越短越没事，删掉敏感段落才过。
        # 先认这一条，免得用户照着「减少素材长度」的提示去切片，切多少遍都还是被拦。
        if status == 400 and _is_policy_error(body):
            rid = _upstream_request_id(body)
            detail = text if not rid else f"{text} | request_id={rid}"
            return LLMContentPolicyError(
                "模型侧内容安全策略拦截了这次请求，这段素材或这条要求被判为不可生成，"
                "请删改相关段落、换一份素材或换模型后重试", status, detail)
        if status == 400 and _is_context_error(body):
            return LLMContextError(
                "本次输入超出模型上下文上限，请减少素材长度或提高切片密度", status, text)
        if status >= 500:
            return LLMNetworkError(f"模型服务端错误（HTTP {status}）", status, text)
        return LLMResponseError(f"模型返回错误（HTTP {status}）", status, text)

    # ── 非流式 ──────────────────────────────────────────
    def chat(self, messages: list[dict], temperature: float = 0.3,
             max_tokens: Optional[int] = None) -> str:
        """一次性取回完整回复；网络/5xx/429 按 max_retries 退避重试。"""
        last: Optional[LLMError] = None
        for attempt in range(self.max_retries + 1):
            try:
                return self._chat_once(messages, temperature, max_tokens)
            except LLMError as e:
                last = e
                retryable = isinstance(e, LLMNetworkError) or isinstance(e, LLMRateLimitError)
                if not retryable or attempt >= self.max_retries:
                    raise
                time.sleep(min(2.0 * (attempt + 1), 6.0))
        raise last or LLMResponseError("模型调用失败")

    def _chat_once(self, messages: list[dict], temperature: float,
                   max_tokens: Optional[int]) -> str:
        payload = self._payload(messages, temperature, max_tokens, stream=False)
        endpoint = self.endpoint()
        try:
            resp = requests.post(endpoint, headers=self._headers(),
                                 data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
                                 timeout=self.timeout,
                                 proxies=proxies_for_url(endpoint))
        except requests.Timeout as e:
            raise LLMNetworkError(
                f"模型响应超时（超过 {int(self.timeout)} 秒），可改用更短的素材或换更快的模型") from e
        except requests.ConnectionError as e:
            raise LLMNetworkError(f"无法连接模型服务：{self.endpoint()}") from e
        except requests.RequestException as e:
            raise LLMNetworkError(f"模型请求失败：{e}") from e

        if resp.status_code != 200:
            raise self._classify(resp.status_code, resp.text)

        try:
            data = resp.json()
        except ValueError as e:
            raise LLMResponseError("模型返回了非 JSON 内容", resp.status_code, resp.text[:300]) from e

        # 撞长度上限也算已经花掉的词元：先记账再判内容
        self._record_usage(data, messages)
        return self._extract_content(data, resp.status_code)

    @staticmethod
    def _extract_content(data: dict, status: int = 200) -> str:
        """取回复正文。截断或为空一律显式报错，不把半截文本当正常结果交出去。"""
        finish = ""
        try:
            choices = data.get("choices") or []
            first = (choices[0] or {}) if choices else {}
            msg = first.get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):  # 部分兼容实现返回分片数组
                content = "".join(
                    part.get("text", "") if isinstance(part, dict) else str(part)
                    for part in content)
            finish = str(first.get("finish_reason") or "").strip().lower()
        except (AttributeError, IndexError, TypeError):
            content = None
        if not content:
            raise LLMResponseError("模型返回内容为空", status, json.dumps(data, ensure_ascii=False)[:300])
        # finish_reason=length 表示撞到输出上限被硬截断。以前这里直接把整次调用判失败，
        # 一份写了两万字的笔记只因为末尾少半句话就全废。现在抛带正文的截断错误，
        # 由上层决定续写补全还是降级处理；正文本身没有丢。
        if finish == "length":
            raise LLMTruncatedError(
                "模型输出达到长度上限被截断（finish_reason=length），"
                "已保留截断前生成的正文",
                status, json.dumps(data, ensure_ascii=False)[:300], str(content))
        return str(content)

    # ── 流式 ────────────────────────────────────────────
    def chat_stream(self, messages: list[dict], temperature: float = 0.3,
                    max_tokens: Optional[int] = None) -> Iterator[str]:
        """逐块产出增量文本；调用方负责拼接。错误分类与非流式一致。"""
        self.last_finish_reason = ""
        payload = self._payload(messages, temperature, max_tokens, stream=True)
        # 要末帧的 usage 只能显式声明；上游不认这个字段时下面会去掉再发一次
        payload["stream_options"] = {"include_usage": True}
        endpoint = self.endpoint()

        def _post(body: dict):
            return requests.post(endpoint, headers=self._headers(),
                                 data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                                 timeout=self.timeout, stream=True,
                                 proxies=proxies_for_url(endpoint))

        try:
            resp = _post(payload)
            if (resp.status_code == 400 and not _is_policy_error(resp.text)
                    and not _is_context_error(resp.text)):
                payload.pop("stream_options", None)
                resp = _post(payload)
        except requests.Timeout as e:
            raise LLMNetworkError(f"模型响应超时（超过 {int(self.timeout)} 秒）") from e
        except requests.RequestException as e:
            raise LLMNetworkError(f"模型请求失败：{e}") from e

        if resp.status_code != 200:
            raise self._classify(resp.status_code, resp.text)

        pieces: list[str] = []
        billed = False
        try:
            for raw in resp.iter_lines(decode_unicode=True):
                if not raw:
                    continue
                line = raw.decode("utf-8", "ignore") if isinstance(raw, bytes) else raw
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                chunk = line[5:].strip()
                if chunk in ("", "[DONE]"):
                    if chunk == "[DONE]":
                        break
                    continue
                try:
                    obj = json.loads(chunk)
                except ValueError:
                    continue
                # 末帧只带 usage、choices 为空；有些上游每帧都带，只记第一帧
                if isinstance(obj, dict) and obj.get("usage") and not billed:
                    self._record_usage(obj, messages)
                    billed = True
                for choice in obj.get("choices") or []:
                    delta = (choice or {}).get("delta") or {}
                    piece = delta.get("content")
                    if piece:
                        text = str(piece)
                        pieces.append(text)
                        yield text
                    reason = str((choice or {}).get("finish_reason") or "").strip().lower()
                    if reason:
                        self.last_finish_reason = reason
                        if reason == "length":
                            # 流式已经吐出去的内容收不回来，只能留痕；
                            # 末尾补全交给上层按末句完整性判断
                            log.warning("流式输出撞到长度上限（finish_reason=length），正文可能被截断")
        finally:
            # 中途被打断也把已经收到的正文算进去，别把花掉的词元漏掉
            if not billed:
                self._record_usage({}, messages, "".join(pieces))

    # ── 词元用量 ────────────────────────────────────────
    def reset_usage(self) -> None:
        """任务开始前清零，之后所有调用都算这一次的。"""
        with self._usage_lock:
            for key in self._usage:
                self._usage[key] = 0

    def usage(self) -> dict:
        """本次累计用量。estimated 是其中靠字符估算的调用次数。"""
        with self._usage_lock:
            return dict(self._usage)

    def _add_usage(self, prompt: int = 0, completion: int = 0,
                   total: int = 0, estimated: bool = False) -> None:
        prompt = max(0, int(prompt or 0))
        completion = max(0, int(completion or 0))
        total = max(0, int(total or 0)) or (prompt + completion)
        with self._usage_lock:
            self._usage["prompt_tokens"] += prompt
            self._usage["completion_tokens"] += completion
            self._usage["total_tokens"] += total
            self._usage["calls"] += 1
            if estimated:
                self._usage["estimated"] += 1

    @staticmethod
    def _estimate_text_tokens(text: str) -> int:
        """没拿到 usage 时的粗估：汉字约 0.7 词元，其余字符约 3.5 个一词元。"""
        body = str(text or "")
        if not body:
            return 0
        cjk = sum(1 for ch in body if "\u4e00" <= ch <= "\u9fff")
        other = len(body) - cjk
        return max(1, int(cjk * 0.7 + other / 3.5))

    @classmethod
    def _estimate_prompt_tokens(cls, messages: list[dict]) -> int:
        return sum(cls._estimate_text_tokens(str((m or {}).get("content") or ""))
                   for m in (messages or []) if isinstance(m, dict))

    def _record_usage(self, data: dict, messages: list[dict],
                      out_text: str = "") -> None:
        raw = (data or {}).get("usage") if isinstance(data, dict) else None
        if isinstance(raw, dict):
            prompt = int(raw.get("prompt_tokens") or 0)
            completion = int(raw.get("completion_tokens") or 0)
            total = int(raw.get("total_tokens") or 0)
            if prompt or completion or total:
                self._add_usage(prompt, completion, total)
                return
        if not out_text:
            # 非流式没传正文时自己从响应里取，否则输出侧会被算成 0
            try:
                choices = (data or {}).get("choices") or []
                msg = (choices[0] or {}).get("message") or {}
                content = msg.get("content")
                if isinstance(content, list):
                    content = "".join(str((part or {}).get("text") or "")
                                      for part in content if isinstance(part, dict))
                out_text = str(content or "")
            except (AttributeError, IndexError, TypeError):
                out_text = ""
        self._add_usage(self._estimate_prompt_tokens(messages),
                        self._estimate_text_tokens(out_text), estimated=True)

    # ── 诊断 ────────────────────────────────────────────
    def describe(self) -> dict:
        """给界面用的非敏感描述（绝不回显 key）。"""
        return {"base_url": self.base_url, "model": self.model,
                "endpoint": self.endpoint(), "has_key": bool(self.api_key),
                "timeout": self.timeout, "max_retries": self.max_retries}


def iterate_text(stream: Iterable[str]) -> str:
    """把流式分片拼成整段文本（services 层用）。"""
    return "".join(stream or [])
