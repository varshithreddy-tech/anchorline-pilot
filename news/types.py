from dataclasses import dataclass, field
from datetime import datetime


@dataclass
class RawItem:
    source_key: str
    url: str
    title: str
    summary: str
    published_at: datetime
    ticker: str | None = None
    company: str = ""
    extra: dict = field(default_factory=dict)
