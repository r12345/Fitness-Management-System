"""审计链路的模型客户端：OpenAI 兼容协议，默认接本机 Ollama。

为什么不用 openai SDK —— 项目当前没有这个依赖，而这个模块只需要
「一个 POST + 一次 JSON 解析」。用标准库换来「不加依赖、不改部署」，
比省几十行代码划算。

**这个文件里最重要的东西是 :func:`extract_json` 和三类异常。**

本地 7B 的实测行为（2026-11-30 在 deepseek-r1:7b 上测的）：

* 输出前面会带两个换行，有时还会带 ``思考：…`` 或 ```json 围栏；
* ``target_id`` 会吐成字符串（``"admin"``）而不是整数；
* ``confidence`` 恒等于 0.8，没有区分度。

前两条只能靠解析层硬吃，第三条的结论是：**模型自报的置信度不可用于业务判断**，
所以上层一律按来源定权重（读列 1.0 / 规则推断 0.85 / 模型补全 0.6），
不采纳模型自己说的数字。

异常分三类而不是一个 ``Exception``，因为上层的处置完全不同：

* :class:`LLMUnavailable` —— 连不上、超时、401。该关掉整个模型环节，
  本次扫描降级为纯规则，而不是每条日志都重试一次。
* :class:`LLMBadOutput` —— 连上了但内容不能用（不是 JSON、缺字段）。
  只影响这一批，可以继续下一批。
* :class:`LLMSchemaError` —— JSON 能解析但枚举/类型不合规。
  和上面分开是因为它说明 prompt 需要改，不是网络问题。
"""
import json
import logging
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Optional

from fitness_management.core.config import settings

logger = logging.getLogger(__name__)

# 探测结果的缓存时长。模型服务中途挂掉/起来都有可能，
# 但没必要每条日志都探一次 —— 一次扫描通常几百毫秒内跑完探测。
_PROBE_TTL_SECONDS = 60.0
_probe_cache: dict = {"at": 0.0, "ok": False, "reason": ""}


class LLMError(RuntimeError):
    """模型环节的所有异常的共同父类。"""


class LLMUnavailable(LLMError):
    """连不上 / 超时 / 鉴权失败。上层应关闭整个模型环节。"""


class LLMBadOutput(LLMError):
    """连上了，但返回内容没法解析成 JSON。只影响当前这一批。"""


class LLMSchemaError(LLMError):
    """JSON 能解析，但字段或枚举不合规。说明 prompt 或输出契约需要调。"""


@dataclass
class LLMResult:
    """一次调用的结果与用量。"""

    data: dict
    model: str = ""
    ms: int = 0
    tokens_in: int = 0
    tokens_out: int = 0
    raw: str = ""
    # 模型有没有自己说过「这条我拿不准」。只做展示，不参与判定
    notes: list = field(default_factory=list)


# ----------------------------------------------------------------------
# 配置读取
# ----------------------------------------------------------------------
# 各家 OpenAI 兼容端点。``auto`` 时按「有没有 Key」二选一 ——
# 没 Key 只能走本机 Ollama，有 Key 走云端。
PROVIDERS = {
    "ollama": {
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "deepseek-r1:7b",
        "label": "本机 Ollama",
    },
    "openai": {
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "label": "OpenAI",
    },
    "deepseek": {
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "label": "DeepSeek",
    },
    "dashscope": {
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "label": "通义千问",
    },
    "moonshot": {
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
        "label": "Moonshot",
    },
    "zhipu": {
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4-flash",
        "label": "智谱 GLM",
    },
}


def enabled() -> bool:
    """配置层面是否开启。这里只看开关，不做网络探测。"""
    return bool(getattr(settings, "AUDIT_LLM_ENABLED", False))


