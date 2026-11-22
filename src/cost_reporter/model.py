from __future__ import annotations

from dataclasses import dataclass, field

import pandas as pd


@dataclass
class Block:
    df: pd.DataFrame | None
    title: str | None = None
    note: str | None = None
    money: list[str] = field(default_factory=list)
    integers: list[str] = field(default_factory=list)
    numbers: list[str] = field(default_factory=list)
    percents: list[str] = field(default_factory=list)
    dates: list[str] = field(default_factory=list)
    whole_rupees: bool = False
    chart: dict | None = None


@dataclass
class Sheet:
    name: str
    blocks: list[Block]
    description: str | None = None
