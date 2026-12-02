from __future__ import annotations

from collections.abc import Iterable
from functools import wraps
import json
import re
from typing import Any

import astrbot.api.message_components as Comp
from astrbot.api import logger

if __package__:
    from .url_parser import SegmentKind, split_image_urls
else:
    from url_parser import SegmentKind, split_image_urls


_PATCH_MARK = "_url2img_img_urls_patch_installed"
_PATCH_VERSION = 10
_PATCH_VERSION_ATTR = "_url2img_img_urls_patch_version"
_ORIGINAL_QUERY_ATTR = "_url2img_original_query"
_REQUEST_TIMEOUT_SECONDS = 600.0
_TRIGGER_WORD = "img"
_TRIGGER_MODE = "prefix"
_IMAGE_INTENT = re.compile(
    r"^(?:(?:请|麻烦|能不能|可以|能|帮我|给我|再|那就|那|你)\s*)*"
    r"(?:(?:来\s*(?:一|几)?\s*张|发(?:送)?|拍|画|绘制|生成|做|制作)"
    r"[^。！？!?\n]{0,24}?(?:自拍|照片|相片|图片|插画|头像|肖像|图)"
    r"|(?:画|绘制)(?:一|几|个|只|幅|张)\S)"
    r"|^(?:(?:please|can you|could you|would you)\s+)*"
    r"(?:send|take|show|draw|make|generate|create)\b[^.!?\n]{0,80}"
    r"\b(?:selfie|photo|picture|image|portrait|illustration)\b",
    re.IGNORECASE,
)


def install_openai_img_urls_patch(
    request_timeout_seconds: int | float = 600,
    trigger_word: str = "img",
    trigger_mode: str = "prefix",
) -> bool:
    """Let AstrBot treat OpenAI-compatible ``choice.img_urls`` as usable output."""
    global _REQUEST_TIMEOUT_SECONDS, _TRIGGER_WORD, _TRIGGER_MODE
    try:
        configured_timeout = float(request_timeout_seconds)
        if configured_timeout <= 0:
            raise ValueError
        _REQUEST_TIMEOUT_SECONDS = configured_timeout
    except (TypeError, ValueError):
        logger.warning(
            f"url2img invalid request timeout {request_timeout_seconds!r}; using 600 seconds."
        )
        _REQUEST_TIMEOUT_SECONDS = 600.0
    _TRIGGER_WORD = str(trigger_word or "").strip()
    _TRIGGER_MODE = (
        trigger_mode if trigger_mode in {"prefix", "suffix", "contains"} else "prefix"
    )

    try:
        from astrbot.core.message.message_event_result import MessageChain
        from astrbot.core.provider.entities import LLMResponse, TokenUsage
        from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
    except Exception as exc:
        logger.warning(f"url2img failed to import OpenAI provider patch targets: {exc}")
        return False

    if (
        getattr(ProviderOpenAIOfficial, _PATCH_MARK, False)
        and getattr(ProviderOpenAIOfficial, _PATCH_VERSION_ATTR, None) == _PATCH_VERSION
    ):
        return True
    if getattr(ProviderOpenAIOfficial, _PATCH_MARK, False):
        uninstall_openai_img_urls_patch()

    original_query = ProviderOpenAIOfficial._query

    @wraps(original_query)
    async def patched_query(self, payloads: dict, tools, **query_kwargs):
        self._url2img_last_completion = None
        is_image_request = _is_image_request(payloads)
        if not is_image_request:
            return await original_query(
                self,
                payloads,
                tools,
                **query_kwargs,
            )

        _disable_openai_sdk_retries(self)
        _wrap_completion_create(self)
        # AstrBot counts total attempts, including the initial request.
        query_kwargs["request_max_retries"] = 1
        try:
            return await original_query(
                self,
                payloads,
                tools,
                **query_kwargs,
            )
        except Exception as exc:
            completion = getattr(self, "_url2img_last_completion", None)
            image_urls = _dedupe(
                [*_extract_img_urls(completion), *_extract_img_urls_from_error(exc)]
            )
            valid_urls = [
                url
                for url in image_urls
                if isinstance(url, str) and url.startswith(("http://", "https://"))
            ]
            # Provider exceptions trigger AstrBot's fallback-model loop. Never
            # re-raise an image request: return recovered URLs when available,
            # otherwise turn the failure into a terminal user-facing response.
            output = _image_url_content(valid_urls) if valid_urls else "生图失败"
            chain = MessageChain(chain=[Comp.Plain(output)])

            response = LLMResponse(
                role="assistant",
                result_chain=chain,
                raw_completion=completion,
                id=getattr(completion, "id", None),
            )
            usage = getattr(completion, "usage", None)
            if usage:
                response.usage = _extract_usage(self, usage, TokenUsage)

            if valid_urls:
                logger.info(
                    f"url2img recovered {len(valid_urls)} image URL(s) after provider error."
                )
            else:
                logger.warning(
                    "url2img stopped image generation after one failed attempt; "
                    f"fallback models will not be invoked: {type(exc).__name__}: {exc}"
                )
            return response

    original_client_create = ProviderOpenAIOfficial.__init__

    @wraps(original_client_create)
    def patched_init(self, *args, **kwargs):
        original_client_create(self, *args, **kwargs)
        _wrap_completion_create(self)

    setattr(ProviderOpenAIOfficial, _ORIGINAL_QUERY_ATTR, original_query)
    setattr(ProviderOpenAIOfficial, "_url2img_original_init", original_client_create)
    ProviderOpenAIOfficial._query = patched_query
    ProviderOpenAIOfficial.__init__ = patched_init
    setattr(ProviderOpenAIOfficial, _PATCH_MARK, True)
    setattr(ProviderOpenAIOfficial, _PATCH_VERSION_ATTR, _PATCH_VERSION)
    logger.info("url2img installed OpenAI choice.img_urls compatibility patch.")
    return True