def resolve() -> dict:
    """算出实际生效的 provider / base_url / model / key。

    优先级：显式配置 > provider 预设。``auto`` 的语义是
    「填了 Key 就当云端，没填就当本机」—— 这样 `.env` 里只加一行 Key
    就能切换，不用同时记住三个变量名。
    """
    provider = (getattr(settings, "AUDIT_LLM_PROVIDER", "") or "auto").strip().lower()
    key = getattr(settings, "AUDIT_LLM_API_KEY", "") or ""
    if provider == "auto":
        provider = "openai" if key else "ollama"
    preset = PROVIDERS.get(provider, {})
    return {
        "provider": provider,
        "label": preset.get("label", provider),
        "base_url": (getattr(settings, "AUDIT_LLM_BASE_URL", "") or "").strip()
        or preset.get("base_url", ""),
        "model": (getattr(settings, "AUDIT_LLM_MODEL", "") or "").strip()
        or preset.get("model", ""),
        "api_key": key,
        "local": provider == "ollama",
    }


def _base_url() -> str:
    return (resolve()["base_url"] or "").rstrip("/")


def _model() -> str:
    return resolve()["model"] or ""


# 本地与云端的默认上限。本地那组是 7B 在 CPU 上的实测体感：
# 一条说明 14 秒、一批 8 条 15 秒，再多就会把一次扫描拖成半小时。
# 云端快一个数量级，上限可以放开，但仍然不是无限 —— 审计报告要有人看。
_LOCAL_LIMITS = {"timeout": 120.0, "batch": 8, "max_rows": 240, "max_findings": 8}
_CLOUD_LIMITS = {"timeout": 45.0, "batch": 16, "max_rows": 1500, "max_findings": 40}


def limits() -> dict:
    """当前生效的上限。配置里显式写了就用写的，写 0 表示跟随 provider。"""
    local = resolve()["local"]
    chosen = dict(_LOCAL_LIMITS if local else _CLOUD_LIMITS)
    overrides = {
        "timeout": float(getattr(settings, "AUDIT_LLM_TIMEOUT", 0) or 0),
        "batch": int(getattr(settings, "AUDIT_LLM_BATCH_SIZE", 0) or 0),
        "max_rows": int(getattr(settings, "AUDIT_LLM_MAX_ROWS", 0) or 0),
        "max_findings": int(getattr(settings, "AUDIT_LLM_MAX_FINDINGS", 0) or 0),
    }
    for key, value in overrides.items():
        if value:
            chosen[key] = value
    chosen["local"] = local
    return chosen


def _timeout() -> float:
    return float(limits()["timeout"])


def _api_key() -> str:
    return resolve()["api_key"]


def _endpoint(path: str = "/chat/completions") -> str:
    base = _base_url()
    if not base:
        raise LLMUnavailable("未配置 AUDIT_LLM_BASE_URL")
    # 允许把 base_url 配成 http://host:port（不带 /v1）也能用
    if base.endswith("/v1"):
        return base + path
    if "/v1" in base:
        return base + path
    return base + "/v1" + path


def describe() -> dict:
    """给接口/报告展示的模型状态，不含 Key 本身。"""
    conf = resolve()
    return {
        "enabled": enabled(),
        "provider": conf["provider"],
        "provider_label": conf["label"],
        "model": conf["model"],
        "base_url": conf["base_url"],
        "local": conf["local"],
        "has_key": bool(conf["api_key"]),
        "max_rounds": int(getattr(settings, "AUDIT_LLM_MAX_ROUNDS", 2) or 0),
    }


