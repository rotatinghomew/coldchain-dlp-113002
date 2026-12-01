"""交付防泄漏服务的端到端行为测试。

使用本机临时端口的真实演练设备；所有资料均为合成。
"""
import base64
import json
import threading
import unittest
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from delivery.api import Api, Handler
from delivery.device import DeviceClient
from delivery.store import DeliveryService
from support.peer import serve as peer_serve

ROOT = Path(__file__).resolve().parents[1]


class Harness:
    def __init__(self):
        self.peer_server = peer_serve(ROOT / "data" / "peer.json", 0)
        self.peer_thread = threading.Thread(target=self.peer_server.serve_forever,
                                            daemon=True)
        self.peer_thread.start()
        peer_url = f"http://127.0.0.1:{self.peer_server.server_port}"
        self.device = DeviceClient(peer_url)
        self.service = DeliveryService(self.device)
        self.api = Api(self.service)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.api = self.api
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=3)
        self.peer_server.shutdown()
        self.peer_server.server_close()
        self.peer_thread.join(timeout=3)

    # -- HTTP sugar for the two carrier interfaces + admin -------------
    def call(self, method, path, payload=None):
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=5) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else None
        except HTTPError as error:
            raw = error.read()
            return error.code, json.loads(raw) if raw else None

    def set_facts(self, kind, records):
        status, _ = self.call("POST", f"/control/facts/{kind}", records)
        # /control 不在交付服务上，直接替换设备事实
        assert status in (403, 404, 405), status  # 交付服务不暴露设备控制

    def peer_post(self, path, payload=None):
        base = f"http://127.0.0.1:{self.peer_server.server_port}"
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
        request = Request(base + path, data=data, method="POST")
        try:
            with urlopen(request, timeout=5) as response:
                raw = response.read()
                return response.status, json.loads(raw) if raw else None
        except HTTPError as error:
            raw = error.read()
            return error.code, json.loads(raw) if raw else None

    def replace_facts(self, kind, records):
        with self.peer_server.peer.lock:
            self.peer_server.peer.facts[kind] = records


class DeliveryTest(unittest.TestCase):
    def setUp(self):
        self.h = Harness()

    def tearDown(self):
        self.h.close()

    def _facts(self, kind):
        return json.loads(json.dumps(self.h.peer_server.peer.facts[kind]))

    def _create(self, order="box-09", **kw):
        status, payload = self.h.call("POST", "/admin/requests", {"order": order, **kw})
        self.assertEqual(status, 201, payload)
        return payload

    def _approved_bundle(self, recipients, order="box-09"):
        request = self._create(order)
        status, approved = self.h.call(
            "POST", f"/admin/approve/{request['handover']}", {})
        self.assertEqual(status, 200, approved)
        status, bundle = self.h.call(
            "POST", f"/admin/bundle/{request['handover']}",
            {"recipients": recipients})
        self.assertEqual(status, 201, bundle)
        return request["handover"], bundle

    def _drain(self, token, interface="carrier", confirm=True):
        """确认每一页，返回实际收到页的列表。"""
        received = []
        for _ in range(50):
            status, page = self.h.call("GET", f"/{interface}/page/{token}")
            self.assertEqual(status, 200, page)
            if page.get("done") or "delivery" not in page:
                return received
            if confirm:
                status, result = self.h.call(
                    "POST", f"/{interface}/confirm/{token}",
                    {"delivery": page["delivery"], "receipt": {"received": True}})
                self.assertEqual(status, 200, result)
                self.assertEqual(result["state"], "delivered")
                received.append(page)
            else:
                return received
        self.fail("领取未在预期页数内结束")


