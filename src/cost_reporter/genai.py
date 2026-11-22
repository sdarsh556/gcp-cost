from __future__ import annotations

import re
from functools import lru_cache

_GEMINI = re.compile(
    r"\b(Gemini\s+\d+(?:\.\d+)?\s+(?:Flash[\s-]*Lite|Flash|Pro|Ultra|Nano)(?:\s+(?:Image|Live|TTS|Native Audio))?)",
    re.IGNORECASE,
)
_OTHER = re.compile(
    r"\b(Claude\s+(?:\d+(?:\.\d+)?\s+)?(?:Opus|Sonnet|Haiku)(?:\s+\d+(?:\.\d+)?)?|Imagen\s*\d*(?:\s+(?:Fast|Ultra))?|Veo\s*\d*(?:\s+Fast)?|Llama\s*[\d.]+|Gemma\s*\d*|Text\s+Embedding|Embedding)",
    re.IGNORECASE,
)


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text.replace("-", " ")).strip().title().replace("Tts", "TTS")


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
    if not sku:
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
    if "cache" in text:
        parts.append("Cached")
    if "thinking" in text or "reasoning" in text:
        parts.append("Thinking")
    if modality:
        parts.append(modality)
    parts.append(direction)
    return " ".join(parts)
