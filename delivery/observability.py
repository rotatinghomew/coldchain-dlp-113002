"""从设备读取第三方事实，并把“当前事实是否仍与批准时一致”变成可验证的判断。

订单联系人补录、图件受众更正都会改变事实数组。服务不会缓存一个旧分类去继续
发放：每次构造/续取都读取当前事实，并用分类版本参与材料指纹。指纹变了，
旧批准即失效，受影响的包只能重新走当前分派。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass

from .content import Document, OrderSnapshot
from .errors import DeviceError
from .policy import Policy

FACT_KINDS = ("orders", "documents", "classifications", "purposes")


def _digest(value) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass
class Facts:
    orders: dict          # order -> OrderSnapshot（当前修订）
    documents: dict       # doc -> Document
    policy: Policy
    tokens: dict          # 类别 -> 摘要，用于判断事实是否已变

    def order_for(self, order: str) -> OrderSnapshot | None:
        return self.orders.get(order)

    def documents_for(self, order: str):
        return [d for d in self.documents.values() if d.order == order]


def observe(device) -> Facts:
    raw = {kind: device.facts(kind) for kind in FACT_KINDS}
    orders = {}
    for item in raw["orders"]:
        snapshot = OrderSnapshot.from_dict(item)
        orders[snapshot.order] = snapshot
    documents = {}
    for item in raw["documents"]:
        document = Document.from_dict(item)
        documents[document.doc] = document
    policy = Policy.from_facts(raw["classifications"], raw["purposes"])
    tokens = {kind: _digest(raw[kind]) for kind in FACT_KINDS}
    return Facts(orders=orders, documents=documents, policy=policy, tokens=tokens)


def ensure_supported(device) -> None:
    """启动自检：只使用设备声明支持的动作。"""
    try:
        actions = set(device.health())
    except DeviceError:
        return
    needed = {"store-page", "delete-page", "dispatch-page", "confirm-receipt"}
    if not needed <= actions:
        raise DeviceError(f"设备缺少必要动作: {sorted(needed - actions)}")
