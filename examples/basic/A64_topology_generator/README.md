# A64 按 IX 权重和地理位置生成 Transit AS 拓扑

[mini_internet.py](./mini_internet.py) 沿用 B00 的外部 BGP 关系，分别为 AS2、AS3、AS4、AS11 和 AS12 生成内部拓扑。每个 AS 只需声明边缘路由器接入哪个 IX 并设置地理位置。AS 从所属的 Base 读取 IX 的权重，在首次 render 前生成各站的路由器和链路。

## IX 和站点角色

| IX | 城市 | 权重 | 接入的 transit AS |
|---|---|---:|---|
| IX100 | 成都 | 12 | AS2、AS3、AS4 |
| IX101 | 北京 | 5 | AS2、AS12 |
| IX102 | 西安 | 1 | AS2、AS4、AS11 |
| IX103 | 广州 | 1 | AS3 |
| IX104 | 上海 | 1 | AS3、AS4、AS12 |
| IX105 | 杭州 | 1 | AS2、AS3、AS11 |

`IX_WEIGHTS` 中的值是场景参数，每个 IX 的权重由所有接入它的 AS 共享。可以调用 `exchange.setWeight(12)` 修改成都的权重，或用 `exchange.getWeight()` 查询。权重是非负整数，默认值为 1。每个 AS 内部独立比较本站点的权重。

以 AS2 为例，它在成都、北京、西安、杭州的 PoP 权重分别为 12、5、1、1。算法将不同权重降序排列，第一处至少两倍的落差出现在 12 到 5 之间，所以只有成都为 Core。杭州的边缘路由器只声明了路由服务器会话，仍按 IX105 的权重 1 参与分级。AS11 只接入权重均为 1 的西安和杭州，两站都为 Core。

## 调用链

示例用 `Makers.makeTransitAsWithLocation()` 为各 IX 创建边缘路由器。例如成都的路由器调用 `router.joinNetwork("ix100")` 和 `router.setGeo(lat, lon, city)`。声明好接入、坐标和 IX 权重后，可以按下列方式生成物理拓扑并选择 RR。[边缘设备创建](../../../seedemu/utilities/Makers.py)

```python
from seedemu.utilities import DS3Topology

transit = base.getAutonomousSystem(2)
transit.generateNetworkTopology(model=DS3Topology(), plane_num=2, topologySeed=42)
plan = transit.getTopologyplan()
transit.generateRRTopology()
```

1. `_getEdgeRouters()` 匹配本 AS 路由器的网络接入声明与所属 Base 的 IX 网络名，返回各路由器与 IX 的对应关系。AS 内部网络与 IX 同名时，按节点配置时的查找顺序解析为内部网络。
2. `_collect_snapshot()` 把边缘路由器的经纬度、IX 编号和权重整理成模型输入。模型也使用已有内部路由器的位置来估计开设汇聚站的代价。
3. `NetworkTopology.generate()` 按坐标归并 PoP。同一 PoP 接了多个 IX 时，`pop_weight` 是各个不同 IX 权重之和，同一 IX 只计一次。模型选出站间邻接、站内核心及每个平面的链路。
4. `_apply_plan()` 将模型生成的路由器和专线添加到 AS。已有内部专线保留，规划站间邻接时忽略这些既有边。省略 `internal_pool` 时使用 AS 自带的自动地址分配；也可显式传入 IPv4 地址池供生成的链路划分 /24，例如 `internal_pool="10.64.0.0/16"`。
5. `getTopologyplan()` 返回本次应用后保存的计划；首次生成前返回 `None`。`plan["pops"]` 记录各站的 `ix_weights`、`pop_weight`、`role`、`aggregation` 和站内 `cores`，`plan["core_weight_cut"]` 记录分界的上下两档。在此基础上单独调用 `generateRRTopology()` 配置 iBGP。

[AS 侧实现](../../../seedemu/core/AutonomousSystem.py) · [模型实现](../../../seedemu/utilities/NetworkTopology.py)

## 站间算法和双平面

