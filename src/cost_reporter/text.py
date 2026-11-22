from __future__ import annotations

import math
import re

_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def normalize_token(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, float) and math.isnan(value):
        return ""
    token = _NON_ALNUM.sub("_", str(value).strip().lower())
    return token.strip("_")


def compact(token: str) -> str:
    return token.replace("_", "")


def title_from_id(token: str) -> str:
    return " ".join(part.capitalize() for part in token.split("_") if part)


def format_inr(value: float, decimals: int = 0) -> str:
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ""
    negative = value < 0
    text = f"{abs(value):.{decimals}f}"
    integer, _, fraction = text.partition(".")
    if len(integer) > 3:
        head, tail = integer[:-3], integer[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        if head:
            groups.insert(0, head)
        integer = ",".join(groups + [tail])
    result = integer + (f".{fraction}" if decimals else "")
    if negative and result.strip("0.,"):
        result = "-" + result
    return result
