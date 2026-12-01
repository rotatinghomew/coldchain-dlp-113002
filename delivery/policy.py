"""分类与分派的当前事实。

分类只按“已登记且经确认”来判定：未登记即未知，未知一律不可交付。
来源（原文/衍生物）与分类是两个独立维度，衍生物不会自动继承来源的交付权，
每个读者版本必须各自有已确认的分类。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, Mapping


@dataclass(frozen=True)
class Classification:
    attribute: str
    label: str
    authority: str
    version: int

    @classmethod
    def from_dict(cls, item: Mapping) -> "Classification":
        return cls(
            attribute=str(item["attribute"]),
            label=str(item["label"]),
            authority=str(item["authority"]),
            version=int(item["version"]),
        )


@dataclass(frozen=True)
class Purpose:
    carrier: str
    orders: tuple
    labels: frozenset
    can_read_picture: bool

    @classmethod
    def from_dict(cls, item: Mapping) -> "Purpose":
        return cls(
            carrier=str(item["carrier"]),
            orders=tuple(item["orders"]),
            labels=frozenset(item["labels"]),
            can_read_picture=bool(item["can_read_picture"]),
        )

    def covers(self, order: str) -> bool:
        return order in self.orders


class Policy:
    """由观测到的第三方事实构造的只读策略快照。"""

    def __init__(self, classifications: Iterable[Classification], purposes: Iterable[Purpose]):
        self.classifications = {c.attribute: c for c in classifications}
        self.purposes = {p.carrier: p for p in purposes}

    @classmethod
    def from_facts(cls, classifications: Iterable[Mapping], purposes: Iterable[Mapping]) -> "Policy":
        return cls(
            (Classification.from_dict(c) for c in classifications),
            (Purpose.from_dict(p) for p in purposes),
        )

    def label_of(self, attribute: str) -> str | None:
        item = self.classifications.get(attribute)
        return item.label if item else None

    def authority_of(self, attribute: str) -> str | None:
        item = self.classifications.get(attribute)
        return item.authority if item else None

    def version_of(self, attribute: str) -> int | None:
        item = self.classifications.get(attribute)
        return item.version if item else None

    def purpose(self, carrier: str) -> Purpose | None:
        return self.purposes.get(carrier)

    def label_version(self, attribute: str) -> tuple:
        """审核记录用：把“按哪一版分类判定”写进版本指纹。"""
        item = self.classifications.get(attribute)
        if item is None:
            return ("unclassified",)
        return (item.label, item.authority, item.version)


def is_deliverable(policy: Policy, carrier: str, order: str, attribute: str,
                   requires_picture: bool = False) -> bool:
    purpose = policy.purpose(carrier)
    if purpose is None or not purpose.covers(order):
        return False
    label = policy.label_of(attribute)
    if label is None or label not in purpose.labels:
        return False
    if requires_picture and not purpose.can_read_picture:
        return False
    return True
