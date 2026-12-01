"""演练设备（本地回环）的客户端。

设备只负责“执行”和“回执”，不校验项目侧的批准、内容安全或处置结果。
因此业务层必须自己决定：何时把一页发出去、什么算“明确收到”、何时算
“可能已离开平台”。客户端只把设备返回的事实如实体现在结果里。
"""
from __future__ import annotations

import base64
import json
from dataclasses import dataclass
from typing import Optional
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from .errors import DeviceError


@dataclass
class DeviceResponse:
    status: int
    payload: dict


class DeviceClient:
    def __init__(self, base: str, timeout: float = 4.0):
        self.base = base.rstrip("/")
        self.timeout = timeout

    # ---- low level -------------------------------------------------
    def _call(self, method: str, path: str, body: Optional[dict] = None) -> DeviceResponse:
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=self.timeout) as response:
                raw = response.read()
                return DeviceResponse(response.status, json.loads(raw) if raw else {})
        except HTTPError as error:
            raw = error.read()
            try:
                payload = json.loads(raw) if raw else {}
            except (ValueError, UnicodeError):
                payload = {}
            return DeviceResponse(error.code, payload)
        except (URLError, OSError, ValueError, UnicodeError) as error:
            raise DeviceError(str(error)) from error

    @staticmethod
    def _seg(value: str) -> str:
        return quote(str(value), safe="")

    # ---- observation ----------------------------------------------
    def health(self) -> list:
        result = self._call("GET", "/health")
        if result.status != 200:
            raise DeviceError(f"health {result.status}")
        return result.payload.get("actions", [])

    def facts(self, kind: str) -> list:
        result = self._call("GET", f"/facts/{self._seg(kind)}")
        if result.status == 404:
            return []
        if result.status != 200:
            raise DeviceError(f"facts {result.status}")
        return result.payload

    def resource(self, key: str) -> DeviceResponse:
        return self._call("GET", f"/resources/{self._seg(key)}")

    def receipt(self, command: str) -> DeviceResponse:
        return self._call("GET", f"/receipts/{self._seg(command)}")

    # ---- execution -------------------------------------------------
    def act(self, command: str, action: str, resource: str, expected_revision: int,
            body: bytes) -> DeviceResponse:
        request = {
            "action": action,
            "resource": resource,
            "expected_revision": expected_revision,
            "body": base64.b64encode(body).decode("ascii"),
        }
        return self._call("POST", f"/actions/{self._seg(command)}", request)

    # ---- operator controls (used by audit/management tooling) ------
    def control(self, kind: str, key: str, body=None) -> DeviceResponse:
        return self._call("POST", f"/control/{kind}/{self._seg(key)}", body if body is not None else {})
