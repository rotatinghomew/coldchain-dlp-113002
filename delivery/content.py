"""把订单/资料的实际来源与已确认分类转成可交付的净化内容。

关键点：
- 字段以订单当前修订为准，旧修订的字段一律不用。
- 图件的可见文字（labels）与元数据（metadata）分开判定；裁掉像素或某块标签
  不能连带清除仍附着在元数据里的说明。
- 每次判定都返回逐项原因，便于只暂缓受影响部分，并告诉经管人要补什么。
- 净化结果的指纹覆盖来源修订、读者、受众与每一处分类版本；同一来源的
  不同读者版本因而各自成立，谁也不能顶替谁。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from typing import Iterable, Mapping

from .policy import Policy, is_deliverable

_DOCUMENT_TYPES = {"picture-envelope", "curve", "rendered"}


@dataclass
class OrderSnapshot:
    order: str
    carrier: str
    revision: int
    fields: dict

    @classmethod
    def from_dict(cls, item: Mapping) -> "OrderSnapshot":
        return cls(
            order=str(item["order"]),
            carrier=str(item["carrier"]),
            revision=int(item["revision"]),
            fields=dict(item["fields"]),
        )


@dataclass
class Document:
    doc: str
    order: str
    source: str
    revision: int
    type: str
    payload: dict

    @classmethod
    def from_dict(cls, item: Mapping) -> "Document":
        """解析设备记录的资料。

        `payload` 是来源本体，必须由设备记录提供；请求方自带的内容不在此解析，
        以免请求里自称的“说明/部分文档”被当成已确认内容。
        """
        return cls(
            doc=str(item["doc"]),
            order=str(item["order"]),
            source=str(item["source"]),
            revision=int(item["revision"]),
            type=str(item["type"]),
            payload=dict(item["payload"]),
        )

    @classmethod
    def reference(cls, item: Mapping) -> "Document":
        """解析请求中的资料引用：只需要 doc/order/type/source，无需 payload。"""
        payload = item.get("payload")
        if payload is not None and not isinstance(payload, Mapping):
            raise ValueError("payload must be an object")
        return cls(
            doc=str(item["doc"]),
            order=str(item["order"]),
            source=str(item["source"]),
            revision=int(item["revision"]),
            type=str(item["type"]),
            payload={},
        )


@dataclass
class Sanitized:
    """单份材料、对某一路读者的净化结果。"""

    kind: str
    reference: str
    source: str
    source_revision: int
    carrier: str
    delivered: dict = field(default_factory=dict)
    withheld: list = field(default_factory=list)     # 只含属性名/原因，不含任何值
    decided: dict = field(default_factory=dict)      # 属性 -> 是否可交付
    problems: list = field(default_factory=list)     # 硬问题：来源缺失/不完整/引用过期

    @property
    def has_content(self) -> bool:
        return bool(self.delivered)

    @property
    def blocked(self) -> bool:
        # 只暂缓受影响的部分：有可交付内容就放行其余，缺失项作为补件提示。
        # 但来源不完整/provenance 可疑的硬问题使整份不可核准。
        return bool(self.problems) and not self.has_content or any(
            pr.startswith("incomplete:") or pr in {"unknown_document_type"}
            for pr in self.problems)

    def fingerprint(self, policy: Policy, audience: Iterable[str]) -> str:
        routing = sorted(
            (attribute, list(policy.label_version(attribute)))
            for attribute in self.decided
        )
        material = {
            "kind": self.kind,
            "reference": self.reference,
            "source": self.source,
            "source_revision": self.source_revision,
            "carrier": self.carrier,
            "audience": sorted(audience),
            "routing": routing,
            "delivered": self.delivered,
            "withheld": sorted(self.withheld),
            "problems": sorted(self.problems),
        }
        encoded = json.dumps(material, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _decide(policy: Policy, carrier: str, order: str, attribute: str,
            requires_picture: bool, result: Sanitized) -> bool:
    ok = is_deliverable(policy, carrier, order, attribute, requires_picture)
    result.decided[attribute] = ok
    if not ok:
        result.withheld.append(attribute)
    return ok


def sanitize_order(snapshot: OrderSnapshot, carrier: str, policy: Policy) -> Sanitized:
    result = Sanitized(
        kind="order", reference=snapshot.order, source=f"order:{snapshot.order}",
        source_revision=snapshot.revision, carrier=carrier,
    )
    for name in sorted(snapshot.fields):
        if _decide(policy, carrier, snapshot.order, name, False, result):
            result.delivered[name] = snapshot.fields[name]
    if not result.has_content:
        result.problems.append("nothing_deliverable")
    return result


def sanitize_document(document: Document, carrier: str, policy: Policy) -> Sanitized:
    result = Sanitized(
        kind="document", reference=document.doc, source=document.source,
        source_revision=document.revision, carrier=carrier,
    )
    type_name = document.type
    requires_picture = type_name == "picture-envelope"
    if type_name not in _DOCUMENT_TYPES:
        # 未登记的资料类型没有已确认分类，不能凭来源放行。
        result.decided[type_name] = False
        result.withheld.append(type_name)
        result.problems.append("unknown_document_type")
        return result
    if not _decide(policy, carrier, document.order, type_name, requires_picture, result):
        result.problems.append("type_not_deliverable")
        return result

    payload = document.payload
    if type_name == "picture-envelope":
        _sanitize_picture(document, carrier, policy, payload, result)
    elif type_name == "curve":
        _sanitize_curve(payload, document, carrier, policy, result)
    elif type_name == "rendered":
        _sanitize_rendered(payload, document, carrier, policy, result)

    if not result.has_content:
        result.problems.append("nothing_deliverable")
    return result


def _sanitize_picture(document: Document, carrier: str, policy: Policy, payload: dict,
                      result: Sanitized):
    pixels = payload.get("pixels")
    labels = payload.get("labels")
    if not isinstance(labels, list):
        result.problems.append("incomplete:labels")
        labels = None
    if pixels is None:
        result.problems.append("incomplete:pixels")
    else:
        result.delivered["pixels"] = pixels

    if labels is not None:
        visible = []
        for index, label in enumerate(labels):
            if not isinstance(label, Mapping) or "name" not in label:
                result.problems.append(f"incomplete:label[{index}]")
                continue
            name = str(label["name"])
            # 每个标签的名字按它自己的属性分类；未登记即未知，仅暂缓这一块。
            if _decide(policy, carrier, document.order, name, False, result):
                visible.append(dict(label))
        result.delivered["labels"] = visible

    metadata = payload.get("metadata")
    if metadata is not None:
        if not isinstance(metadata, Mapping):
            result.problems.append("incomplete:metadata")
        else:
            # 元数据独立于可见文字：裁掉像素/标签不会消除它。
            kept = {}
            for key in sorted(metadata):
                attribute = _metadata_attribute(policy, document.type, key)
                if _decide(policy, carrier, document.order, attribute, False, result):
                    kept[key] = metadata[key]
            if kept:
                result.delivered["metadata"] = kept


def _metadata_attribute(policy: Policy, type_name: str, key: str) -> str:
    """元数据键的分类名：优先 <类型>.<键>，其次 <类型>.metadata；都未登记即未知。"""
    specific = f"{type_name}.{key}"
    if policy.label_of(specific) is not None:
        return specific
    blanket = f"{type_name}.metadata"
    if policy.label_of(blanket) is not None:
        return blanket
    return specific


def _sanitize_curve(payload: dict, document: Document, carrier: str, policy: Policy,
                    result: Sanitized):
    if "points" not in payload:
        result.problems.append("incomplete:points")
    elif _decide(policy, carrier, document.order, "curve", False, result):
        result.delivered["points"] = payload["points"]
    metadata = payload.get("metadata")
    if metadata is not None:
        if not isinstance(metadata, Mapping):
            result.problems.append("incomplete:metadata")
        else:
            kept = {}
            for key in sorted(metadata):
                attribute = _metadata_attribute(policy, "curve", key)
                if _decide(policy, carrier, document.order, attribute, False, result):
                    kept[key] = metadata[key]
            if kept:
                result.delivered["metadata"] = kept


def _sanitize_rendered(payload: dict, document: Document, carrier: str, policy: Policy,
                       result: Sanitized):
    # 渲染件是它自己的一种材料：沿用来源（如 picture-envelope）的类不能替代
    # rendered 自己的已确认分类，读者版本必须各自证明。
    if "text" not in payload:
        result.problems.append("incomplete:text")
    elif _decide(policy, carrier, document.order, "rendered", False, result):
        result.delivered["text"] = payload["text"]
    if "references" in payload:
        if _decide(policy, carrier, document.order, "rendered", False, result):
            result.delivered["references"] = payload["references"]
    else:
        result.problems.append("incomplete:references")
