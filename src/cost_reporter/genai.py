from __future__ import annotations

import re
from functools import lru_cache

_GEMINI = re.compile(
    r"\b(Gemini\s+\d+(?:\.\d+)?\s+(?:Flash[\s-]*Lite|Flash|Pro|Ultra|Nano)(?:\s+(?:Live|TTS|Native Audio))?)",
    re.IGNORECASE,
)
_OTHER = re.compile(
    r"\b(Claude\s+(?:\d+(?:\.\d+)?\s+)?(?:Opus|Sonnet|Haiku)(?:\s+\d+(?:\.\d+)?)?|Imagen\s*\d*(?:\s+(?:Fast|Ultra))?|Veo\s*\d*(?:\s+Fast)?|Llama\s*[\d.]+|Gemma\s*\d*|Text\s+Embedding|Embedding)",
    re.IGNORECASE,
)

CATEGORIES = ("input", "cached_input", "output", "thinking")
CATEGORY_LABELS = {
    "input": "Input tokens",
    "cached_input": "Cached input tokens",
    "output": "Output tokens",
    "thinking": "Thinking tokens",
}


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("-", " ")).strip().title().replace("Tts", "TTS")


def is_cache_storage(sku: str) -> bool:
    return bool(sku) and "storage" in sku.lower()


@lru_cache(maxsize=4096)
def parse_model(sku: str) -> str | None:
    if not sku:
        return None
    match = _GEMINI.search(sku) or _OTHER.search(sku)
    if not match:
        return None
    return _clean(match.group(1))


@lru_cache(maxsize=4096)
def classify_token_type(sku: str) -> str | None:
    if not sku or is_cache_storage(sku):
        return None
    text = sku.lower()
    if "input" in text:
        direction = "Input"
    elif "output" in text:
        direction = "Output"
    else:
        return None
    modality = ""
    for word, label in (("audio", "Audio"), ("video", "Video"), ("image", "Image"), ("text", "Text")):
        if word in text:
            modality = label
            break
    parts = []
    if "cache" in text or "caching" in text:
        parts.append("Cached")
    if "thinking" in text or "reasoning" in text:
        parts.append("Thinking")
    if modality:
        parts.append(modality)
    parts.append(direction)
    return " ".join(parts)


def token_category(token_type: str | None) -> str:
    if not token_type:
        return ""
    if token_type.startswith("Cached"):
        return "cached_input"
    if "Thinking" in token_type:
        return "thinking"
    if token_type.endswith("Output"):
        return "output"
    if token_type.endswith("Input"):
        return "input"
    return ""


@lru_cache(maxsize=4096)
def parse_tier(sku: str) -> str:
    text = (sku or "").lower()
    if "batch" in text:
        tier = "Batch"
    elif "priority" in text:
        tier = "Priority"
    elif "flex" in text:
        tier = "Flex"
    elif "global" in text:
        tier = "Global"
    elif "regional" in text:
        tier = "Regional"
    else:
        tier = "Standard"
    if "long context" in text or ">200k" in text or "> 200k" in text or "long input" in text:
        tier += " (long context)"
    return tier
