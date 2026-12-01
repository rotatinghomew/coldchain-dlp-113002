"""交付服务的公开错误。

所有面向承运商/下游的消息都是固定的，不带出任何字段值、联系人、备注、
原图文字或元数据。内部原因编码只写入审核记录。
"""
from __future__ import annotations


class DeliveryError(Exception):
    """可安全公开展示的错误。"""

    status = 400
    code = "invalid_request"

    def __init__(self, code: str | None = None, status: int | None = None):
        self.code = code or self.code
        self.status = status or self.status
        super().__init__(self.code)

    def body(self) -> dict:
        return {"error": self.code}


class BadRequest(DeliveryError):
    status = 400
    code = "invalid_request"


class Unauthorized(DeliveryError):
    """不透露材料是否存在、属于哪个分项。"""

    status = 403
    code = "not_available"


class NotFound(DeliveryError):
    status = 404
    code = "not_found"


class Conflict(DeliveryError):
    status = 409
    code = "conflict"


class Gone(DeliveryError):
    status = 410
    code = "no_longer_available"


class DeviceError(RuntimeError):
    """设备接口不可用或返回了无法解释的结果。"""
