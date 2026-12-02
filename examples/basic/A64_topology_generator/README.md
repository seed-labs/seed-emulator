# A64 按地理 PoP 生成 Transit AS 拓扑

两个入口共用一套内部拓扑算法。六站例子用 21 个客户 AS 展示一个 transit AS 的分级与汇聚。mini Internet 例子演示如何保留 B00 的对外连接，同时为五个 transit AS 各自生成内部骨干。

| 入口 | 站点和外部连接 | 默认输出 |
|---|---|---|
| [topology_generator.py](./topology_generator.py) | AS64 的 6 个 PoP，IX200–205 的城市按种子分配，21 条私有 eBGP 会话 | `output/`，含 Compose、`topology.txt` 和 `topology.json` |
| [mini_internet.py](./mini_internet.py) | AS2、3、4、11、12 共享 6 个固定位置的 IX，沿用 B00 的 12 个 stub AS、21 条私有 eBGP 会话和 9 条路由服务器会话 | `output-mini-internet/`，标准 SEED Docker 编译输出 |

## 调用链

场景用 `Makers.makeTransitAs()` 创建各 AS，传入空的内部链路表，再从返回的 AS 收集接入清单。所有 eBGP 关系声明完毕后，场景逐个 AS 调用生成器。下面以 AS2 为例。[mini_internet.py](./mini_internet.py)

```python
from utilities import TopologyGenerator

exchanges = [100, 101, 102, 105]
transit = Makers.makeTransitAs(base, 2, exchanges, [])
edge_list = [(transit.getRouter(f"r{ix}"), ix) for ix in exchanges]
# 在此创建其他 AS，声明全部 eBGP 会话，并向 emu 登记协议层。
generator = TopologyGenerator(emu)
as2 = generator.topology_generate(asn=2, plane_num=2, edge_list=edge_list,
                                  algorithm="geo_des", seed=None)
```

下列方法都定义在 `TopologyGenerator` 类中。缩进表示首次生成时的方法调用关系。[生成器源码](./utilities/topologyGenerator.py)

```text
TopologyGenerator.topology_generate()
  get_routing_plan()         查询 Base 中这个 AS 的上次生成记录
  _resolve_attachments()     核对 edge 归属和 IX，按设备整理接入清单
  _collect_snapshot()        收集坐标、eBGP 邻居数、占用名称
  topologyGenerator()        按 algorithm 从 TopologyGenerator.POP_ALGORITHMS 中选择站间规划方法
    _group_sites()             按坐标建立 PoP 记录
    plan_geo_des()             默认算法，seed 控制汇聚站开设代价与 Core 之间的额外连线
      _classify_core_pops()    按邻居数的首个两倍落差区分 Core 和 Local
      _distance_scale()        调 distance_km() 计算 Haversine 距离，得到中位数和矩阵
      _ds3()                   三站起，从全部 PoP 中选 aggregation
      _plan_sites()            连接 Core 环、随机弦、汇聚上联和 Local 接入
    _expand_planes()           把站间邻接和站内连接展开为设备链路
  _reserved_prefixes()       收集已有网络和地址池
  _allocate_links()          给新链路分配网络名和 /24
  plan_routing()             确定 MPLS、iBGP 模式和 RR 设备名
  _apply_plan()              创建平面核心、设置坐标并接线
  apply_routing()            应用转发模式并标记 RR，保存计划
  return                     返回同一个 AutonomousSystem
```

| 方法 | 审阅重点 |
|---|---|
| `generator.topology_generate` | 采集输入，与上次生成记录比较。首次生成时创建所需设备，将新链路追加到原 AS。 |
| `TopologyGenerator.topologyGenerator` | 按指定算法规划 PoP 邻接，并将邻接展开为每个平面的设备链路。 |
| `plan_routing` 与 `apply_routing` | 在生成阶段选好 RR 并标记设备。随后场景调用 `emu.render()`，由 SEED 原生 iBGP 或 MPLS 层生成会话配置。 |

生成后可用 `generator.get_plan(asn)` 查看 PoP、每条链路的两端和平面。渲染后用 `generator.get_routing_report(asn)` 查看实际配置的邻居。手工创建 edge 的场景也可直接传入 `(router, ix)` 清单。

## 生成和启动 AS64 六站例子