class ContentTest(DeliveryTest):
    def test_order_fields_follow_current_revision_and_purpose(self):
        rid, bundle = self._approved_bundle(["east-driver"])
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        page = self.h.call("GET", f"/carrier/page/{token}")[1]
        content = page["page"]["content"]
        # east 有 dispatch，且订单当前修订 2。
        self.assertEqual(content, {"stop": "hub-a", "time": "12:30"})
        self.assertEqual(page["page"]["revision"], 2)
        raw = json.dumps(page, ensure_ascii=False)
        for secret in ("虚构联系人甲", "临时改派"):
            self.assertNotIn(secret, raw)

    def test_west_gets_only_its_order_and_no_picture(self):
        request = self._create("box-10")
        approved = self.h.call("POST", f"/admin/approve/{request['handover']}", {})[1]
        # box-10 的 doc-c 是 rendered，没有已确认分类，不能整包核准
        slots = {a["slot"] for a in approved["approved"]}
        self.assertIn("order:box-10", slots)
        self.assertNotIn("doc:doc-c", slots)
        suspended = {s["slot"] for s in approved["suspended"]}
        self.assertIn("doc:doc-c", suspended)

    def test_cropped_picture_keeps_private_metadata_out(self):
        rid, _ = self._approved_bundle(["east-driver"])
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        pages = []
        for _ in range(10):
            page = self.h.call("GET", f"/carrier/page/{token}")[1]
            if page.get("done"):
                break
            if page["page"]["slot"] == "doc:doc-a":
                pages.append(page["page"])
            self.h.call("POST", f"/carrier/confirm/{token}",
                        {"delivery": page["delivery"], "receipt": {"received": True}})
        self.assertTrue(pages)
        picture = pages[0]
        raw = json.dumps(picture, ensure_ascii=False)
        # 可见标签 contact 属于 internal，被暂缓；metadata 也未被“裁图”顺带清掉。
        self.assertNotIn("仅内部", raw)
        self.assertNotIn("岗员丙", raw)
        self.assertIn("picture-envelope.operator", picture.get("withheld", []))

    def test_curve_delivered_to_quality_capable_carrier(self):
        rid, _ = self._approved_bundle(["east-driver"])
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        curve = None
        for _ in range(10):
            page = self.h.call("GET", f"/carrier/page/{token}")[1]
            if page.get("done"):
                break
            if page["page"]["slot"] == "doc:doc-b":
                curve = page["page"]
            self.h.call("POST", f"/carrier/confirm/{token}",
                        {"delivery": page["delivery"], "receipt": {"received": True}})
        self.assertIsNotNone(curve)
        self.assertEqual(curve["content"]["points"], [[12, 6], [13, 3]])
        self.assertNotIn("tmp-711", json.dumps(curve, ensure_ascii=False))

    def test_errors_never_leak_withheld_values(self):
        # 未核准的分项、未知订单的错误体都只有稳定编码。
        status, body = self.h.call("POST", "/admin/bundle/handover-missing",
                                   {"recipients": ["x"]})
        self.assertEqual(status, 404)
        self.assertEqual(set(body), {"error"})
        status, body = self.h.call("POST", "/admin/requests", {"order": "no-such"})
        self.assertEqual(status, 404)
        self.assertEqual(set(body), {"error"})


