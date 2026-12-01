"""节点运行入口：把演练设备、交付服务和两路承运接口串起来。

设备侧动作（store-page/dispatch-page/confirm-receipt/delete-page）由交付服务
通过 DeviceClient 调用。`--peer` 指向 `python3 -m support.peer` 启动的回环地址。
"""
from __future__ import annotations

import argparse
from http.server import ThreadingHTTPServer
from typing import Optional

from .api import Api, Handler
from .device import DeviceClient
from .store import DeliveryService


def build(peer: str, verify_actions: bool = True) -> DeliveryService:
    return DeliveryService(DeviceClient(peer), verify_actions=verify_actions)


def serve(service: DeliveryService, host: str = "127.0.0.1", port: int = 0):
    server = ThreadingHTTPServer((host, port), Handler)
    server.api = Api(service)
    return server


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--peer", default="http://127.0.0.1:8765",
                        help="演练设备基地址")
    parser.add_argument("--port", type=int, default=0, help="交付服务监听端口")
    parser.add_argument("--no-verify", action="store_true", help="跳过设备动作自检")
    args = parser.parse_args(argv)
    service = build(args.peer, verify_actions=not args.no_verify)
    with serve(service, port=args.port) as server:
        print(f"交付服务监听 127.0.0.1:{server.server_port}", flush=True)
        server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
