import logging
import openai
from google import genai
from google.genai import types
import anthropic
from modules.config import settings

logger = logging.getLogger(__name__)

openai.api_key = settings.openai_api_key

# Explicit timeouts so a hung provider can't hold a request open for the SDK
# default (10 minutes). Applies per attempt.
LLM_TIMEOUT_SECONDS = 60.0
LLM_MAX_RETRIES = 2
# Gemini retries 429s with backoff (~10s total at 3 attempts). Keep it short so a
# quota error reaches the Kimi fallback quickly instead of stalling a live answer.
GEMINI_ATTEMPTS = 2

_openai_client = openai.AsyncOpenAI(
    api_key=settings.openai_api_key,
    timeout=LLM_TIMEOUT_SECONDS,
    max_retries=LLM_MAX_RETRIES,
)
_kimi_client = openai.AsyncOpenAI(
    api_key=settings.kimi_api_key or "unset",
    base_url=settings.kimi_base_url,
    timeout=LLM_TIMEOUT_SECONDS,
    max_retries=0,  # the fallback path is already a retry; don't stack delays
)
_gemini_client = genai.Client(
    api_key=settings.gemini_api_key,
    http_options=types.HttpOptions(
        timeout=int(LLM_TIMEOUT_SECONDS * 1000),  # milliseconds
        retry_options=types.HttpRetryOptions(attempts=GEMINI_ATTEMPTS),
    ),
)
_anthropic_client = anthropic.AsyncAnthropic(
    api_key=settings.anthropic_api_key,
    timeout=LLM_TIMEOUT_SECONDS,
    max_retries=LLM_MAX_RETRIES,
)

GEMINI_MODEL = "gemini-3.8-flash"  # OCR / non-live work
GEMINI_ANSWER_MAX_TOKENS = 3000
ANTHROPIC_MODEL = "claude-opus-5-5"  # OCR / heavy extraction
# Live coaching answers: Sonnet is as fast to first token here and far cheaper than Opus.
ANTHROPIC_ANSWER_MODEL = "claude-sonnet-5-5"

# Answers are meant to be glanced at mid-interview: moderate temperature for steady
# wording, and a hard output cap. Thinking models spend part of max_tokens on reasoning,
# so they get a larger ceiling than the visible answer needs.
ANSWER_TEMPERATURE = 0.4
ANSWER_MAX_TOKENS = 1500
ANSWER_MAX_TOKENS_THINKING = 6000
# On a safety-classifier refusal the API re-runs the request on Anthropic's
# recommended fallback model inside the same call.
ANTHROPIC_BETAS = ["server-side-fallback-2026-07-01"]
ANTHROPIC_FALLBACKS = {"fallbacks": "default"}

DIAGRAM_KEYWORDS = {"flow", "diagram", "sequence", "architecture", "visualize", "chart", "graph", "steps", "flowchart"}

DIAGRAM_SYSTEM_ADDENDUM = """
When a visual diagram would help, output it as a mermaid code block:
```mermaid
graph TD
    A --> B
```
Use mermaid syntax only. Supported: graph, sequenceDiagram, flowchart, classDiagram, erDiagram.
"""

def needs_diagram_hint(prompt: str) -> bool:
    return bool(DIAGRAM_KEYWORDS & set(prompt.lower().split()))


def _b64(image: tuple[bytes, str]) -> tuple[str, str]:
    import base64
    data, mime = image
    return base64.b64encode(data).decode(), mime


async def stream_openai(prompt: str, history: list = None, system_prompt: str | None = None,
                        image: tuple[bytes, str] | None = None):
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": str(system_prompt)})
    if history:
        for chat in history:
            messages.append({"role": "user", "content": chat["query"]})
            messages.append({"role": "assistant", "content": chat["response"]})
    if image:
        b64, mime = _b64(image)
        content = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
        ]
    else:
        content = prompt
    messages.append({"role": "user", "content": content})

    response = await _openai_client.chat.completions.create(
        model="gpt-4o",
        messages=messages,
        temperature=ANSWER_TEMPERATURE,
        max_tokens=ANSWER_MAX_TOKENS,
        stream=True,
    )
    async for chunk in response:
        if chunk.choices and chunk.choices[0].delta.content:
            yield chunk.choices[0].delta.content


async def stream_kimi(prompt: str, history: list = None, system_prompt: str | None = None,
                      image: tuple[bytes, str] | None = None):
    """Kimi (Moonshot) via its OpenAI-compatible API. No temperature: some Kimi
    models only accept their fixed default and reject other values."""
    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": str(system_prompt)})
    if history:
        for chat in history:
            messages.append({"role": "user", "content": chat["query"]})
            messages.append({"role": "assistant", "content": chat["response"]})
    if image:
        b64, mime = _b64(image)
        content = [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}},
        ]
    else:
        content = prompt
    messages.append({"role": "user", "content": content})

    response = await _kimi_client.chat.completions.create(
        model=settings.kimi_model,
        messages=messages,
        max_tokens=ANSWER_MAX_TOKENS,
        stream=True,
        # Thinking mode adds ~15s before the first word; live answers can't wait.
        extra_body={"thinking": {"type": "disabled"}},
    )
    async for chunk in response:
        # Thinking models also stream delta.reasoning_content; only the answer is forwarded.
        if chunk.choices and chunk.choices[0].delta.content:
            yield chunk.choices[0].delta.content