1. **划分 Core 和 Local。** 将各 PoP 的不同权重降序排列。首对相邻权重满足 `upper >= 2 * lower` 时，权重不小于 `upper` 的站点为 Core，其余为 Local。没有分界时全部为 Core。
2. **选择 aggregation。** 三个及以上 PoP 时，用 Haversine 公式计算大圆距离，地球平均半径取 6371.0088 km。对本 AS 各个已知路由器位置，先求最近异地距离，再取这些距离的中位数。DS3 以中位数的两倍作为每个候选汇聚站相同的开设代价，从全部 PoP 中选出汇聚站，Core 和 Local 均可兼任。[DS3 论文](https://doi.org/10.1109/TPAMI.2015.2511748)
3. **连接 Core PoP。** 省略 `topologySeed` 时按地理最近邻顺序构环。两个 Core 直接相连，只有一个 Core 时无需跨核心站连线。给出整数种子后，模型独立抽取各对 Core 的边，Waxman 概率为 `beta * exp(-d / (alpha * L))`。其中 `d` 为两站距离，`L` 为最远 Core 站对的距离。默认 `alpha=0.5`、`beta=0.8`。若出现多个连通分量，再选择最短跨分量链路补足连通性。相同 ASN、输入和种子产生相同的 Core 邻接。要在本例的 AS2 观察种子的影响，可把四个所接 IX 的权重都设为 1，使四站都成为 Core。
4. **连接其余 PoP。** Local 接最近的汇聚站；本站承担汇聚时在站内接入。每个汇聚站最多上联两个不同的异地 Core，Core 数量不足时连接可用 Core。只有两个 PoP 时两站直接互连。
5. **展开平面。** `plane_num` 决定每个 PoP 的站内 core router 数量。默认双平面，每台 edge 连接本站的两台核心，两台核心互连，每条站间邻接在两个平面各有一条直接链路。例如在 IX100 接入的 PoP，边缘路由器名为 `r100`，站内核心为 `e100c1` 和 `e100c2`。

## 路由反射器

`generateRRTopology(rr_num=None)` 优先沿用手工指定的 iBGP 设计。已有物理计划时，当前默认策略在两个及以上 PoP 选择双 RR，单个 PoP 使用 iBGP 全互联。显式传入 `0` 选择全互联，正整数指定 RR 数量。

手工搭建 AS 时，可以直接调用 `transit.generateRRTopology(rr_num=2)`。当 AS 尚无物理计划时，该调用从已有且参与 iBGP 的路由器中随机抽取两台不同的 RR。禁用 iBGP 的路由器不参加抽选，至少要留一台参与者作客户端。无物理计划时省略 `rr_num` 或传入 `0` 均使用全互联。

RR 优先选自不同汇聚站的站内核心，尽量分散到不同平面。AS2 只有西安一个汇聚站，因此双 RR 为本站的 `e102c1` 和 `e102c2`。AS3 有杭州和成都两个汇聚站，双 RR 可以各选一地。汇聚站的候选数量不足时，再考虑其他站内核心。其余 iBGP 参与路由器同时向两台 RR 建立会话，两台 RR 之间建立普通 iBGP 会话。

## 运行和观察

在本示例目录使用安装好 SEED 的 Python 3.10+ 环境执行下列命令。编译输出中的 Compose 项目包含 InternetMap。

```bash
python -m pip install -r requirements.txt
python mini_internet.py
python -m seedemu.testing.cli build example.yaml
docker compose -f output-mini-internet/docker-compose.yml up -d
docker compose -f output-mini-internet/docker-compose.yml exec -T brdnode_2_r100 birdc show protocols
```

当前示例的运行检查由 `example.yaml` 中的探针执行。`test_runtime.py` 是旧 AS64 场景的手动检查工具，需要该场景导出的 `topology.json`。

拓扑图和地理图的端口分别为 8082 和 8083。Docker 编译器通过 `SystemBundle` 提供流量采集服务 `traffic_observer.system.seed`，其控制端口为 19090。每个 IX 的 peering LAN 设置了 `geo.lat` 和 `geo.lon`，IX100、IX101 的介质分别为 `fiber`、`copper`。默认拓扑可以在这两个视图里查看。[拓扑图](http://127.0.0.1:8082/pro/map) · [地理图](http://127.0.0.1:8083/pro/map/3d)

也可以直接在 Python 中查看 AS2 的站点角色和汇聚职责。

```python
from mini_internet import build_emulator

transit = build_emulator().getLayer("Base").getAutonomousSystem(2)
for site in transit.getTopologyplan()["pops"].values():
    print(site["label"], site["pop_weight"], site["role"], site["aggregation"])
```

`python mini_internet.py --help` 可查看 `--planes`、`--topology-seed`、`--rr-num` 和输出目录等选项。观察完成后，在本例目录执行 `docker compose -f output-mini-internet/docker-compose.yml down`。