# ----------------------------------------------------------------------
# 可用性探测
# ----------------------------------------------------------------------
def probe(force: bool = False) -> tuple[bool, str]:
    """探一次模型服务，结果缓存 60 秒。

    :return: (是否可用, 不可用的原因)
    """
    if not enabled():
        return False, "AUDIT_LLM_ENABLED=false"

    now = time.monotonic()
    if not force and now - _probe_cache["at"] < _PROBE_TTL_SECONDS:
        return _probe_cache["ok"], _probe_cache["reason"]

    ok, reason = False, ""
    try:
        # 一次极小的调用：只要它能回 200，就说明端点、模型名、鉴权都对
        chat_raw(
            [{"role": "user", "content": "ok"}],
            max_tokens=4,
            timeout=min(_timeout(), 15.0),
        )
        ok = True
    except LLMError as exc:
        reason = str(exc)
    except Exception as exc:  # noqa: BLE001  探测失败不该让扫描挂掉
        reason = f"{type(exc).__name__}: {exc}"

    _probe_cache.update({"at": now, "ok": ok, "reason": reason})
    if not ok:
        logger.info("审计模型不可用，本次走纯规则链路：%s", reason)
    return ok, reason


def reset_probe() -> None:
    """测试用：清掉探测缓存。"""
    _probe_cache.update({"at": 0.0, "ok": False, "reason": ""})


# ----------------------------------------------------------------------
# 底层调用
# ----------------------------------------------------------------------
def chat_raw(
    messages: list,
    *,
    max_tokens: int = 700,
    temperature: float = 0.0,
    timeout: Optional[float] = None,
) -> dict:
    """发一次 chat/completions，返回原始响应 dict。"""
    payload = {
        "model": _model(),
        "messages": messages,
        "temperature": temperature,
        "stream": False,
        "max_tokens": max_tokens,
        # Ollama 认这个字段；云端会忽略未知字段
        "options": {"num_ctx": 4096, "num_predict": max_tokens},
    }
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    headers = {"Content-Type": "application/json"}
    key = _api_key()
    # Ollama 不校验 Key，但远端要。留空时给一个占位，免得某些网关拒空头
    headers["Authorization"] = f"Bearer {key or 'local'}"

    request = urllib.request.Request(
        _endpoint(), data=body, headers=headers, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout or _timeout()) as response:
            return json.loads(response.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:200]
        except Exception:  # noqa: BLE001
            pass
        # 4xx 里 408/429 是暂时的，但审计是手动触发的，重试没意义
        raise LLMUnavailable(f"HTTP {exc.code} {detail}".strip()) from exc
    except urllib.error.URLError as exc:
        raise LLMUnavailable(f"连接失败：{exc.reason}") from exc
    except (TimeoutError, OSError) as exc:
        raise LLMUnavailable(f"请求异常：{type(exc).__name__}: {exc}") from exc


def chat_json(
    system: str,
    user: str,
    *,
    max_tokens: int = 700,
    temperature: float = 0.0,
) -> LLMResult:
    """要模型输出一段 JSON，返回解析后的 dict + 用量。

    :raises LLMUnavailable: 连不上/超时
    :raises LLMBadOutput: 返回内容里找不到合法 JSON
    """
    started = time.perf_counter()
    response = chat_raw(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        max_tokens=max_tokens,
        temperature=temperature,
    )

    choices = response.get("choices") or []
    if not choices:
        raise LLMBadOutput("响应里没有 choices")
    message = choices[0].get("message") or {}
    content = message.get("content") or ""
    # 部分推理模型把思考放在单独字段，正文可能是空的
    if not content and message.get("reasoning_content"):
        content = message["reasoning_content"]

    usage = response.get("usage") or {}
    result = LLMResult(
        data={},
        model=response.get("model") or _model(),
        ms=int((time.perf_counter() - started) * 1000),
        tokens_in=int(usage.get("prompt_tokens") or 0),
        tokens_out=int(usage.get("completion_tokens") or 0),
        raw=content,
    )
    parsed = extract_json(content)
    if parsed is None:
        raise LLMBadOutput(
            "返回内容不是 JSON："
            + (content or "<empty>").replace("\n", " ")[:160]
        )
    result.data = parsed
    return result


