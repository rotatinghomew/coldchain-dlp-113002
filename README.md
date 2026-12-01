# 承运交接包的泄露检查与分用途净化

配送订单、受众分派、合成温控记录和图件元数据。安全阅方和承运商使用不同的本地分工。 所有数据、机构、编号和角色均为合成。

## 运行

环境为 Linux、Python 3.11，无第三方 Python 包。启动回环设备服务和检查已有设备协议可分别执行以下命令。

```sh
python3 -m support.peer --port 8765
python3 -m delivery.node --peer http://127.0.0.1:8765 --port 8766
python3 -m unittest discover -s tests -v
```

`data/peer.json` 保存初始来源事实、设备动作和既有资源。`data/changes/` 保存来源方可独立发来的替换资料。`docs/device-api.md` 说明设备接口和人工控制。`docs/delivery-api.md` 说明交付服务接口、分项核准、两路续取和撤下语义。测试会在本机临时端口启动独立设备服务。

## 交付服务

`delivery` 包在演练设备之上实现“核准 → 分包 → 分页领取 → 明确回执 → 撤下/追查”的链路：

- `delivery/policy.py`：按已确认的分类与承运商分派判定可交付性，未登记即未知。
- `delivery/content.py`：把订单当前修订和资料本体净化成分项；图件的可见文字与元数据各自判定。
- `delivery/store.py`：核准指纹、分页游标、交付台账、在途/可能已外发的区分。
- `delivery/api.py`：`/carrier/*` 与 `/gateway/*` 两路接口共用一个游标；`/admin/*` 供经管人使用。

所有对外错误只携带稳定编码，不输出任何被暂缓的字段值、联系人、备注、原图文字或元数据。


## 资料约定

运单的 `fields` 是原字段，订单号和承运商以 `orders` 当前修订为准。 `documents` 可带已处理的中间衍生物。 `picture-envelope` 是合成矩阵，可见文字由 labels 单独给出，坐标从 0 起，metadata 独立于可见文字。 `curve` 的点为小时、温度；元数据单独分类。 `rendered.references` 关联源和版本。分类按字段或资料类型给出，未登记即未知。交接方的一次页响应可能存为下游实际接收回执，页大小以一份独立材料格式为界，受众不会收到保存页的设备地址。
