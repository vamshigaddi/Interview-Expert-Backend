import base64
from typing import AsyncIterator, Optional

from google import genai
from google.genai import types
from openai import AsyncOpenAI

from config import (
    GEMINI_API_KEY,
    LLM_MODEL,
    LLM_PROVIDER,
    OPENAI_API_KEY,
    OPENAI_LLM_MODEL,
)

_gemini_client: Optional[genai.Client] = None
_openai_client: Optional[AsyncOpenAI] = None

_OPENAI_MODEL_PREFIXES = ("gpt-", "o1", "o3", "o4", "chatgpt-")
_NO_CUSTOM_TEMP_PREFIXES = ("gpt-5", "gpt-6", "o1", "o3", "o4")


def is_openai_model(model_name: str) -> bool:
    """Return True if the model name belongs to an OpenAI chat/reasoning model."""
    return bool(model_name) and model_name.strip().lower().startswith(_OPENAI_MODEL_PREFIXES)


def resolve_llm_target(
    provider: str = "",
    model: str = "",
    openai_model: str = "",
) -> tuple[str, str]:
    """
    Resolve (provider, model_name) from explicit provider/model overrides and config defaults.
    Returns ("openai" | "gemini", model_name).
    """
    prov = (provider or LLM_PROVIDER or "").strip().lower()
    candidate_model = (model or LLM_MODEL or "").strip()
    fallback_openai = (openai_model or OPENAI_LLM_MODEL or "gpt-6-luna").strip()

    if prov == "openai":
        chosen = candidate_model if is_openai_model(candidate_model) else fallback_openai
        return "openai", chosen
    if prov == "gemini":
        return "gemini", candidate_model or "gemini-3.6-flash"

    if is_openai_model(candidate_model):
        return "openai", candidate_model
    return "gemini", candidate_model or "gemini-3.6-flash"


def get_gemini_client() -> genai.Client:
    """Return a lazily initialized shared Gemini client."""
    global _gemini_client
    if _gemini_client is None:
        if not GEMINI_API_KEY:
            raise RuntimeError("GEMINI_API_KEY is not configured on the server")
        _gemini_client = genai.Client(
            http_options={"api_version": "v1beta"},
            api_key=GEMINI_API_KEY,
        )
    return _gemini_client


def get_openai_client() -> AsyncOpenAI:
    """Return a lazily initialized shared AsyncOpenAI client."""
    global _openai_client
    if _openai_client is None:
        if not OPENAI_API_KEY:
            raise RuntimeError("OPENAI_API_KEY is not configured on the server")
        _openai_client = AsyncOpenAI(api_key=OPENAI_API_KEY)
    return _openai_client


def _build_gemini_contents(messages: list[dict]) -> list[types.Content]:
    """Convert provider-neutral turn dicts into Gemini Content objects."""
    contents: list[types.Content] = []
    for msg in messages:
        role = "model" if msg["role"] in ("model", "assistant") else "user"
        parts = []
        image_bytes = msg.get("image_bytes")
        if image_bytes:
            parts.append(
                types.Part.from_bytes(
                    data=image_bytes,
                    mime_type=msg.get("mime_type") or "image/jpeg",
                )
            )
        text = msg.get("text")
        if text:
            parts.append(types.Part.from_text(text=text))
        if parts:
            contents.append(types.Content(role=role, parts=parts))
    return contents


def _build_openai_messages(system_prompt: str, messages: list[dict]) -> list[dict]:
    """Convert system prompt and provider-neutral turns into OpenAI Chat Completions messages."""
    formatted: list[dict] = []
    if system_prompt:
        formatted.append({"role": "system", "content": system_prompt})

    for msg in messages:
        role = "assistant" if msg["role"] in ("model", "assistant") else "user"
        image_bytes = msg.get("image_bytes")
        text = msg.get("text") or ""

        if image_bytes and role == "user":
            mime_type = msg.get("mime_type") or "image/jpeg"
            b64_image = base64.b64encode(image_bytes).decode("ascii")
            content_parts: list[dict] = [
                {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{b64_image}"}},
            ]
            if text:
                content_parts.append({"type": "text", "text": text})
            formatted.append({"role": role, "content": content_parts})
        else:
            formatted.append({"role": role, "content": text})

    return formatted


async def stream_llm_response(
    system_prompt: str,
    messages: list[dict],
    provider: str = "",
    model: str = "",
    openai_model: str = "",
    temperature: Optional[float] = 0.7,
    max_output_tokens: Optional[int] = None,
) -> AsyncIterator[str]:
    """
    Stream text chunks from the configured LLM provider (Gemini or OpenAI).
    Each item in `messages` should be a dict with keys:
      - role: "user" | "assistant" | "model"
      - text: str
      - image_bytes: Optional[bytes]
      - mime_type: Optional[str]
    """
    resolved_provider, resolved_model = resolve_llm_target(provider, model, openai_model)

    if resolved_provider == "openai":
        client = get_openai_client()
        kwargs: dict = {
            "model": resolved_model,
            "messages": _build_openai_messages(system_prompt, messages),
            "stream": True,
        }
        if (
            temperature is not None
            and not resolved_model.lower().startswith(_NO_CUSTOM_TEMP_PREFIXES)
        ):
            kwargs["temperature"] = temperature
        if max_output_tokens is not None:
            kwargs["max_completion_tokens"] = max_output_tokens

        stream = await client.chat.completions.create(**kwargs)
        async for chunk in stream:
            if not chunk.choices:
                continue
            delta_text = chunk.choices[0].delta.content
            if delta_text:
                yield delta_text
        return

    client = get_gemini_client()
    config_kwargs: dict = {"system_instruction": system_prompt}
    if temperature is not None:
        config_kwargs["temperature"] = temperature
    if max_output_tokens is not None:
        config_kwargs["max_output_tokens"] = max_output_tokens

    gen_config = types.GenerateContentConfig(**config_kwargs)
    response_stream = await client.aio.models.generate_content_stream(
        model=resolved_model,
        contents=_build_gemini_contents(messages),
        config=gen_config,
    )
    async for chunk in response_stream:
        text = getattr(chunk, "text", None)
        if text:
            yield text
