"""交付防泄漏服务的回环 HTTP 接口。

两路承运接口（`/carrier/...` 与 `/gateway/...`）共享同一份游标，因此同一交接号
可以任一路续取；接口本身不决定谁能领，身份和分项由游标与分派决定。
管理员接口只在本地演练中使用，不对外暴露任何被暂缓的值。
"""
from __future__ import annotations

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlsplit

from .errors import BadRequest, DeliveryError
from .store import DeliveryService

INTERFACES = {"carrier", "gateway"}
ADMIN_PREFIX = "/admin"


class Api:
    """把 HTTP 形状的请求映射到服务方法，统一错误输出。"""

    def __init__(self, service: DeliveryService):
        self.service = service

    def handle(self, method: str, path: str, body):
        parts = [unquote(p) for p in urlsplit(path).path.strip("/").split("/") if p]
        if not parts:
            raise BadRequest()
        head, rest = parts[0], parts[1:]

        if head == "health" and method == "GET" and not rest:
            return 200, {"service": "delivery", "status": "ok"}

        if head in INTERFACES and rest:
            interface = head
            return self._carrier(method, interface, rest, body)

        if head == "admin":
            return self._admin(method, rest, body)

        raise BadRequest()

    # ---- carrier / gateway (two paths, one cursor space) -------------
    def _carrier(self, method, interface, rest, body):
        if method == "POST" and rest == ["connect"]:
            handover, recipient = _request(body, ("handover", "recipient"))
            return 200, self.service.connect(handover, recipient,
                                             carrier=body.get("carrier"),
                                             interface=interface)
        if method == "POST" and rest[:1] == ["connect"] and len(rest) == 2:
            recipient = _field(body, "recipient")
            return 200, self.service.connect(rest[1], recipient,
                                             carrier=body.get("carrier"),
                                             interface=interface)
        if method == "GET" and rest[:1] == ["page"] and len(rest) == 2:
            return 200, self.service.next_page(token=rest[1], interface=interface)
        if method == "POST" and rest[:1] == ["confirm"] and len(rest) == 2:
            _require(body, ("delivery", "receipt"))
            return 200, self.service.confirm(token=rest[1], delivery_id=body["delivery"],
                                             receipt=body["receipt"])
        if method == "POST" and rest[:1] == ["cancel"] and len(rest) == 2:
            _require(body, ("delivery",))
            return 200, self.service.cancel(token=rest[1], delivery_id=body["delivery"])
        raise BadRequest()

    # ---- reviewer / administrator / driver ---------------------------
    def _admin(self, method, rest, body):
        if method == "POST" and rest == ["requests"]:
            order = _field(body, "order")
            documents = body.get("documents") or []
            if not isinstance(documents, list):
                raise BadRequest()
            payload = self.service.create_request(order, body.get("carrier"), documents)
            # 请求中尚未经来源与分类确认的资料要经管人知道补什么，但内容原样不回显。
            payload["pending_review"] = sorted(self.service.pending_documents(payload["handover"]))
            return 201, payload
        if method == "POST" and rest and rest[0] == "approve" and len(rest) == 2:
            slots = body.get("slots") if isinstance(body, dict) else None
            return 200, self.service.approve(rest[1], carrier=body.get("carrier"),
                                             slots=slots)
        if method == "POST" and rest and rest[0] == "bundle" and len(rest) == 2:
            _require(body, ("recipients",))
            if not isinstance(body["recipients"], list):
                raise BadRequest()
            return 201, self.service.create_bundle(
                rest[1], body["recipients"], slots=body.get("slots"),
                carrier=body.get("carrier"))
        if method == "POST" and rest and rest[0] == "revalidate" and len(rest) == 2:
            return 200, self.service.revalidate(rest[1])
        if method == "POST" and rest and rest[0] == "withdraw" and len(rest) == 2:
            return 200, self.service.withdraw(
                rid=rest[1], document=body.get("document") if isinstance(body, dict) else None,
                slot=body.get("slot") if isinstance(body, dict) else None,
                reason=body.get("reason", "policy") if isinstance(body, dict) else "policy")
        if method == "GET" and rest == ["outstanding"]:
            return 200, self.service.outstanding()
        if method == "GET" and rest and rest[0] == "exposure" and len(rest) <= 2:
            return 200, self.service.exposure_report(rest[1] if len(rest) == 2 else None)
        if method == "GET" and rest == ["audit"]:
            return 200, self.service.audit_log()
        if method == "GET" and rest and rest[0] == "driver" and len(rest) == 3:
            return 200, self.service.driver_view(rest[1], rest[2])
        raise BadRequest()


def _field(body, name):
    if not isinstance(body, dict) or not isinstance(body.get(name), str) or not body[name]:
        raise BadRequest()
    return body[name]


def _require(body, names):
    if not isinstance(body, dict):
        raise BadRequest()
    for name in names:
        if name not in body:
            raise BadRequest()


def _request(body, names):
    return tuple(_field(body, name) for name in names)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "delivery"
    sys_version = ""

    def log_message(self, format, *args):  # noqa: A002 - silence default logging
        pass

    def _read_body(self):
        length = int(self.headers.get("Content-Length", "0") or 0)
        if length <= 0:
            return {}
        if length > 1_000_000:
            raise BadRequest("request_too_large")
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw)
        except (ValueError, UnicodeError):
            raise BadRequest("invalid_json")
        if not isinstance(value, dict):
            raise BadRequest()
        return value

    def _send(self, status, payload):
        data = b"" if payload is None else json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _dispatch(self, method):
        try:
            body = self._read_body() if method in {"POST", "PUT"} else {}
            status, payload = self.server.api.handle(method, self.path, body)
        except DeliveryError as error:
            self._send(error.status, error.body())
        except Exception:  # noqa: BLE001 - 不把内部细节回显给下游
            self._send(500, {"error": "internal"})
        else:
            self._send(status, payload)

    do_GET = lambda self: self._dispatch("GET")
    do_POST = lambda self: self._dispatch("POST")


def serve(service: DeliveryService, host="127.0.0.1", port=0):
    server = ThreadingHTTPServer((host, port), Handler)
    server.api = Api(service)
    return server
