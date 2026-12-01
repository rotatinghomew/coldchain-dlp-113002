"""交付防泄漏服务的业务状态机。

职责划分：
- 客服创建交接请求（结构化运单 + 原图说明 + 已生成的部分文档）。
- 复核人员按当前第三方事实独立核准分项；只有核准的分项才能进入交付包。
- 承运商按分项分页领取；断线后从游标续取，两路接口共用同一游标。
- 平台只在“明确收到”后把一页记入交付台账；已发出未确认的页单独标记。
- 管理员撤下仍在平台提供的页，撤下后不再发放，但保留已交付的暴露记录。

不变量：
- 一页的内容在核准时冻结；续取永不被别的版本替换。
- 每份材料对每个读者分别生成并分别带指纹，不能互相顶替。
- 平台不把“已生成但未读取”的文件算作外发。
"""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import threading
from dataclasses import dataclass, field
from typing import Iterable, Optional

from .content import Document, Sanitized, sanitize_document, sanitize_order
from .device import DeviceClient
from .errors import BadRequest, Conflict, DeviceError, Gone, NotFound, Unauthorized
from .observability import Facts, ensure_supported, observe
from .policy import Policy

TERMINAL_PAGE_STATES = {"withdrawn", "superseded"}


def _force_applied() -> bool:
    """仅测试/演练：让设备执行步骤可被外部演练工具替代。"""
    return bool(os.environ.get("DELIVERY_FORCE_APPLIED"))


def _digest(value) -> str:
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


@dataclass
class Request:
    rid: str
    order: str
    claimed_carrier: str
    supplied_documents: list
    revision_snapshot: dict


@dataclass
class Approval:
    rid: str
    carrier: str
    slot_ref: str
    kind: str
    digest: str
    source_revision: int
    delivered: dict
    versions: dict
    audience: tuple
    withheld: tuple = ()


@dataclass
class Page:
    pid: str
    rid: str
    recipient: str
    carrier: str
    slot_ref: str
    bundle_version: int
    approval_digest: str
    fingerprint: str
    body: dict
    state: str = "prepared"          # prepared -> stored -> withdrawn/superseded
    resource: Optional[str] = None
    resource_revision: int = 0
    exposure: list = field(default_factory=list)


@dataclass
class Delivery:
    did: str
    pid: str
    rid: str
    recipient: str
    interface: str
    command: str
    resource: str
    state: str                       # waiting | in_flight | delivered | canceled | at_risk
    page_state_at_dispatch: str = "stored"


@dataclass
class Cursor:
    token: str
    rid: str
    recipient: str
    carrier: str
    bundle_version: int
    position: int = 0
    pending: Optional[str] = None
    sequence: int = 0
    interface: str = "carrier"
    served: list = field(default_factory=list)     # [(slot_ref, pid, fingerprint)]
    delivered: list = field(default_factory=list)  # pids confirmed