class DeliveryPathTest(DeliveryTest):
    def test_two_carrier_interfaces_share_one_cursor(self):
        rid, _ = self._approved_bundle(["east-driver"])
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        first = self.h.call("GET", f"/carrier/page/{token}")[1]
        self.h.call("POST", f"/carrier/confirm/{token}",
                    {"delivery": first["delivery"], "receipt": {"received": True}})
        # 另一路接口续取同一游标，不应重发已交付的分项。
        again = self.h.call("POST", "/gateway/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]
        self.assertEqual(again["token"], token)
        second = self.h.call("GET", f"/gateway/page/{token}")[1]
        self.assertNotEqual(second["page"]["id"], first["page"]["id"])
        self.assertEqual(second["page"]["slot"], "doc:doc-a")

    def test_only_explicit_receipt_counts_as_delivered(self):
        rid, _ = self._approved_bundle(["east-driver"])
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        page = self.h.call("GET", f"/carrier/page/{token}")[1]
        self.assertEqual(page["state"], "in_flight")
        # 未确认时，安全组没有“已交付”记录，只有在途。
        _, exposure = self.h.call("GET", "/admin/exposure")
        self.assertEqual(exposure, [])
        _, outstanding = self.h.call("GET", "/admin/outstanding")
        self.assertTrue(any(item["delivery"] == page["delivery"]
                            for item in outstanding["in_flight"]))
        # 缺少回执事实不能记成交付。
        status, body = self.h.call("POST", f"/carrier/confirm/{token}",
                                   {"delivery": page["delivery"]})
        self.assertEqual(status, 400)

    def test_unread_prepared_file_is_not_counted_as_external(self):
        rid, bundle = self._approved_bundle(["east-driver"])
        _, exposure = self.h.call("GET", "/admin/exposure")
        self.assertEqual(exposure, [])
        # 预生成的页在设备上存在，但没有任何领取/交付记录。
        _, outstanding = self.h.call("GET", "/admin/outstanding")
        self.assertEqual(outstanding["in_flight"], [])

    def test_cancel_pending_and_distinguish_at_risk(self):
        action = "dispatch-page"
        self.h.peer_post(f"/control/hold/{action}", {})
        rid, _ = self._approved_bundle(["east-driver"])
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        page = self.h.call("GET", f"/carrier/page/{token}")[1]
        self.assertEqual(page["state"], "pending_cancelable")
        # 还没执行：可以真正中止。
        status, body = self.h.call("POST", f"/carrier/cancel/{token}",
                                   {"delivery": page["delivery"]})
        self.assertEqual((status, body["state"]), (200, "canceled"))
        # 经管人能区分：这一页还有机会中止，且已中止（不是已交付）。
        _, outstanding = self.h.call("GET", "/admin/outstanding")
        self.assertFalse(any(x["delivery"] == page["delivery"]
                             for x in outstanding["in_flight"]))
        # 下一轮仍能取到同一分项（剩余资料按当前分派继续）。
        again = self.h.call("GET", f"/carrier/page/{token}")[1]
        self.assertEqual(again["slot"], page["slot"])

    def test_late_cancel_is_at_risk_not_delivered(self):
        rid, _ = self._approved_bundle(["east-driver"])
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        page = self.h.call("GET", f"/carrier/page/{token}")[1]
        self.assertEqual(page["state"], "in_flight")
        status, body = self.h.call("POST", f"/carrier/cancel/{token}",
                                   {"delivery": page["delivery"]})
        self.assertEqual((status, body["state"]), (200, "at_risk"))
        # 可能已离开平台：不能重发，也不能记作已交付。
        status, again = self.h.call("GET", f"/carrier/page/{token}")
        self.assertEqual(again["state"], "at_risk")
        self.assertEqual(again["delivery"], page["delivery"])
        self.assertNotIn("page", again)
        _, exposure = self.h.call("GET", "/admin/exposure")
        self.assertEqual(exposure, [])
        _, outstanding = self.h.call("GET", "/admin/outstanding")
        self.assertTrue(any(x["delivery"] == page["delivery"]
                            for x in outstanding["in_flight"]))


class WithdrawalAndFactsTest(DeliveryTest):
    def test_withdraw_stops_future_pages_but_keeps_exposure(self):
        rid, _ = self._approved_bundle(["east-driver"])
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        first = self.h.call("GET", f"/carrier/page/{token}")[1]
        confirmed = self.h.call("POST", f"/carrier/confirm/{token}",
                                {"delivery": first["delivery"],
                                 "receipt": {"received": True}})[1]
        self.assertEqual(confirmed["state"], "delivered")
        # 撤下已交付的订单页：不能抹掉交付事实，只记录已交付。
        status, body = self.h.call("POST", f"/admin/withdraw/{rid}",
                                   {"slot": "order:box-09"})
        self.assertEqual(status, 200)
        self.assertIn(first["page"]["id"], body["already_delivered"])
        # 撤下 doc-a 仍由平台提供的页。
        status, body = self.h.call("POST", f"/admin/withdraw/{rid}",
                                   {"document": "doc-a"})
        self.assertEqual(status, 200)
        self.assertTrue(body["withdrawn"])
        rest = self._drain(token)
        slots = [p["page"]["slot"] for p in rest]
        self.assertNotIn("doc:doc-a", slots)
        # 已交付的暴露记录仍在。
        _, exposure = self.h.call("GET", "/admin/exposure")
        self.assertTrue(any(e["page"] == first["page"]["id"] for e in exposure))

    def test_withdraw_only_suspends_affected_part(self):
        rid, _ = self._approved_bundle(["east-driver"])
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        self.h.call("POST", f"/admin/withdraw/{rid}", {"slot": "doc:doc-a"})
        first = self.h.call("GET", f"/carrier/page/{token}")[1]
        self.assertEqual(first["page"]["slot"], "order:box-09")

    def test_classification_correction_invalidates_affected_bundle(self):
        rid, _ = self._approved_bundle(["east-driver"])
        # 复核人员更正图件分类为 internal（doc-a-private.json 的内容）。
        corrections = json.loads((ROOT / "data" / "changes" /
                                  "doc-a-private.json").read_text())
        self.h.replace_facts("classifications", corrections)
        status, result = self.h.call("POST", f"/admin/revalidate/{rid}", {})
        self.assertEqual(status, 200, result)
        stale = {s["slot"] for s in result["stale"]}
        self.assertIn("doc:doc-a", stale)
        # 受影响的包不能继续走旧分类：旧 bundle 的图件页不再发放。
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        received = self._drain(token)
        self.assertNotIn("doc:doc-a", [p["page"]["slot"] for p in received])

    def test_audience_correction_blocks_stale_approval(self):
        rid, _ = self._approved_bundle(["east-driver"])
        purposes = self._facts("purposes")
        for item in purposes:
            if item["carrier"] == "east":
                item["labels"] = ["dispatch"]   # 更正前含 quality
        self.h.replace_facts("purposes", purposes)
        status, result = self.h.call("POST", f"/admin/revalidate/{rid}", {})
        self.assertEqual(status, 200, result)
        self.assertIn("doc:doc-b", {s["slot"] for s in result["stale"]})
        # 旧 bundle 的曲线页已被替换，不能继续交付。
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        received = self._drain(token)
        self.assertNotIn("doc:doc-b", [p["page"]["slot"] for p in received])

    def test_contact_backfill_updates_order_revision_invalidates_old_pages(self):
        rid, _ = self._approved_bundle(["east-driver"])
        orders = self._facts("orders")
        for item in orders:
            if item["order"] == "box-09":
                item["revision"] = 3
                item["fields"] = dict(item["fields"], contact="虚构联系人丁",
                                      note="补录：请核对门牌")
        self.h.replace_facts("orders", orders)
        status, result = self.h.call("POST", f"/admin/revalidate/{rid}", {})
        self.assertEqual(status, 200, result)
        self.assertIn("order:box-09", {s["slot"] for s in result["stale"]})
        # 旧修订的订单页不再发放；重新核准后各读者版本才按当前修订交付。
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        received = self._drain(token)
        self.assertNotIn("order:box-09", [p["page"]["slot"] for p in received])
        again = self.h.call("POST", f"/admin/approve/{rid}", {})[1]
        self.assertIn("order:box-09", {a["slot"] for a in again["approved"]})
        _, bundle = self.h.call("POST", f"/admin/bundle/{rid}",
                                {"recipients": ["east-driver"]})
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        received = self._drain(token)
        order_pages = [p for p in received if p["page"]["slot"] == "order:box-09"]
        if order_pages:
            self.assertEqual(order_pages[0]["page"]["revision"], 3)
            raw = json.dumps(order_pages[0], ensure_ascii=False)
            self.assertNotIn("虚构联系人丁", raw)

    def test_corrected_new_request_rejudged_under_current_facts(self):
        request = self._create("box-09")
        self.h.call("POST", f"/admin/approve/{request['handover']}", {})
        # 复核人员在更正后重新判断在途/新请求：新请求按更正后的分类判定。
        corrections = json.loads((ROOT / "data" / "changes" /
                                  "doc-a-private.json").read_text())
        self.h.replace_facts("classifications", corrections)
        second = self._create("box-09")
        status, approved = self.h.call("POST", f"/admin/approve/{second['handover']}", {})
        self.assertEqual(status, 200, approved)
        # picture-envelope 现在为 internal，east 不应再获图件。
        approved_slots = {a["slot"] for a in approved["approved"]}
        self.assertNotIn("doc:doc-a", approved_slots)
        suspended = {s["slot"] for s in approved["suspended"]}
        self.assertIn("doc:doc-a", suspended)

    def test_revalidate_does_not_hide_in_flight_page(self):
        rid, _ = self._approved_bundle(["east-driver"])
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        first = self.h.call("GET", f"/carrier/page/{token}")[1]
        self.assertEqual(first["state"], "in_flight")
        corrections = json.loads((ROOT / "data" / "changes" /
                                  "doc-a-private.json").read_text())
        self.h.replace_facts("classifications", corrections)
        self.h.call("POST", f"/admin/revalidate/{rid}", {})
        # 在途页不能被“重判”成不存在：经管人仍看到它可能已离开平台。
        _, outstanding = self.h.call("GET", "/admin/outstanding")
        self.assertTrue(any(x["delivery"] == first["delivery"]
                            for x in outstanding["in_flight"]))

    def test_resume_cannot_get_substituted_version(self):
        rid, _ = self._approved_bundle(["east-driver"])
        token = self.h.call("POST", "/carrier/connect",
                            {"handover": rid, "recipient": "east-driver"})[1]["token"]
        first = self.h.call("GET", f"/carrier/page/{token}")[1]
        self.h.call("POST", f"/carrier/confirm/{token}",
                    {"delivery": first["delivery"], "receipt": {"received": True}})
        # 之后平台重建整包（新版本），同一领取记录续取不得拿到被替换的分项。
        status, bundle = self.h.call("POST", f"/admin/bundle/{rid}",
                                     {"recipients": ["east-driver"]})
        self.assertEqual(status, 201, bundle)
        _, resumed = self.h.call("POST", "/carrier/connect",
                                 {"handover": rid, "recipient": "east-driver"})
        self.assertEqual(resumed["token"], token)
        # 已领分项（order）不会以新版本再次发来。
        more = self.h.call("GET", f"/carrier/page/{token}")
        self.assertIn(more[0], (200, 409))
        if more[0] == 200 and not more[1].get("done"):
            self.assertNotEqual(more[1]["page"]["slot"], "order:box-09")

    def test_driver_view_only_shows_sanitized_content(self):
        rid, _ = self._approved_bundle(["east-driver"])
        status, view = self.h.call("GET", f"/admin/driver/{rid}/east-driver")
        self.assertEqual(status, 200, view)
        raw = json.dumps(view, ensure_ascii=False)
        self.assertIn("hub-a", raw)
        for secret in ("虚构联系人甲", "临时改派", "岗员丙", "仅内部", "tmp-711"):
            self.assertNotIn(secret, raw)

    def test_duplicate_document_readers_prove_separately(self):
        rid, _ = self._approved_bundle(["east-driver", "east-dispatcher"])
        status, bundle = self.h.call("POST", f"/admin/bundle/{rid}",
                                     {"recipients": ["east-driver", "east-dispatcher"]})
        # 两个读者版本页 id 不同、指纹不同。
        a = self.h.call("POST", "/carrier/connect",
                        {"handover": rid, "recipient": "east-driver"})[1]
        b = self.h.call("POST", "/carrier/connect",
                        {"handover": rid, "recipient": "east-dispatcher"})[1]
        self.assertNotEqual(a["token"], b["token"])
        page_a = self.h.call("GET", f"/carrier/page/{a['token']}")[1]["page"]
        page_b = self.h.call("GET", f"/gateway/page/{b['token']}")[1]["page"]
        self.assertNotEqual(page_a["id"], page_b["id"])
        self.assertNotEqual(page_a["audience"], page_b["audience"])


class IssueReportingTest(DeliveryTest):
    def test_incomplete_source_only_suspends_affected_part(self):
        documents = self._facts("documents")
        for item in documents:
            if item["doc"] == "doc-b":
                item["payload"] = {"metadata": {"serial": "tmp-711"}}   # 缺 points
        self.h.replace_facts("documents", documents)
        request = self._create("box-09")
        status, approved = self.h.call("POST", f"/admin/approve/{request['handover']}", {})
        self.assertEqual(status, 200)
        suspended = {s["slot"]: s for s in approved["suspended"]}
        self.assertIn("doc:doc-b", suspended)
        self.assertIn("incomplete:points", suspended["doc:doc-b"]["missing"])
        # 订单与图件仍可核准。
        approved_slots = {a["slot"] for a in approved["approved"]}
        self.assertIn("order:box-09", approved_slots)
        self.assertIn("doc:doc-a", approved_slots)

    def test_management_knows_what_to_fill(self):
        request = self._create("box-09")
        self.h.call("POST", f"/admin/approve/{request['handover']}", {})
        _, outstanding = self.h.call("GET", "/admin/outstanding")
        required = {x for issue in outstanding["issues"]
                    if issue.get("handover") == request["handover"]
                    for x in issue.get("required", [])}
        self.assertIn("contact", required)
        self.assertIn("note", required)
        # 不输出被暂缓的值本身。
        self.assertNotIn("虚构联系人甲", json.dumps(outstanding, ensure_ascii=False))

    def test_unknown_document_request_is_held_for_review(self):
        supplied = [{
            "doc": "new-photo", "order": "box-09", "source": "photo-new",
            "revision": 1, "type": "picture-envelope",
            "payload": {"pixels": [[9]], "labels": [], "metadata": {}},
        }]
        request = self._create("box-09", documents=supplied)
        self.assertIn("new-photo", request["pending_review"])
        status, approved = self.h.call("POST", f"/admin/approve/{request['handover']}", {})
        self.assertNotIn("doc:new-photo",
                         {a["slot"] for a in approved["approved"]})


if __name__ == "__main__":
    unittest.main()