def _disable_openai_sdk_retries(provider: Any) -> None:
    """Disable the OpenAI SDK's own retries for non-idempotent image requests."""
    client = getattr(provider, "client", None)
    if client is None:
        return
    try:
        client.max_retries = 0
    except Exception as exc:
        logger.warning(f"url2img failed to disable OpenAI SDK retries: {exc}")


def uninstall_openai_img_urls_patch() -> None:
    try:
        from astrbot.core.provider.sources.openai_source import ProviderOpenAIOfficial
    except Exception:
        return

    original_query = getattr(ProviderOpenAIOfficial, _ORIGINAL_QUERY_ATTR, None)
    original_init = getattr(ProviderOpenAIOfficial, "_url2img_original_init", None)
    if original_query:
        ProviderOpenAIOfficial._query = original_query
    if original_init:
        ProviderOpenAIOfficial.__init__ = original_init
    if hasattr(ProviderOpenAIOfficial, _ORIGINAL_QUERY_ATTR):
        delattr(ProviderOpenAIOfficial, _ORIGINAL_QUERY_ATTR)
    if hasattr(ProviderOpenAIOfficial, "_url2img_original_init"):
        delattr(ProviderOpenAIOfficial, "_url2img_original_init")
    setattr(ProviderOpenAIOfficial, _PATCH_MARK, False)
    if hasattr(ProviderOpenAIOfficial, _PATCH_VERSION_ATTR):
        delattr(ProviderOpenAIOfficial, _PATCH_VERSION_ATTR)