def chat_text(
    system: str,
    user: str,
    *,
    max_tokens: int = 900,
    temperature: float = 0.2,
) -> LLMResult:
    """要模型直接输出一段正文，不套 JSON。

    写说明这一类任务要走这条，不要走 :func:`chat_json` —— 实测 7B
    在「请输出 JSON」的暗示下会把整段说明塞进 ``{"detail": "..."}``，
    一旦被 max_tokens 截断就变成不可解析的半截 JSON，而它本来只想写段话。
    为了「结构化」把纯文本生成包进 JSON，是不必要的失败点。

    :raises LLMUnavailable: 连不上/超时
    :raises LLMBadOutput: 返回空内容
    """
    started = time.perf_counter()
    response = chat_raw(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        max_tokens=max_tokens,
        temperature=temperature,
    )

    choices = response.get("choices") or []
    if not choices:
        raise LLMBadOutput("响应里没有 choices")
    message = choices[0].get("message") or {}
    content = (message.get("content") or "").strip()
    if not content and message.get("reasoning_content"):
        content = str(message["reasoning_content"]).strip()
    if not content:
        finish = choices[0].get("finish_reason") or "?"
        # 推理模型把 token 预算全花在思考上时就是这个现象，提示要调大上限
        raise LLMBadOutput(f"返回内容为空（finish_reason={finish}）")

    usage = response.get("usage") or {}
    return LLMResult(
        data={"text": content},
        model=response.get("model") or _model(),
        ms=int((time.perf_counter() - started) * 1000),
        tokens_in=int(usage.get("prompt_tokens") or 0),
        tokens_out=int(usage.get("completion_tokens") or 0),
        raw=content,
    )


# ----------------------------------------------------------------------
# 容错解析
# ----------------------------------------------------------------------
_FENCE = ("```json", "```JSON", "```")


def _strip_fence(text: str) -> str:
    stripped = text.strip()
    for fence in _FENCE:
        if stripped.startswith(fence):
            stripped = stripped[len(fence):]
            break
    if stripped.rstrip().endswith("```"):
        stripped = stripped.rstrip()[:-3]
    return stripped.strip()


def extract_json(text: str) -> Optional[dict]:
    """从一段可能很脏的文本里抠出第一个 JSON object。

    本地 7B 的实测输出形如 ``\\n\\n{"items":[...]}``，
    有时前面还有一句「好的，以下是结果：」。策略是：

    1. 直接 ``json.loads``（最干净的路径）；
    2. 去掉 markdown 围栏再试；
    3. 从每个 ``{`` 位置用 ``raw_decode`` 试一次，取第一个成功的。

    第 3 步比正则截取稳：它靠的是解析器的括号平衡，
    不会因为字符串里出现 ``}`` 就提前截断。
    """
    if not text:
        return None

    for candidate in (text, _strip_fence(text)):
        try:
            loaded = json.loads(candidate)
        except (ValueError, TypeError):
            continue
        if isinstance(loaded, dict):
            return loaded
        if isinstance(loaded, list):
            # 少数模型会直接吐一个数组，包一层让它符合契约
            return {"items": loaded}

    decoder = json.JSONDecoder()
    for index, char in enumerate(text):
        if char != "{":
            continue
        try:
            loaded, _ = decoder.raw_decode(text[index:])
        except ValueError:
            continue
        if isinstance(loaded, dict):
            return loaded
    return None


# ----------------------------------------------------------------------
# 类型与枚举校验
# ----------------------------------------------------------------------
def as_int(value: Any) -> Optional[int]:
    """尽力转成正整数，转不了返回 None。

    模型会把 ``target_id`` 吐成 ``"admin"`` 或 ``"#90"``，
    这里统一成「要么是干净的整数，要么什么都没有」——
    绝不把字符串塞进后面要比较大小的字段。
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str):
        text = value.strip().lstrip("#").replace("＃", "")
        if text.isdigit():
            number = int(text)
            return number if number > 0 else None
    return None


def in_enum(value: Any, allowed) -> Optional[str]:
    """值在枚举内就返回它，否则 None。大小写与空白都容忍。"""
    if not isinstance(value, str):
        return None
    text = value.strip().lower()
    return text if text in allowed else None