在 `examples/basic/A64_topology_generator` 目录执行下面的命令。示例使用 Python 3.10+、仓库的 SEED 依赖和 SciPy。这里直接调用仓库虚拟环境的解释器，已配置 SEED 的其他环境也可以用自己的 `python`。

```bash
../../../.venv/bin/python -m pip install -r requirements.txt
../../../.venv/bin/python topology_generator.py --override
docker compose -f output/docker-compose.yml up -d --build
```

生成的 Compose 文件默认包含仿真节点和 InternetMap，默认项目名为 `a64pop`。Linux Docker 主机需要提供内核 BPF 挂载，并留出 8081–8083 端口。两个网页绑定在本机回环接口，流量观测服务使用 8081，抓包文件存放在项目的 `map_captures` 命名卷。

## 生成和观察 mini Internet

IX100–105 依次对应成都、北京、西安、广州、上海、杭州。坐标集中在 `mini_internet.py` 的 `IX_LOCATIONS`，每项为 `IX 编号: (纬度, 经度, 城市名)`。每个 IX 的路由服务器、接入该 IX 的 transit 边缘路由器及其站内核心使用同一坐标。AS154 的附加主机 `host_new` 保留地址 `10.154.0.129`。

在本例目录运行下列命令。两个入口共用 8081–8083 端口。默认运行 mini 需要这些端口以及 B00 使用的 Docker 容器名和子网可用。Compose 会按依赖顺序构建基础镜像和仿真节点。

```bash
../../../.venv/bin/python mini_internet.py
docker compose -f output-mini-internet/docker-compose.yml up -d --build
docker compose -f output-mini-internet/docker-compose.yml exec -T brdnode_2_r100 birdc show protocols
```