def _wrap_completion_create(provider: Any) -> None:
    completions = getattr(getattr(provider.client, "chat", None), "completions", None)
    if completions is None:
        return

    original_create = getattr(completions, "create", None)
    if original_create is None:
        return
    if getattr(original_create, "_url2img_wrapped", False):
        if getattr(original_create, "_url2img_wrapper_version", None) == _PATCH_VERSION:
            return
        original_create = getattr(original_create, "__wrapped__", original_create)

    @wraps(original_create)
    async def wrapped_create(*args, **kwargs):
        # AstrBot's provider defaults to 120 seconds. Image services often
        # finish just after that deadline, at which point their URL can no
        # longer reach the client. This affects waiting only, not retry count.
        prompt = _latest_user_text(kwargs)
        has_trigger = _matches_image_trigger(prompt)
        if has_trigger or _IMAGE_INTENT.match(prompt.lstrip()):
            kwargs.setdefault("timeout", _REQUEST_TIMEOUT_SECONDS)
            kwargs["messages"] = _with_image_persona(
                kwargs["messages"],
                preserve_suffix=has_trigger and _TRIGGER_MODE == "suffix",
            )
        completion = await original_create(*args, **kwargs)
        _inject_img_urls_as_message_content(completion)
        provider._url2img_last_completion = completion
        return completion

    setattr(wrapped_create, "_url2img_wrapped", True)
    setattr(wrapped_create, "_url2img_wrapper_version", _PATCH_VERSION)

    try:
        completions.create = wrapped_create
    except Exception as exc:
        logger.warning(f"url2img failed to wrap OpenAI completions.create: {exc}")


def _is_image_request(payloads: Any) -> bool:
    prompt = _latest_user_text(payloads)
    return _matches_image_trigger(prompt) or bool(_IMAGE_INTENT.match(prompt.lstrip()))


def _matches_image_trigger(prompt: str) -> bool:
    trigger = _TRIGGER_WORD
    if not prompt or not trigger:
        return False
    if _TRIGGER_MODE == "suffix":
        return prompt.rstrip().endswith(trigger)
    if _TRIGGER_MODE == "contains":
        return trigger in prompt
    return prompt.lstrip().startswith(trigger)


def _latest_user_text(payloads: Any) -> str:
    if not isinstance(payloads, dict):
        return ""
    messages = payloads.get("messages")
    if not isinstance(messages, Iterable) or isinstance(messages, (str, bytes)):
        return ""

    for message in reversed(list(messages)):
        if isinstance(message, dict) and message.get("role") == "user":
            return _message_text(message.get("content"))
    return ""


def _message_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, Iterable):
        return ""
    return "\n".join(
        part["text"]
        for part in content
        if isinstance(part, dict)
        and part.get("type") in {"text", "input_text"}
        and isinstance(part.get("text"), str)
    )


def _with_image_persona(messages: list[dict], *, preserve_suffix: bool) -> list[dict]:
    """Put the current persona context where user-prompt-only gateways can see it."""
    settings = []
    for message in messages:
        if isinstance(message, dict) and message.get("role") in {"system", "developer"}:
            if text := _message_text(message.get("content")).strip():
                settings.append(text)
    if not settings:
        return messages

    context = (
        "生成图片时以本次请求为准。“你的自拍”指当前扮演的角色本人。"
        "画该角色时，请把设定中的外貌、发型、服装和风格落实为具体画面。"
        "若用户指定了其他主体，就按指定主体绘制。"
        "只参考与画面有关的设定，避免把设定文字绘制到画面中。\n\n"
        "当前角色设定及系统上下文\n"
        + "\n\n".join(settings)
    )
    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if not isinstance(message, dict) or message.get("role") != "user":
            continue
        content = message.get("content")
        if isinstance(content, str):
            enhanced = (
                f"{context}\n\n{content}"
                if preserve_suffix
                else f"{content}\n\n{context}"
            )
        elif isinstance(content, list):
            enhanced = content.copy()
            for part_index, part in enumerate(content):
                text = _message_text([part])
                if text:
                    text = (
                        f"{context}\n\n{text}" if preserve_suffix else f"{text}\n\n{context}"
                    )
                    enhanced[part_index] = {
                        **part,
                        "text": text,
                    }
                    break
        else:
            return messages
        return [*messages[:index], {**message, "content": enhanced}, *messages[index + 1:]]
    return messages


def _extract_img_urls(completion: Any) -> list[str]:
    urls: list[str] = []
    choices = getattr(completion, "choices", None)
    if not isinstance(choices, Iterable):
        return urls

    for choice in choices:
        urls.extend(_coerce_str_list(getattr(choice, "img_urls", None)))
        urls.extend(_coerce_str_list(getattr(choice, "image_urls", None)))
        message = getattr(choice, "message", None)
        urls.extend(_coerce_str_list(getattr(message, "img_urls", None)))
        urls.extend(_coerce_str_list(getattr(message, "image_urls", None)))

    # Also cover additional fields preserved by Pydantic at deeper levels.
    urls.extend(_extract_img_urls_deep(completion))
    return _dedupe(urls)