def _with_fallback(primary, fallback):
    """Run `primary`; if it raises before producing any text, run `fallback` instead.
    Once text has been sent to the client we can't switch models mid-answer, so
    later errors propagate."""
    async def run(*args, **kwargs):
        started = False
        try:
            async for chunk in primary(*args, **kwargs):
                started = True
                yield chunk
            return
        except Exception as e:
            if started:
                raise
            logger.warning("LLM %s failed before first token (%s: %.120s); falling back to %s",
                           primary.__name__, type(e).__name__, e, fallback.__name__)
        async for chunk in fallback(*args, **kwargs):
            yield chunk
    run.__name__ = f"{primary.__name__}_with_{fallback.__name__}"
    return run


async def stream_gemini(prompt: str, history: list = None, system_prompt: str | None = None,
                        image: tuple[bytes, str] | None = None):
    contents = []
    if history:
        for chat in history:
            contents.append(types.Content(role="user", parts=[types.Part(text=chat["query"])]))
            contents.append(types.Content(role="model", parts=[types.Part(text=chat["response"])]))
    parts = [types.Part(text=prompt)]
    if image:
        parts.insert(0, types.Part.from_bytes(data=image[0], mime_type=image[1]))
    contents.append(types.Content(role="user", parts=parts))

    config = types.GenerateContentConfig(
        system_instruction=str(system_prompt) if system_prompt else None,
        temperature=ANSWER_TEMPERATURE,
        max_output_tokens=GEMINI_ANSWER_MAX_TOKENS,
        # Thinking adds seconds before the first word; live answers skip it.
        thinking_config=types.ThinkingConfig(thinking_budget=0),
    )

    # google-genai >= 2: generate_content_stream is a coroutine that returns the async iterator.
    stream = await _gemini_client.aio.models.generate_content_stream(
        model=settings.gemini_answer_model,
        contents=contents,
        config=config,
    )
    async for chunk in stream:
        if chunk.text:
            yield chunk.text


def _anthropic_system(system_prompt):
    """
    Plain string for ordinary prompts. For a SystemPrompt with a stable prefix,
    two blocks with a cache breakpoint after the stable one, so the role rules and
    job description are read from the prompt cache on every question in a session.
    """
    stable = getattr(system_prompt, "stable", "")
    text = str(system_prompt)
    if stable and text.startswith(stable) and len(text) > len(stable):
        return [
            {"type": "text", "text": stable, "cache_control": {"type": "ephemeral"}},
            {"type": "text", "text": text[len(stable):]},
        ]
    return text


async def stream_anthropic(prompt: str, history: list = None, system_prompt: str | None = None,
                           image: tuple[bytes, str] | None = None):
    messages = []
    if history:
        for chat in history:
            messages.append({"role": "user", "content": chat["query"]})
            messages.append({"role": "assistant", "content": chat["response"]})
    if image:
        b64, mime = _b64(image)
        content = [
            {"type": "image", "source": {"type": "base64", "media_type": mime, "data": b64}},
            {"type": "text", "text": prompt},
        ]
    else:
        content = prompt
    messages.append({"role": "user", "content": content})

    # Thinking is always on for this model; low effort keeps live answers fast.
    # (`temperature` is rejected by the API for these models, so it is not set.)
    kwargs = {
        "model": ANTHROPIC_ANSWER_MODEL,
        "max_tokens": ANSWER_MAX_TOKENS_THINKING,
        "messages": messages,
        "output_config": {"effort": "low"},
        "betas": ANTHROPIC_BETAS,
        "extra_body": ANTHROPIC_FALLBACKS,
    }
    if system_prompt:
        kwargs["system"] = _anthropic_system(system_prompt)

    async with _anthropic_client.beta.messages.stream(**kwargs) as stream:
        # text_stream yields only text deltas; thinking and fallback blocks are skipped.
        async for text in stream.text_stream:
            if text:
                yield text


# Only Gemini is funded right now. Whatever a client asks for, route to an enabled
# provider so old app versions that still send "openai"/"anthropic" keep working.
# Add names here to turn the others back on.
ENABLED_PROVIDERS = {"gemini"}
DEFAULT_PROVIDER = "gemini"


def resolve_provider(provider: str | None) -> str:
    p = (provider or "").lower()
    if p == "claude":
        p = "anthropic"
    return p if p in ENABLED_PROVIDERS else DEFAULT_PROVIDER


def select_stream(provider: str):
    """Return the streaming generator function for the given provider."""
    p = resolve_provider(provider)
    if p == "gemini":
        return _with_fallback(stream_gemini, stream_kimi) if settings.kimi_api_key else stream_gemini
    if p == "kimi":
        return stream_kimi
    if p in ("anthropic", "claude"):
        return stream_anthropic
    return stream_openai



async def generate_response(prompt: str, model_type: str = "openai", history: list = None):
    """
    Generate a non-streaming response from the specified LLM model.
    """
    try:
        if model_type == "openai":
            messages = []
            if history:
                for chat in history:
                    messages.append({"role": "user", "content": chat["query"]})
                    messages.append({"role": "assistant", "content": chat["response"]})
            messages.append({"role": "user", "content": prompt})

            response = await _openai_client.chat.completions.create(
                model="gpt-4o",
                messages=messages,
                stream=False,
            )
            return response.choices[0].message.content

        elif model_type == "gemini":
            contents = []
            if history:
                for chat in history:
                    contents.append(types.Content(role="user", parts=[types.Part(text=chat["query"])]))
                    contents.append(types.Content(role="model", parts=[types.Part(text=chat["response"])]))
            contents.append(types.Content(role="user", parts=[types.Part(text=prompt)]))

            response = await _gemini_client.aio.models.generate_content(
                model=GEMINI_MODEL,
                contents=contents,
            )
            return response.text

    except Exception as e:
        print(f"Error generating response from {model_type}: {e}")
        return None
