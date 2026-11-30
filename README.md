# 承运交接包的泄露检查与分用途净化

配送订单、受众分派、合成温控记录和图件元数据。安全阅方和承运商使用不同的本地分工。 所有数据、机构、编号和角色均为合成。

## 运行

环境为 Linux、Python 3.11，无第三方 Python 包。启动回环设备服务和检查已有设备协议可分别执行以下命令。

```sh
python3 -m support.peer --port 8765
python3 -m unittest discover -s tests -v
```

`data/peer.json` 保存初始来源事实、设备动作和既有资源。`data/changes/` 保存来源方可独立发来的替换资料。`docs/device-api.md` 说明设备接口和人工控制。测试会在本机临时端口启动独立设备服务。

## 资料约定

运单的 `fields` 是原字段，订单号和承运商以 `orders` 当前修订为准。 `documents` 可带已处理的中间衍生物。 `picture-envelope` 是合成矩阵，可见文字由 labels 单独给出，坐标从 0 起，metadata 独立于可见文字。 `curve` 的点为小时、温度；元数据单独分类。 `rendered.references` 关联源和版本。分类按字段或资料类型给出，未登记即未知。交接方的一次页响应可能存为下游实际接收回执，页大小以一份独立材料格式为界，受众不会收到保存页的设备地址。