def _extract_img_urls_from_error(error: Exception) -> list[str]:
    """Recover non-standard image URL fields attached to an API exception."""
    urls: list[str] = []
    for attr in ("completion", "result", "body"):
        urls.extend(_extract_img_urls_deep(getattr(error, attr, None)))

    response = getattr(error, "response", None)
    if response is not None:
        urls.extend(_extract_img_urls_deep(response))
        response_text = getattr(response, "text", None)
        urls.extend(_extract_img_urls_deep(response_text))
    return _dedupe(urls)


def _extract_img_urls_deep(value: Any, *, image_field: bool = False) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        if not image_field:
            try:
                return _extract_img_urls_deep(json.loads(value))
            except (json.JSONDecodeError, TypeError):
                # Some gateways put a JSON fragment in the exception text.
                if not re.search(r"(?:img|image)_urls?", value, re.IGNORECASE):
                    return []
        return re.findall(r"https?://[^\s\"'<>\\]+", value)
    if isinstance(value, dict):
        urls: list[str] = []
        for key, item in value.items():
            key_is_image = str(key).lower() in {
                "img_url",
                "img_urls",
                "image_url",
                "image_urls",
            }
            urls.extend(
                _extract_img_urls_deep(item, image_field=image_field or key_is_image)
            )
        return urls
    if isinstance(value, Iterable):
        urls: list[str] = []
        for item in value:
            urls.extend(_extract_img_urls_deep(item, image_field=image_field))
        return urls

    model_dump = getattr(value, "model_dump", None)
    if callable(model_dump):
        try:
            return _extract_img_urls_deep(model_dump(), image_field=image_field)
        except Exception:
            return []
    json_method = getattr(value, "json", None)
    if callable(json_method):
        try:
            return _extract_img_urls_deep(json_method(), image_field=image_field)
        except Exception:
            return []
    return []


def _inject_img_urls_as_message_content(completion: Any) -> None:
    choices = getattr(completion, "choices", None)
    if not isinstance(choices, Iterable):
        return

    for choice in choices:
        message = getattr(choice, "message", None)
        if message is None:
            continue
        content = getattr(message, "content", None)
        if isinstance(content, str) and content.strip():
            continue

        urls = _dedupe(
            [
                *_coerce_str_list(getattr(choice, "img_urls", None)),
                *_coerce_str_list(getattr(choice, "image_urls", None)),
                *_coerce_str_list(getattr(message, "img_urls", None)),
                *_coerce_str_list(getattr(message, "image_urls", None)),
            ],
        )
        valid_urls = [
            url
            for url in urls
            if isinstance(url, str) and url.startswith(("http://", "https://"))
        ]
        if not valid_urls:
            continue

        try:
            message.content = _image_url_content(valid_urls)
        except Exception as exc:
            logger.warning(f"url2img failed to inject img_urls into content: {exc}")


def _image_url_content(urls: list[str]) -> str:
    lines = []
    for url in urls:
        segments = split_image_urls(url)
        if len(segments) == 1 and segments[0].kind == SegmentKind.IMAGE_URL:
            lines.append(url)
        else:
            # Preserve image identity for CDN URLs without an image suffix.
            lines.append(f"![]({url})")
    return "\n".join(lines)


def _coerce_str_list(value: Any) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Iterable):
        return [item for item in value if isinstance(item, str)]
    return []


def _dedupe(urls: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    deduped: list[str] = []
    for url in urls:
        if url in seen:
            continue
        seen.add(url)
        deduped.append(url)
    return deduped


def _extract_usage(provider: Any, usage: Any, token_usage_type: type):
    extractor = getattr(provider, "_extract_usage", None)
    if callable(extractor):
        try:
            return extractor(usage)
        except Exception:
            pass
    return token_usage_type()