class DeliveryService:
    def __init__(self, device: DeviceClient, verify_actions: bool = True):
        self.device = device
        if verify_actions:
            ensure_supported(device)
        self.lock = threading.RLock()
        self.requests: dict = {}
        self.approvals: dict = {}          # (rid, carrier, slot) -> Approval
        self.bundles: dict = {}            # rid -> {version, carrier, recipients, assignments}
        self.pages: dict = {}              # pid -> Page
        self.deliveries: dict = {}         # did -> Delivery
        self.cursors: dict = {}            # token -> Cursor
        self.cursor_index: dict = {}       # (rid, recipient) -> token
        self.issues: list = []
        self.audit: list = []
        self._counter = 0

    # ------------------------------------------------------------------
    # helpers
    # ------------------------------------------------------------------
    def _id(self, prefix: str) -> str:
        self._counter += 1
        return f"{prefix}-{self._counter:04d}-{secrets.token_hex(4)}"

    def _record(self, action: str, **detail):
        entry = {"action": action, **detail}
        self.audit.append(entry)
        return entry

    def _issue(self, kind: str, rid: Optional[str], **detail):
        entry = {"kind": kind, "handover": rid, **detail}
        self.issues.append(entry)
        return entry

    def _facts(self) -> Facts:
        return observe(self.device)

    @staticmethod
    def _slot_ref(kind: str, key: str) -> str:
        return f"{kind}:{key}"

    def _supersede_page(self, page: Page):
        """取代一个尚未外发的页，并清掉设备上的预生成字节。"""
        page.state = "superseded"
        self._remove_stored_page(page)

    # ------------------------------------------------------------------
    # customer service: create the handover request
    # ------------------------------------------------------------------
    def create_request(self, order: str, carrier: Optional[str] = None,
                       documents: Optional[Iterable[dict]] = None) -> dict:
        if not isinstance(order, str) or not order:
            raise BadRequest()
        supplied = list(documents or [])
        with self.lock:
            facts = self._facts()
            snapshot = facts.order_for(order)
            if snapshot is None:
                raise NotFound("order_unknown")
            effective_carrier = carrier or snapshot.carrier
            if not isinstance(effective_carrier, str) or not effective_carrier:
                raise BadRequest()
            rid = self._id("handover")
            doc_ids = []
            foreign = []
            for item in supplied:
                try:
                    doc = Document.reference(item)
                except (KeyError, TypeError, ValueError, AttributeError):
                    # 请求只能补“原图说明/已生成的交接文档”，不能自带像素数据顶替来源。
                    self._issue("request_document_rejected", rid, reason="malformed",
                                required=["valid_document_reference"])
                    continue
                if doc.order != order:
                    foreign.append(doc.doc)
                    self._issue("request_document_rejected", rid, reason="foreign_order",
                                required=["correct_order"])
                    continue
                if doc.doc in facts.documents:
                    stored = facts.documents[doc.doc]
                    if stored.type != doc.type or stored.source != doc.source:
                        # 来源与设备记录不一致：以记录的来源为准，不采信请求自称的来源。
                        self._issue("request_document_source_mismatch", rid,
                                    document=doc.doc, required=["source_of_record"])
                    doc_ids.append(doc.doc)
                    continue
                # 设备尚无此资料：只能作为“说明/部分文档”引用登记，等待来源与分类确认，
                # 不能把请求里的 payload 当成已确认内容直接放行。
                doc_ids.append(doc.doc)
                self._issue("document_pending_review", rid, document=doc.doc,
                            required=["classification", "source"])
            request = Request(
                rid=rid, order=order, claimed_carrier=effective_carrier,
                supplied_documents=doc_ids, revision_snapshot=facts.tokens,
            )
            self.requests[rid] = request
            self._record("request_created", handover=rid, order=order,
                         carrier=effective_carrier, supplied=doc_ids,
                         foreign=foreign)
            return {"handover": rid, "order": order, "carrier": effective_carrier,
                    "documents": doc_ids, "slots": self._slots(rid, facts)}

    def _slots(self, rid: str, facts: Facts) -> list:
        request = self.requests[rid]
        slots = [{"slot": self._slot_ref("order", request.order), "kind": "order"}]
        seen = set()
        for document in facts.documents_for(request.order):
            if document.doc in seen:
                continue
            seen.add(document.doc)
            slots.append({"slot": self._slot_ref("doc", document.doc), "kind": "document",
                          "type": document.type, "source": document.source,
                          "source_revision": document.revision})
        return slots

    def pending_documents(self, rid: str) -> list:
        """设备尚无来源/分类、只能等经管人补件的资料编号。"""
        with self.lock:
            return [i["document"] for i in self.issues
                    if i.get("handover") == rid and i.get("kind") == "document_pending_review"]

    # ------------------------------------------------------------------
    # reviewer: approve individual subitems under current facts
    # ------------------------------------------------------------------
    def approve(self, rid: str, carrier: Optional[str] = None,
                slots: Optional[Iterable[str]] = None) -> dict:
        with self.lock:
            request = self.requests.get(rid)
            if request is None:
                raise NotFound("handover_unknown")
            facts = self._facts()
            carrier = carrier or request.claimed_carrier
            intended = list(slots) if slots is not None else [
                s["slot"] for s in self._slots(rid, facts)
            ]
            approved, suspended = [], []
            for slot_ref in intended:
                sanitized = self._material(facts, request, carrier, slot_ref)
                if sanitized is None:
                    suspended.append({"slot": slot_ref, "reason": "unknown_slot"})
                    self._issue("approval_blocked", rid, slot=slot_ref, required=["slot"])
                    continue
                if sanitized.blocked:
                    suspended.append({"slot": slot_ref, "reason": "incomplete_or_unknown",
                                      "missing": sorted(set(sanitized.problems + sanitized.withheld))})
                    self._issue("approval_blocked", rid, slot=slot_ref,
                                required=sorted(set(sanitized.problems + sanitized.withheld)))
                    continue
                approval = Approval(
                    rid=rid, carrier=carrier, slot_ref=slot_ref,
                    kind=sanitized.kind, digest=sanitized.fingerprint(facts.policy, [carrier]),
                    source_revision=sanitized.source_revision,
                    delivered=json.loads(json.dumps(sanitized.delivered)),
                    versions=self._versions(facts.policy, sanitized.decided),
                    audience=(carrier,),
                    withheld=tuple(sorted(set(sanitized.withheld))),
                )
                self.approvals[(rid, carrier, slot_ref)] = approval
                approved.append({"slot": slot_ref, "revision": approval.source_revision})
                if sanitized.withheld:
                    # 只暂缓受影响的部分，其余字段照常核准，并告知要补什么。
                    self._issue("partially_withheld", rid, slot=slot_ref,
                                attributes=sorted(set(sanitized.withheld)),
                                required=sorted(set(sanitized.withheld)))
            self._record("approved", handover=rid, carrier=carrier,
                         slots=[a["slot"] for a in approved],
                         suspended=[s["slot"] for s in suspended])
            return {"handover": rid, "carrier": carrier, "approved": approved,
                    "suspended": suspended}

    def _material(self, facts: Facts, request: Request, carrier: str,
                  slot_ref: str) -> Optional[Sanitized]:
        kind, _, key = slot_ref.partition(":")
        if kind == "order" and key == request.order:
            snapshot = facts.order_for(key)
            if snapshot is None:
                return None
            return sanitize_order(snapshot, carrier, facts.policy)
        if kind == "doc":
            document = facts.documents.get(key)
            if document is None or document.order != request.order:
                return None
            return sanitize_document(document, carrier, facts.policy)
        return None

    @staticmethod
    def _versions(policy: Policy, decided: dict) -> dict:
        return {attribute: policy.label_version(attribute) for attribute in decided}

    # ------------------------------------------------------------------
    # build a bundle for named recipients (only approved slots)
    # ------------------------------------------------------------------
    def create_bundle(self, rid: str, recipients: Iterable[str],
                      slots: Optional[Iterable[str]] = None,
                      carrier: Optional[str] = None) -> dict:
        recipients = [r for r in recipients if isinstance(r, str) and r]
        if not recipients:
            raise BadRequest()
        with self.lock:
            request = self.requests.get(rid)
            if request is None:
                raise NotFound("handover_unknown")
            facts = self._facts()
            carrier = carrier or request.claimed_carrier
            if slots is None:
                slots = [s["slot"] for s in self._slots(rid, facts)
                         if (rid, carrier, s["slot"]) in self.approvals]
            slots = list(slots)
            missing = [s for s in slots if (rid, carrier, s) not in self.approvals]
            if missing:
                raise Conflict("slot_not_approved")

            version = 1
            if rid in self.bundles:
                version = self.bundles[rid]["version"] + 1
                self._supersede_undelivered(rid)
            assignments = {r: [] for r in recipients}
            for slot_ref in slots:
                approval = self.approvals[(rid, carrier, slot_ref)]
                if self._approval_stale(facts, request, approval, carrier):
                    self._issue("approval_stale", rid, slot=slot_ref,
                                required=["reapprove_under_current_facts"])
                    raise Conflict("approval_stale")
                for recipient in recipients:
                    page = self._build_page(rid, recipient, carrier, slot_ref, approval,
                                            version)
                    assignments[recipient].append(page.pid)
            self.bundles[rid] = {
                "version": version, "carrier": carrier, "recipients": recipients,
                "assignments": assignments, "slots": slots,
            }
            self._record("bundle_created", handover=rid, version=version,
                         recipients=sorted(recipients), slots=slots)
            return {"handover": rid, "version": version, "carrier": carrier,
                    "recipients": recipients,
                    "assignments": {r: assignments[r] for r in recipients}}

    def _approval_stale(self, facts: Facts, request: Request, approval: Approval,
                        carrier: str) -> bool:
        sanitized = self._material(facts, request, carrier, approval.slot_ref)
        if sanitized is None or sanitized.blocked:
            return True
        return sanitized.fingerprint(facts.policy, [carrier]) != approval.digest

    def _build_page(self, rid: str, recipient: str, carrier: str, slot_ref: str,
                    approval: Approval, version: int) -> Page:
        pid = self._id("page")
        audience = list(approval.audience) + [recipient]
        fingerprint = _digest({
            "approval": approval.digest, "recipient": recipient,
            "slot": slot_ref, "audience": sorted(audience),
        })
        body = {
            "handover": rid,
            "slot": slot_ref,
            "kind": approval.kind,
            "audience": sorted(audience),
            "versions": approval.versions,
            "revision": approval.source_revision,
            "content": approval.delivered,
            "withheld": sorted(approval.withheld),
        }
        page = Page(
            pid=pid, rid=rid, recipient=recipient, carrier=carrier, slot_ref=slot_ref,
            bundle_version=version, approval_digest=approval.digest,
            fingerprint=fingerprint, body=body, state="prepared",
        )
        self.pages[pid] = page
        self._store_page(page)
        return page

    def _store_page(self, page: Page):
        """预生成到设备。预生成不算外发，只作为可撤下的平台内容。"""
        body = json.dumps(page.body, ensure_ascii=False).encode("utf-8")
        resource = f"page/{page.pid}"
        try:
            response = self.device.act(f"store-{page.pid}", "store-page", resource, 0, body)
        except DeviceError:
            self._issue("page_store_failed", page.rid, page=page.pid,
                        required=["device_available"])
            return
        page.resource = resource
        if response.payload.get("state") == "applied":
            page.resource_revision = int(response.payload.get("revision", 1))
            page.state = "stored"
        elif response.payload.get("state") == "waiting":
            page.state = "prepared"
            self._issue("page_store_pending", page.rid, page=page.pid,
                        required=["confirm_store"])
        else:
            self._issue("page_store_failed", page.rid, page=page.pid,
                        required=["reconcile_store"])

    def _page_in_flight(self, pid: str) -> bool:
        return any(d.pid == pid and d.state in {"in_flight", "at_risk"}
                   for d in self.deliveries.values())

    def _supersede_undelivered(self, rid: str):
        for page in self.pages.values():
            if page.rid == rid and page.state not in TERMINAL_PAGE_STATES:
                if self._page_delivered(page.pid) or self._page_in_flight(page.pid):
                    continue
                self._supersede_page(page)

    # ------------------------------------------------------------------
    # carrier: open / resume a cursor and pull pages one material at a time
    # ------------------------------------------------------------------
    def connect(self, rid: str, recipient: str, carrier: Optional[str] = None,
                interface: str = "carrier") -> dict:
        with self.lock:
            bundle = self.bundles.get(rid)
            if bundle is None:
                raise NotFound("handover_unknown")
            if recipient not in bundle["recipients"]:
                raise Unauthorized()
            carrier = carrier or bundle["carrier"]
            if carrier != bundle["carrier"]:
                raise Unauthorized()
            key = (rid, recipient)
            token = self.cursor_index.get(key)
            if token is None:
                token = secrets.token_urlsafe(24)
                cursor = Cursor(token=token, rid=rid, recipient=recipient,
                                carrier=carrier, bundle_version=bundle["version"])
                self.cursors[token] = cursor
                self.cursor_index[key] = token
            cursor = self.cursors[token]
            upgraded = False
            if cursor.bundle_version != bundle["version"]:
                if cursor.pending:
                    # 还有一页没有明确结论：先把它处理完，不能借升级把它重新发一次
                    # 或悄悄丢掉它的在途状态。
                    self._issue("cursor_upgrade_deferred", rid, recipient=recipient,
                                interface=interface, delivery=cursor.pending)
                else:
                    # 同一交接号在同一游标上重取：已领过的分项不因新版本重发；
                    # 旧版本中被撤下/未交付的页不重放，剩余资料按当前分派继续。
                    upgraded = True
                    cursor.bundle_version = bundle["version"]
                    cursor.position = 0
                    self._record("cursor_upgraded", handover=rid, recipient=recipient,
                                 interface=interface, version=cursor.bundle_version)
            if not upgraded:
                cursor.interface = interface
                self._record("cursor_open", handover=rid, recipient=recipient,
                             interface=interface, bundle_version=cursor.bundle_version)
            status = self._cursor_status(cursor)
            return {"handover": rid, "token": token, "recipient": recipient,
                    "version": cursor.bundle_version, "upgraded": upgraded, **status}

    def next_page(self, token: str, interface: str = "carrier") -> dict:
        with self.lock:
            cursor = self.cursors.get(token)
            if cursor is None:
                raise Unauthorized()
            cursor.interface = interface
            rid = cursor.rid
            bundle = self.bundles.get(rid)
            if bundle is None:
                raise Gone("handover_unknown")

            # 已有在途页：只能接着处理它，不能重发、不能跳过。
            if cursor.pending:
                return self._pending_view(cursor)

            # 已领过的分项一律不再发放：即使平台重排了当前分派，也不能在续取时
            # 把同一分项换成另一个版本塞给同一领取记录。
            served_by_slot = {slot: (pid, fp) for slot, pid, fp in cursor.served}
            assignments = bundle["assignments"].get(cursor.recipient, [])
            current_by_slot = {}
            for pid in assignments:
                page = self.pages.get(pid)
                if page is not None and page.state not in TERMINAL_PAGE_STATES:
                    current_by_slot[page.slot_ref] = page
            for slot_ref, (pid, fingerprint) in served_by_slot.items():
                page = self.pages.get(pid)
                if page is None:
                    # 领取记录里的页已不在平台手上（例如被设备侧清除），
                    # 不能不声不响地跳过，也不能换发另一版本。
                    self._issue("cursor_version_mismatch", rid, recipient=cursor.recipient,
                                slot=slot_ref, required=["security_review"])
                    raise Conflict("slot_replaced")
                if page.fingerprint != fingerprint:
                    self._issue("cursor_version_mismatch", rid, recipient=cursor.recipient,
                                slot=slot_ref, required=["security_review"])
                    raise Conflict("slot_replaced")
                current = current_by_slot.get(slot_ref)
                if current is not None and current.fingerprint != fingerprint:
                    self._issue("cursor_version_mismatch", rid, recipient=cursor.recipient,
                                slot=slot_ref, required=["reissue_bundle"])
                    raise Conflict("slot_replaced")
            chosen = self._next_slot(cursor, bundle, served_by_slot)
            if chosen is None:
                return self._cursor_status(cursor, done=True)
            page = chosen
            if page.bundle_version != cursor.bundle_version:
                self._issue("cursor_version_mismatch", rid, recipient=cursor.recipient,
                            slot=page.slot_ref, required=["reissue_bundle"])
                raise Conflict("slot_replaced")
            return self._dispatch(cursor, page, interface)

    def _next_slot(self, cursor: Cursor, bundle: dict, served_by_slot: dict):
        assignments = bundle["assignments"].get(cursor.recipient, [])
        already = {pid for _, pid, _ in cursor.served} | set(cursor.delivered)
        while cursor.position < len(assignments):
            pid = assignments[cursor.position]
            page = self.pages.get(pid)
            if page is None:
                cursor.position += 1
                continue
            if page.state in TERMINAL_PAGE_STATES:
                # 撤下/替换的页不再发放，继续后面仍由平台提供的部分。
                cursor.position += 1
                continue
            if pid in already or page.slot_ref in served_by_slot:
                cursor.position += 1
                continue
            return page
        return None

    def _dispatch(self, cursor: Cursor, page: Page, interface: str) -> dict:
        if _force_applied():
            # 仅测试/演练用：模拟设备直接执行，不复用设备。
            delivery = Delivery(
                did=self._id("delivery"), pid=page.pid, rid=page.rid,
                recipient=page.recipient, interface=interface,
                command=f"dispatch-{page.pid}", resource=f"out/{page.rid}/{page.pid}",
                state="in_flight",
            )
            self.deliveries[delivery.did] = delivery
            page.exposure.append({"delivery": delivery.did, "interface": interface,
                                  "state": "in_flight"})
            cursor.pending = delivery.did
            cursor.served.append((page.slot_ref, page.pid, page.fingerprint))
            return self._pending_view(cursor)

        # 平台控制路径：只有经 dispatch-page 才可能离开平台。
        body = json.dumps(page.body, ensure_ascii=False).encode("utf-8")
        resource = f"out/{page.rid}/{page.pid}"
        command = f"dispatch-{page.pid}"
        try:
            response = self.device.act(command, "dispatch-page", resource, 0, body)
        except DeviceError:
            self._issue("dispatch_unavailable", page.rid, page=page.pid,
                        required=["device_available"])
            raise Conflict("delivery_unavailable")
        state = response.payload.get("state")
        delivery = Delivery(
            did=self._id("delivery"), pid=page.pid, rid=page.rid,
            recipient=page.recipient, interface=interface, command=command,
            resource=resource,
            state={"applied": "in_flight", "waiting": "waiting",
                   "conflict": "at_risk"}.get(state, "at_risk"),
        )
        self.deliveries[delivery.did] = delivery
        cursor.pending = delivery.did
        cursor.served.append((page.slot_ref, page.pid, page.fingerprint))
        page.exposure.append({"delivery": delivery.did, "interface": interface,
                              "state": delivery.state})
        if delivery.state == "waiting":
            # 还没写下游，仍有中止机会。
            self._issue("delivery_pending", page.rid, page=page.pid,
                        delivery=delivery.did, required=["cancel_or_confirm"])
        elif delivery.state == "in_flight":
            self._issue("delivery_in_flight", page.rid, page=page.pid,
                        delivery=delivery.did, required=["downstream_receipt"])
        self._record("page_dispatched", handover=page.rid, page=page.pid,
                     delivery=delivery.did, state=delivery.state, interface=interface)
        return self._pending_view(cursor)

    def _pending_view(self, cursor: Cursor) -> dict:
        delivery = self.deliveries[cursor.pending]
        page = self.pages[delivery.pid]
        if delivery.state == "waiting":
            return {"handover": cursor.rid, "sequence": cursor.sequence,
                    "state": "pending_cancelable", "delivery": delivery.did,
                    "slot": page.slot_ref}
        if delivery.state == "delivered":
            return {"handover": cursor.rid, "sequence": cursor.sequence,
                    "state": "delivered", "delivery": delivery.did,
                    "slot": page.slot_ref}
        if delivery.state == "at_risk":
            # 可能已离开平台：只回执状态，不再提供内容、也不能重发。
            return {"handover": cursor.rid, "sequence": cursor.sequence,
                    "state": "at_risk", "delivery": delivery.did,
                    "slot": page.slot_ref}
        if delivery.state == "canceled":
            return {"handover": cursor.rid, "sequence": cursor.sequence,
                    "state": "canceled", "delivery": delivery.did,
                    "slot": page.slot_ref}
        # in_flight：已由平台交付路径发出，等下游明确回执；仍在处理这一页。
        return {"handover": cursor.rid, "sequence": cursor.sequence,
                "state": "in_flight", "delivery": delivery.did,
                "slot": page.slot_ref, "page": self._page_view(page)}

    def _page_view(self, page: Page) -> dict:
        # 对外只含净化后的内容与判定依据，不含任何被暂缓的值。
        view = {
            "id": page.pid,
            "slot": page.slot_ref,
            "kind": page.body["kind"],
            "audience": page.body["audience"],
            "versions": page.body["versions"],
            "revision": page.body["revision"],
            "content": page.body["content"],
        }
        withheld = page.body.get("withheld")
        if withheld:
            # 只列被暂缓的属性名，不含任何值；承运商据此知道自己缺哪一项。
            view["withheld"] = sorted(set(withheld))
        return view

    def _cursor_status(self, cursor: Cursor, done: bool = False) -> dict:
        return {
            "handover": cursor.rid,
            "recipient": cursor.recipient,
            "sequence": cursor.sequence,
            "delivered": len(cursor.delivered),
            "pending": cursor.pending,
            "done": done,
        }

    # ------------------------------------------------------------------
    # carrier: explicit receipt / cancellation
    # ------------------------------------------------------------------
    def confirm(self, token: str, delivery_id: str, receipt: Optional[dict] = None) -> dict:
        with self.lock:
            cursor = self.cursors.get(token)
            if cursor is None:
                raise Unauthorized()
            delivery = self.deliveries.get(delivery_id)
            if delivery is None or delivery.rid != cursor.rid or \
                    delivery.recipient != cursor.recipient:
                raise NotFound("delivery_unknown")
            if delivery.state == "delivered":
                return {"delivery": delivery_id, "state": "delivered", "repeated": True}
            if delivery.state == "canceled":
                return {"delivery": delivery_id, "state": "canceled", "repeated": True}
            if delivery.state == "at_risk":
                # 可能已离开平台：不能重发，也不能记作交付；先由经管人对账。
                self._issue("confirm_blocked_at_risk", delivery.rid, delivery=delivery.did,
                            required=["reconcile_receipt"])
                raise Conflict("reconcile_required")
            if delivery.state == "in_flight":
                # 已写入下游，无法再撤回；但下游的“明确收到”仍可补上回执。
                page = self.pages[delivery.pid]
                if not receipt or not receipt.get("received"):
                    raise BadRequest("receipt_required")
                if not self._confirm_receipt(delivery):
                    return {"delivery": delivery_id, "state": delivery.state}
                return self._mark_delivered(cursor, delivery, page)
            # 明确收到：下游必须给出回执事实，平台才把这一页记作交付。
            if not receipt or not receipt.get("received"):
                raise BadRequest("receipt_required")
            page = self.pages[delivery.pid]
            confirmed = self._confirm_receipt(delivery)
            if not confirmed:
                return {"delivery": delivery_id, "state": delivery.state}
            return self._mark_delivered(cursor, delivery, page)

    def _mark_delivered(self, cursor: Cursor, delivery: Delivery, page: Page) -> dict:
        delivery.state = "delivered"
        page.exposure.append({"delivery": delivery.did, "state": "delivered",
                              "interface": delivery.interface})
        cursor.delivered.append(page.pid)
        cursor.sequence += 1
        cursor.pending = None
        if (page.slot_ref, page.pid, page.fingerprint) not in cursor.served:
            cursor.served.append((page.slot_ref, page.pid, page.fingerprint))
        if page.pid in self._bundle_assignments(cursor):
            cursor.position = max(cursor.position,
                                  self._bundle_assignments(cursor).index(page.pid) + 1)
        self._record("page_delivered", handover=delivery.rid, page=page.pid,
                     delivery=delivery.did, recipient=delivery.recipient,
                     audience=page.body["audience"], versions=page.body["versions"],
                     exposure=[page.pid, delivery.interface])
        return {"delivery": delivery.did, "state": "delivered",
                "sequence": cursor.sequence, "page": page.pid}

    def _bundle_assignments(self, cursor: Cursor) -> list:
        bundle = self.bundles.get(cursor.rid) or {}
        return bundle.get("assignments", {}).get(cursor.recipient, [])

    def _confirm_receipt(self, delivery: Delivery) -> bool:
        if _force_applied():
            return True
        try:
            response = self.device.act(
                f"confirm-{delivery.did}", "confirm-receipt",
                f"ack/{delivery.rid}/{delivery.pid}", 0,
                json.dumps({"delivery": delivery.did, "received": True}).encode(),
            )
        except DeviceError:
            self._issue("confirm_unavailable", delivery.rid, delivery=delivery.did,
                        required=["device_available"])
            return False
        if response.payload.get("state") == "applied":
            return True
        if response.payload.get("state") == "waiting":
            # 回执还没到；保持原状态，经管人能看到它仍可中止。
            return False
        delivery.state = "at_risk"
        self._issue("receipt_failed", delivery.rid, delivery=delivery.did,
                    required=["reconcile_receipt"])
        return False

    def cancel(self, token: str, delivery_id: str) -> dict:
        """只有在设备尚未执行（waiting）时才可能真正中止。"""
        with self.lock:
            cursor = self.cursors.get(token)
            if cursor is None:
                raise Unauthorized()
            delivery = self.deliveries.get(delivery_id)
            if delivery is None or delivery.rid != cursor.rid:
                raise NotFound("delivery_unknown")
            if delivery.state == "delivered":
                raise Conflict("already_delivered")
            if delivery.state == "canceled":
                return {"delivery": delivery_id, "state": "canceled", "repeated": True}
            if delivery.state == "in_flight":
                # 已写入下游：不能再宣称中止。标记为可能已离开平台，交由经管人处置。
                delivery.state = "at_risk"
                self._issue("cancel_too_late", delivery.rid, delivery=delivery.did,
                            required=["security_review"])
                self._record("cancel_refused", handover=delivery.rid, delivery=delivery.did)
                return {"delivery": delivery_id, "state": "at_risk"}
            aborted = self._abort_command(delivery)
            if not aborted:
                delivery.state = "at_risk"
                self._issue("cancel_failed", delivery.rid, delivery=delivery.did,
                            required=["security_review"])
                return {"delivery": delivery_id, "state": "at_risk"}
            delivery.state = "canceled"
            page = self.pages[delivery.pid]
            page.exposure.append({"delivery": delivery.did, "state": "canceled"})
            cursor.pending = None
            # 位置不前移、也不留在 served 里：这一页仍可由平台在当前分派下重新尝试。
            cursor.served = [entry for entry in cursor.served if entry[1] != delivery.pid]
            self._record("delivery_canceled", handover=delivery.rid, delivery=delivery.did)
            return {"delivery": delivery_id, "state": "canceled"}

    def _abort_command(self, delivery: Delivery) -> bool:
        if _force_applied():
            return True
        try:
            response = self.device.control("cancel", delivery.command)
        except DeviceError:
            return False
        if response.status != 200:
            return False
        return response.payload.get("state") == "canceled"

    # ------------------------------------------------------------------
    # reviewer / administrator: re-judge, inspect, withdraw
    # ------------------------------------------------------------------
    def revalidate(self, rid: str) -> dict:
        with self.lock:
            request = self.requests.get(rid)
            if request is None:
                raise NotFound("handover_unknown")
            facts = self._facts()
            stale, valid = [], []
            for (arid, carrier, slot_ref), approval in list(self.approvals.items()):
                if arid != rid:
                    continue
                if self._approval_stale(facts, request, approval, carrier):
                    stale.append({"slot": slot_ref, "carrier": carrier})
                    self._issue("approval_stale", rid, slot=slot_ref,
                                required=["reapprove_under_current_facts"])
                    for page in self.pages.values():
                        if page.rid != rid or page.slot_ref != slot_ref:
                            continue
                        if page.state in TERMINAL_PAGE_STATES:
                            continue
                        if self._page_delivered(page.pid) or self._page_in_flight(page.pid):
                            # 已经离开或可能离开平台的页只能被追查，不能被“重判”消失。
                            self._issue("stale_after_delivery", rid, slot=slot_ref,
                                        page=page.pid, required=["security_review"])
                            continue
                        self._supersede_page(page)
                else:
                    valid.append({"slot": slot_ref, "carrier": carrier})
            self._record("revalidated", handover=rid, stale=[s["slot"] for s in stale])
            return {"handover": rid, "stale": stale, "valid": valid,
                    "issues": [i for i in self.issues if i.get("handover") == rid]}

    def _page_delivered(self, pid: str) -> bool:
        return any(d.state == "delivered" and d.pid == pid
                   for d in self.deliveries.values())

    def withdraw(self, rid: Optional[str] = None, document: Optional[str] = None,
                 slot: Optional[str] = None, reason: str = "policy") -> dict:
        """撤下仍由平台提供的问题内容；已交付页只保留暴露记录供追查。"""
        with self.lock:
            affected, delivered, pending = [], [], []
            for page in self.pages.values():
                if page.state in TERMINAL_PAGE_STATES:
                    continue
                if rid is not None and page.rid != rid:
                    continue
                if document is not None and not page.slot_ref.endswith(f":{document}"):
                    continue
                if slot is not None and page.slot_ref != slot:
                    continue
                if self._page_delivered(page.pid):
                    delivered.append(page.pid)
                    continue
                if self._page_in_flight(page.pid):
                    # 已写入或正写下下游：不能假装撤下成功，只能记作可能已离开平台。
                    for delivery in self.deliveries.values():
                        if delivery.pid == page.pid and delivery.state in {"in_flight", "at_risk"}:
                            delivery.state = "at_risk"
                            pending.append({"delivery": delivery.did, "state": "at_risk"})
                            self._clear_pending(delivery)
                    self._issue("withdrawal_in_flight", page.rid, page=page.pid,
                                required=["security_review"])
                    continue
                # 在途的页先尝试中止，避免继续外发。
                for delivery in self.deliveries.values():
                    if delivery.pid == page.pid and delivery.state in {"waiting", "in_flight"}:
                        if delivery.state == "waiting" and self._abort_command(delivery):
                            delivery.state = "canceled"
                        else:
                            delivery.state = "at_risk"
                        pending.append({"delivery": delivery.did,
                                        "state": delivery.state})
                        self._clear_pending(delivery)
                self._remove_stored_page(page)
                page.state = "withdrawn"
                affected.append(page.pid)
                self._record("page_withdrawn", handover=page.rid, page=page.pid,
                             slot=page.slot_ref, reason=reason)
            if delivered:
                self._issue("withdrawal_after_delivery", rid,
                            pages=delivered, required=["security_review"])
            return {"withdrawn": affected, "already_delivered": delivered,
                    "in_flight": pending}

    def _clear_pending(self, delivery: Delivery):
        for cursor in self.cursors.values():
            if cursor.pending == delivery.did:
                cursor.pending = None
                # 游标不前移；后续会跳过 withdrawn/at_risk 的页。

    def _remove_stored_page(self, page: Page):
        # 只在尚未外发时删除预生成字节；已交付/在途的页不在此列。
        if page.state not in {"stored", "prepared"} or page.resource_revision <= 0:
            return
        if _force_applied():
            page.resource_revision += 1
            return
        try:
            response = self.device.act(
                f"delete-{page.pid}", "delete-page", page.resource,
                page.resource_revision, b"",
            )
        except DeviceError:
            self._issue("page_delete_failed", page.rid, page=page.pid,
                        required=["reconcile_delete"])
            return
        if response.payload.get("state") == "applied":
            page.resource_revision = int(response.payload.get("revision", 0))
        else:
            self._issue("page_delete_failed", page.rid, page=page.pid,
                        required=["reconcile_delete"])

    def exposure_report(self, rid: Optional[str] = None) -> list:
        """安全组追查：已实际交付的受众、版本、暴露范围。"""
        with self.lock:
            report = []
            for delivery in self.deliveries.values():
                page = self.pages.get(delivery.pid)
                if page is None or delivery.state != "delivered":
                    continue
                if rid is not None and delivery.rid != rid:
                    continue
                report.append({
                    "handover": delivery.rid,
                    "page": page.pid,
                    "slot": page.slot_ref,
                    "recipient": delivery.recipient,
                    "carrier": page.carrier,
                    "audience": page.body["audience"],
                    "versions": page.body["versions"],
                    "approval": page.approval_digest,
                    "interface": delivery.interface,
                    "delivery": delivery.did,
                })
            return report

    def outstanding(self) -> dict:
        with self.lock:
            return {
                "issues": list(self.issues),
                "in_flight": [
                    {"delivery": d.did, "handover": d.rid, "page": d.pid,
                     "state": d.state}
                    for d in self.deliveries.values()
                    if d.state in {"waiting", "in_flight", "at_risk"}
                ],
                "withdrawn": [p.pid for p in self.pages.values()
                              if p.state == "withdrawn"],
                "superseded": [p.pid for p in self.pages.values()
                               if p.state == "superseded"],
            }

    def audit_log(self) -> list:
        with self.lock:
            return list(self.audit)

    # ---- driver / dispatcher view ----------------------------------
    def driver_view(self, rid: str, recipient: str) -> dict:
        """领取入口给司机/调度员：实际净化后的材料与本人工作的联系。"""
        with self.lock:
            bundle = self.bundles.get(rid)
            if bundle is None or recipient not in bundle["recipients"]:
                raise Unauthorized()
            pages = []
            for pid in bundle["assignments"].get(recipient, []):
                page = self.pages.get(pid)
                if page is None or page.state in TERMINAL_PAGE_STATES:
                    continue
                if page.bundle_version != bundle["version"]:
                    # 旧版本页已不再按当前分派提供。
                    continue
                pages.append(self._page_view(page))
            return {"handover": rid, "recipient": recipient,
                    "order": self.requests[rid].order,
                    # 与本人工作的联系以订单当前修订的交货点为锚。
                    "order_reference": {"order": self.requests[rid].order,
                                        "version": bundle["version"]},
                    "pages": pages}