默认每站两个平面，AS2、AS3 均有四个 PoP，自动启用双 RR。AS4 有三个 PoP，AS11、AS12 各有两个，均使用 iBGP 全互联。编译时可用 `--mpls` 启用 MPLS，用 `--planes N` 指定平面数。默认双平面下，AS2 的 RR 是西安的 `e102c1`、`e102c2`；AS3 的 RR 是成都的 `e100c1` 和杭州的 `e105c2`。运行后可以打开地图观察各 AS，也可以运行 `docker compose -f output-mini-internet/docker-compose.yml down` 关闭场景。[拓扑图](http://127.0.0.1:8082/pro/map) · [地理图](http://127.0.0.1:8083/pro/map/3d)

**观察 Core 环和网状结构可以选 AS3。** 它的四个站都是 Core。下面三种结果使用同一批 IX、坐标和 eBGP 会话。每条 PoP 邻接在双平面中对应两条跨站专线。

| mini_internet.py 的选项 | AS3 的 Core 邻接 | 跨站专线数 |
|---|---|---:|
| 省略 `--topology-seed` | IX100 → IX103 → IX105 → IX104 → IX100，组成四站环 | 8 |
| `--topology-seed 1` | 在环上增加 IX103 ↔ IX104 | 10 |
| `--topology-seed 9` | 在环上增加 IX103 ↔ IX104 和 IX100 ↔ IX105，四站全互连 | 12 |

## 观测 AS64 默认拓扑

| PoP / IX | 城市（默认种子 42） | 边缘路由器 | 客户 AS | 外部邻居数 | 主角色 | 汇聚站 |
|---|---|---|---|---:|---|---|
| IX200 | 成都 | `edge200` | AS220–AS231 | 12 | Core | 否 |
| IX201 | 北京 | `edge201` | AS232–AS236 | 5 | Local | 否 |
| IX202 | 西安 | `edge202` | AS237 | 1 | Local | 是 |
| IX203 | 广州 | `edge203` | AS238 | 1 | Local | 否 |
| IX204 | 上海 | `edge204` | AS239 | 1 | Local | 否 |
| IX205 | 杭州 | `edge205` | AS240 | 1 | Local | 是 |

- **看外部接入。** 打开拓扑图，找到 IX200，沿着交换网络可以看到 12 个客户 AS 的 `router0` 和 AS64 的 `edge200`。再比较 IX201 和 IX202，分别有 5 个、1 个客户 AS。图上的 IX 是共享二层网络。[拓扑图](http://127.0.0.1:8082/pro/map)
- **看内部骨干。** 只有成都属于 Core。DS3 按经纬度选出西安和杭州承担汇聚，两站的主角色均为 Local。北京接西安，上海和广州接杭州，两个汇聚站分别上联成都。每条站间邻接在两个平面各有一条跨站链路。
- **看地理位置。** 种子决定六个真实城市怎样分配给 IX。同一 PoP 的 AS64 路由器共用城市坐标。客户 AS 的位置是在接入 PoP 周围随机生成的模拟坐标，用于分辨各个客户。[地理图](http://127.0.0.1:8083/pro/map/3d)

第一张图按默认种子 42 绘制，站点框中标明了各城市的角色。橙色接线表示各客户通过共享 IX 接入 AS64。城市之间的每条邻接在仿真器中对应两条独立的跨站链路。

![六个 PoP 的站间邻接与 21 个客户 AS 的 IX 接线](./figures/pop-and-customers.svg)

第二张图把同一拓扑展开到设备级。两个平面各有 5 条跨站链路，6 个 PoP 各有 3 条站内链路，共 28 条。每条线都标有实际网络名，可与 `output/topology.json` 对照。

![AS64 的 18 台路由器、28 条内部专网与西安、杭州的两台 RR](./figures/as64-router-links.svg)

`output/topology.txt` 列出各站角色、外部邻居数和站间邻接，`output/topology.json` 还包含设备、坐标、客户 ASN、对端地址和内部子网。可以在实验运行期间查看文本或核对活跃会话。

```bash
cat output/topology.txt
docker compose -f output/docker-compose.yml exec -T brdnode_64_edge200 birdc show protocols
../../../.venv/bin/python test_runtime.py --output output
```

`test_runtime.py` 核对边缘设备上已建立的 eBGP 会话、iBGP 邻居、跨 AS 双向 ping 和两个地图接口。观察完成后运行 `docker compose -f output/docker-compose.yml down` 关闭本实验。

## 地理位置和地址池

每条接入记录包含路由器对象或名称和 IX 编号。一台设备接入多个 IX 时，每个 IX 各写一项。位置优先取路由器的 `setGeo()`，再取场景提供的 IX 坐标或 B07 的 IX 地理锚点。如果同一设备对应多个不同位置，请用 `setGeo()` 指定其实际位置。

`internal_pool` 属于本次 AS 的生成参数。AS64 的示例显式传入 `10.64.0.0/16`，预留首个 /24，为每条新增专线分配一个 /24。默认的 `pnet1`、`pnet2`、`pnet3` 依次使用 `10.64.1.0/24`、`10.64.2.0/24`、`10.64.3.0/24`。已有地址范围会被跳过。对 /17 至 /24 的显式小池，分配从池内第一个 /24 开始。

## 拓扑算法

1. **先按外部邻居数区分 Core 和 Local。** 将经纬度保留六位小数后相同的边缘设备归入一个 PoP，累计该站真实声明的 eBGP 邻居数。按邻居数降序排列，从高到低比较相邻两档，找到第一对 `上档 > 下档` 且 `上档 ≥ 2 × 下档` 后停止。分界以上（含上档）全部为 Core，其余为 Local。相同邻居数的站点始终同级，正数到零也构成分界。无分界时，全体为 Core。默认场景是 `12 | 5, 1, 1, 1, 1`，只有成都为 Core。
2. **按地理位置选择汇聚站。** 用 Haversine 公式计算大圆距离，地球平均半径取 6371.0088 km。开设汇聚站的基准代价为该 AS 各已知位置到最近异地位置距离中位数的两倍。默认对各候选站使用这一代价；传入整数拓扑种子时，每站独立抽取 0.85–1.15 的均匀系数乘以基准代价。DS3 用这些代价和实际距离选出汇聚站。Core 和 Local 都可以承担汇聚。[DS3 论文](https://doi.org/10.1109/TPAMI.2015.2511748)
3. **连接 Core PoP。** 三个及以上的 Core 从 ID 最小的站出发，每步连接距离最近的未访问 Core，同距按站点 ID 决定，最后回到起点。两个 Core 只连接一次，一个 Core 无需跨核心站连线。传入整数种子（含 0）时，每对在环上不相邻的 Core 另有 50% 的独立概率建立直连。环边记为 `core-ring`，附加边记为 `core-chord`。四个及以上 Core 才有可选的弦。
4. **连接 Local 和汇聚站。** Local 直连最近的汇聚站，自身为代表时在本地汇聚。Local 兼汇聚站上联最近的两个不同 Core，Core 不足两个时按实际数量连接。Core 兼汇聚站复用环上相邻的 Core 作为上联，多个连边原因可以共用同一条邻接。两站且无汇聚层时直接互连。
5. **将站间邻接展开到平面。** 每台 edge 连接本站各平面核心，站内核心两两互连。每条站间邻接在每个平面各建一条独立链路。双平面中，单条跨站链路或一台核心失效后，另一平面仍保留该对 PoP 的直接连接。[RFC 6571 §3.5](https://www.rfc-editor.org/rfc/rfc6571.html#section-3.5)

物理算法也可直接通过类调用，例如 `TopologyGenerator.topologyGenerator(snapshot, plane_num=2, algorithm="geo_des", seed=3, asn=64)`。传入与仿真场景相同的 ASN、输入、算法和种子，可复现站点角色和计划链路。`generator.get_plan(asn)` 记录 `algorithm`、`seed`，默认算法还提供各站开设代价 `site_opening_costs_km` 以及基准代价 `lambda_km`。已有 AS 内部专线在物理规划时忽略，生成后与原配置取并集。在 `render()` 前以相同输入重复调用 `generator.topology_generate(...)` 会复用已经生成的设备和链路。[物理算法](./utilities/topologyGenerator.py)

## iBGP、RR 和 MPLS

已有 iBGP 策略优先。自动模式按 PoP 数决定：一至三站全互联，四站起启用双 RR。RR 候选是汇聚站的站内核心路由器；Core 和 Local 两类站都可以承担汇聚。

- 只有一个汇聚站时，使用本站的平面 1 和平面 2。仅有一台平面核心时，生成器会在创建新设备前报告无法配置双 RR。
- 至少有两个汇聚站时，在两个不同站点各取一台。超过两个候选站时，先按 IX 编号排序，再以固定种子 42 抽取两站。双平面下优先分别使用平面 1 和 2，单平面下各取本站的平面 1。

默认六站的 RR 是西安 `e202c1` 和杭州 `e205c2`。其余 16 台路由器同时与两台 RR 建立 iBGP 会话，两台 RR 之间再建立一条普通 iBGP 会话，共 33 对。可在实验运行时执行以下命令，验证停掉一台 RR 后的会话与客户连通性。脚本会重新启动该 RR 并等待收敛。

```bash
../../../.venv/bin/python test_runtime.py --output output --failover e202c1
```

设置 `mpls_label=True` 或运行时传入 `--mpls`，会为 AS64 调用 `setCoreForwarding("mpls")`，使用 FRR、OSPF 和 LDP。容器验证同时检查 LDP 邻居状态和 MPLS 标签转发表。

## AS64 六站入口的其他运行方式

| 命令行选项 | 含义 |
|---|---|
| `--pops N` | 使用前 N 个 IX 及其客户配置，可选 1–6，默认 6。 |
| `--seed N` | 控制城市分配与客户 AS 的模拟坐标，默认 42。 |
| `--algorithm NAME` | 选择 PoP 级算法，当前提供 `geo_des`。mini Internet 也支持此选项。 |
| `--topology-seed N` | 控制汇聚站开设代价和 Core 环上的额外连线。省略时使用统一开设代价和基础环。mini Internet 也支持此选项。 |
| `--planes N` | 每个站点的平面数，默认 2，至少 1。 |
| `--internal-pool CIDR` | 本次传入 AS64 的内部链路地址池，默认 `10.64.0.0/16`。 |
| `--mpls` | 启用 MPLS，宿主机需支持 Linux MPLS 内核模块。 |
| `--platform amd\|arm` | SEED 编译目标，默认 amd。 |
| `--output DIR`、`--override` | 直接运行 Python 脚本时指定输出目录、替换已有的 A64 输出。 |

切换到其他种子、站点数或转发方式之前，先关闭当前 Compose 项目，再重新生成和启动。下面以更换随机种子为例。客户数量配置随 IX 固定，站点角色、汇聚和跨站邻接按新位置重新计算。

```bash
docker compose -f output/docker-compose.yml down
../../../.venv/bin/python topology_generator.py --seed 7 --override
docker compose -f output/docker-compose.yml up -d --build
```

规划回归可单独运行 `../../../.venv/bin/python test_planning.py`。仓库 TestRunner 的入口是 [example.yaml](./example.yaml)。
