# 多模态城市 AS 网络

[English](README.md)

本示例基于 SEED Emulator 构建一个全国规模的多模态网络。40 个城市分别建模为
40 个自治系统，通过 BGP 底层网络互联。在底层网络之上，每个城市运行一个模态网关，
使用 **IPv4、IPv6、geoip、MPLS 和 SCION** 五种传输模态承载业务流量，并且可以
逐跳在模态之间切换。弹性路由控制器观测每条传输腿的健康状态，在运行时更新网关路由
和路径冗余。

本示例定位为异构网络实验平台，可用于研究流量如何在不同网络体系结构之间穿越、
某种模态失效时路由如何响应，以及多路径冗余如何在资源与可靠性之间取得平衡。

## 架构

```
            城市 A                                         城市 B
 ┌───────────────────────────┐                ┌───────────────────────────┐
 │  业务主机 (IPv4/IPv6)      │                │  业务主机 (IPv4/IPv6)      │
 │            │              │                │             ▲             │
 │      模态网关 ────────────┼── IPv4 / IPv6 ─┼──▶ 模态网关               │
 │   (TUN + MSH + agent)     │   geoip       │  (TUN + MSH + agent)      │
 │                           │   MPLS / SCION │                           │
 │   边界 / 内部路由器        │◀── BGP/OSPF ──▶│   边界 / 内部路由器        │
 └───────────────────────────┘                └───────────────────────────┘
                     ▲ 探测 / 遥测 / 路由 ▲
                     └────────── 弹性路由控制器 ──────────┘
```

| 层次 | 说明 |
|---|---|
| 底层网络 | 每个城市一个 AS，每个 AS 包含两个内部网络和两台路由器；城市之间运行 eBGP，AS 内部运行 iBGP/OSPF。节点按城市名和角色命名。 |
| 网关 | `ModalGatewayService` 是标准的 SEED Service/Server。逻辑网关通过 `Binding` 部署到节点上，地址和对端在配置阶段解析。 |
| 数据平面 | 业务 IPv4/IPv6 报文进入双栈 TUN 接口，封装 16 字节的模态垫片头（MSH，携带源/目的 EID），再按网关路由表选择的传输腿转发。 |
| 模态 | IPv4 UDP 与 IPv6 UDP 传输腿、geoip（带地理坐标头的 UDP）、MPLS（基于 AF_PACKET 的单标签以太网帧）以及 SCION（SCION v0.12 用户态协议栈）。 |
| 观测 | 每条传输腿独立探测。网关通过管理 API 提供健康状态、遥测、探测状态（`unknown`/`up`/`down`）和 RTT。 |
| 控制 | 目的树控制器（BFS 或 NSGA-II 策略）和路径级冗余控制器（GROW/SHRINK，配合报文复制与去重）。 |
| 可视化 | 可选的 SEED Internet Map 组件，包括 2D 拓扑视图、地理视图和流量观测服务。 |

## 拓扑

默认部署使用 national 配置：

| 项目 | 数量 |
|---|---|
| 城市 / AS | 40 |
| 城市间底层链路 | 55 |
| 基础节点 | 160 |
| 业务主机 | 40（每个城市一台双栈主机） |
| 传输腿 | 130 —— IPv4 55、geoip 55、IPv6 5、MPLS 5、SCION 10 |

IPv4 和 geoip 传输腿覆盖全部底层链路。IPv6 和 MPLS 传输腿使用选定相邻城市之间的
专用以太网邻接，SCION 传输腿通过 SCION 控制平面和数据平面连接选定城市。完整部署
（含地图服务）约运行 244 个容器。

## 环境要求

- 安装 Docker Engine 和 Docker Compose v2 的 Linux 主机。主机需提供
  `/dev/net/tun`，容器使用 `NET_ADMIN` 权限和原始套接字。
- Python 3.10 及以上（在 3.12 上测试）。
- SEED Emulator 源码仓库。生命周期命令使用源码树中的 `seedemu.testing`。
- 本示例的 Python 依赖：

  ```sh
  pip install -r requirements-example.txt
  pip install -r requirements-validation.txt   # 可选：NSGA-II 与 schema 校验
  ```

- SEED 基础镜像：`handsonsecurity/seedemu-base:2.0` 和
  `handsonsecurity/seedemu-router:2.0`。
- SCION 工具（见下文）。
- 地图镜像（默认部署包含地图组件）：

  ```sh
  docker pull handsonsecurity/seedemu-emulator-service:1.0
  docker pull handsonsecurity/seedemu-internet-toplogy:1.0
  docker pull handsonsecurity/seedemu-internet-map-geographic:1.0
  docker pull handsonsecurity/seedemu-traffic-observer-service:1.0
  ```

- 足以运行约 244 个容器的内存和 CPU。

### SCION 工具

SCION 传输腿需要通过命令行传入两项内容：

1. **SCION v0.12 二进制目录**，包含 `router`、`control`、`daemon`、
   `dispatcher`、`scion` 和 `scion-pki`。可从
   <https://github.com/scionproto/scion/releases> 下载对应平台的 `v0.12.0`
   发布包并解压到同一目录，也可以从源码构建这些二进制。
2. **`scion-netcat` 可执行文件**，来自 scion-apps 3.4.2，在 SCIONLab Debian
   仓库中以 `scion-apps-netcat` 包发布，可以直接解包而无需安装依赖：

   ```sh
   echo "deb [trusted=yes] https://packages.netsec.inf.ethz.ch/debian all main" \
     | sudo tee /etc/apt/sources.list.d/scionlab.list
   sudo apt-get update
   apt-get download scion-apps-netcat
   dpkg-deb -x scion-apps-netcat_*.deb scion-apps
   # 可执行文件：scion-apps/usr/bin/scion-netcat
   ```

构建时这些二进制会被复制进节点镜像，生成的 Compose 项目在运行时不依赖主机路径。

## 快速开始

所有命令都在本目录下执行，请将占位路径替换为实际路径。

```sh
python3 run_example.py all \
  --seed-root /path/to/seed-emulator \
  --scion-binaries /path/to/scion-v0.12 \
  --scion-netcat /path/to/scion-netcat \
  --project seed-multimodal \
  --artifact-dir reports/run-1
```

`all` 执行完整的生命周期：清理、编译、构建、启动、就绪检查、探测、测试，最后关闭
部署。每个阶段的报告写入 artifact 目录。

## 分步运行

如需让网络保持运行以便探索，可以分阶段执行。每个阶段接受与上面相同的参数。

```sh
OPTS="--seed-root /path/to/seed-emulator \
      --scion-binaries /path/to/scion-v0.12 \
      --scion-netcat /path/to/scion-netcat \
      --project seed-multimodal --artifact-dir reports/run-1"

python3 run_example.py compile $OPTS   # 生成 output-national-platform/
python3 run_example.py build   $OPTS   # 构建镜像
python3 run_example.py up      $OPTS   # 启动容器并等待就绪
python3 run_example.py probe   $OPTS   # 检查网关管理 API
python3 run_example.py test    $OPTS   # 单元测试和 full40 运行时测试
python3 run_example.py down    $OPTS   # 停止并删除本项目的容器
```

生成文件位于 `output-national-platform/`，其中最常用的是 `docker-compose.yml`
和 `resolved_topology.json`，后者记录了部署中每个网关、传输腿、地址和 EID。

### 可视化

网络运行后可访问：

| 服务 | 地址 |
|---|---|
| 2D 拓扑 | <http://localhost:18182/> |
| 地理地图 | <http://localhost:18183/pro/map> |
| 流量观测 API | <http://localhost:18181/> |

### 与网络交互

每个网关在其网关地址的 50051 端口提供管理 API（例如北京为 `10.1.1.10`）：

| 接口 | 方法 | 内容 |
|---|---|---|
| `/health` | GET | 网关状态 |
| `/telemetry` | GET | 各模态的报文计数 |
| `/probes` | GET | 每条传输腿的状态和 RTT |
| `/routes` | GET/POST | 读取或替换路由表 |
| `/redundancy` | GET/POST | 读取或替换冗余策略 |

```sh
docker compose -p seed-multimodal -f output-national-platform/docker-compose.yml \
  exec hnode_4200000001_beijing-gateway curl -s http://10.1.1.10:50051/probes
```

业务主机地址见 `data/national_transport_plan.json`（例如北京为 `198.19.0.1` /
`fd00:198:19::1`）。可以在业务主机之间直接使用 `ping`、`curl`、`iperf` 等常用
工具，流量由模态网关承载。

## 弹性路由控制器

控制器运行在主机上，通过 `resolved_topology.json` 与各网关通信。

目的树路由：

```sh
# 基于探测为 up 的传输腿执行 BFS
python3 controller/resilient.py \
  --topology output-national-platform/resolved_topology.json \
  --report reports/controller.jsonl --poll 2

# NSGA-II 候选路径分析，或以兼容树方式下发 NSGA-II 路由
python3 controller/resilient.py \
  --topology output-national-platform/resolved_topology.json \
  --policy nsgaii-compatible-tree --metrics metrics.json --seed 7 \
  --report reports/optimized.jsonl --once
```

| 策略 | 行为 |
|---|---|
| `bfs` | 使用探测为 up 的传输腿为每个目的地构建最短跳数树，然后下发并回读每个网关的路由表。 |
| `nsgaii-shadow` | 基于每条传输腿的指标（时延、容量、抖动等）运行 NSGA-II，只报告候选路径，不下发。 |
| `nsgaii-compatible-tree` | 下发能够组成一致目的树的 NSGA-II 路径，必要时回退到 BFS。 |

路径级冗余：

```sh
python3 controller/redundancy.py \
  --topology output-national-platform/resolved_topology.json \
  --profile demand.json --report reports/redundancy.jsonl --poll 2
```

需求配置文件指定源网关和目的网关、所需可靠性、路径数量的上下限（1–4）以及每条
传输腿的可靠性。当估计可靠性低于要求时，控制器**扩展（GROW）**路径集合；当连续
五次评估表明较弱的路径已不再需要时，控制器**收缩（SHRINK）**路径集合。源网关将
每个报文复制到所有选中的路径上，中继节点按显式源路由转发，目的网关在交付前对副本
去重。失效路径会使用探测为 up 的传输腿进行修复。

## 测试

| 文件 | 范围 | 是否需要运行中的网络 |
|---|---|---|
| `test_unit.py` | 拓扑与传输计划校验、模态/邻接约定、BFS 路由构建与故障切换、冗余策略校验 | 否 |
| `test_runtime.py` | full40 部署上的五模态承载流量、跨模态路径和双栈应用 | 是 |
| `test_resilience.py` | 配合冗余控制器的传输腿故障与恢复；会关闭一个接口并修改策略，结束后恢复 | 是 |

```sh
python3 test_unit.py

python3 test_runtime.py --compose output-national-platform/docker-compose.yml \
  --project seed-multimodal --report reports/runtime.json
```

`run_example.py test` 会运行 `test_unit.py` 和 `test_runtime.py`。故障注入测试
需要针对已经启动的部署显式运行：

```sh
python3 run_example.py test --faults $OPTS
```

## 数据

拓扑数据位于 `data/`：

| 文件 | 内容 |
|---|---|
| `national_topology.json` | 城市、底层链路、模态连接和端点 |
| `national_topology.schema.json` | 拓扑文件的 schema |
| `national_transport_plan.json` | 全国部署的业务节点和 130 条传输腿 |
| `profiles/national.json`、`profiles/ci.json` | 配置选择：40 城市全国拓扑，以及 5 城市子集（北京、广州、上海、沈阳、深圳） |

`national_topology.json` 的顶层字段为 `schema_version`、`dataset_id`、
`cities`、`underlay_links`、`modal_connections` 和 `endpoints`：

| 记录 | 字段 |
|---|---|
| 城市 | `id`、`name`、`location.lat`、`location.lon`、`asn` |
| 底层链路 | `id`、`from_city`、`to_city`、`bidirectional`、`distance_km`、`configured_delay_ms`、`bandwidth_mbps`、`ports.from`、`ports.to` |
| 模态连接 | `id`、`from_city`、`to_city`、`modality`、`bidirectional` |
| 端点 | `id`、`city`、`eid`、`ip`、`mask` |

`national_transport_plan.json` 包含：

| 记录 | 字段 |
|---|---|
| 节点 | `city`、`business_ipv4`、`business_ipv6`、`host`、`gateway`、`eid` |
| 传输腿 | `id`、`underlay_edge`、`from_city`、`to_city`、`modality`、`adjacency.kind`（路由 IPv4 或专用以太网段） |

加载器（`topology_data.py`）会校验字段类型和取值范围、ID/ASN/EID 唯一性、城市
引用、重复链路以及图连通性：

```sh
python3 topology_data.py --profile national
```

## 直接生成仿真

`multimodal.py` 是生命周期使用的场景脚本，也可以直接调用：

```sh
python3 multimodal.py --profile national --gateway-runtime \
  --national-transport-plan data/national_transport_plan.json \
  --scion-binaries /path/to/scion-v0.12 --scion-netcat /path/to/scion-netcat \
  --internet-map --map-offline --map-ports 18181 18182 18183 \
  --seed-root /path/to/seed-emulator --output output-national-platform
```

| 参数 | 作用 |
|---|---|
| `--profile national\|ci` | 选择 40 城市拓扑或 5 城市子集 |
| `--gateway-runtime` | 部署模态网关和业务路由 |
| `--national-transport-plan FILE` | 部署五模态传输计划 |
| `--scion-binaries DIR`、`--scion-netcat FILE` | SCION 传输腿所需的工具 |
| `--internet-map` | 添加地图和流量观测组件 |
| `--map-offline` | 使用预加载的地图镜像，不在构建时安装软件包 |
| `--map-ports A B C` | 流量观测、2D 拓扑和地理地图的端口 |
| `--offline-build` | 基于预加载镜像构建节点镜像，不下载软件包 |
| `--output DIR` | 输出目录 |

仅包含 geoip 的静态全国部署由 `example-baseline.yaml` 提供，可通过
`python3 run_example.py all --baseline` 选择。

## 目录结构

```
multimodal-city-as/
├── run_example.py             生命周期封装脚本
├── example.yaml               全国五模态清单
├── example-baseline.yaml      全国 geoip 清单
├── multimodal.py              场景脚本
├── topology_data.py           拓扑加载与校验
├── transport_plan.py          传输计划加载与校验
├── national_deployment.py     全国五模态部署
├── offline_build.py           离线镜像构建支持
├── visualization.py           地图组件集成
├── map_geography.cjs          地理地图预加载脚本
├── dataplane/                 网关 Service、运行时 agent、SCION 协议栈
├── controller/                BFS、NSGA-II 和冗余控制器
├── data/                      拓扑、schema、传输计划和配置
└── test_unit.py, test_runtime.py, test_resilience.py
```

## 说明

- MSH 和 geoip 是本示例定义的协议。geoip 是带地理坐标头的 UDP 传输；MPLS 模态
  在相邻网关之间以单标签以太网帧转发 MSH 载荷。
- 网关 TUN 的 MTU 为 1400 字节，底层网络 MTU 为 2560 字节。
- 管理 API 面向隔离的仿真网络，不使用认证。
- 容器名和子网按城市固定，因此同一主机上同一时间只能运行本示例的一个部署。
- `test_runtime.py` 和 `test_resilience.py` 会临时修改路由或接口，并在结束时
  恢复，请在专用项目上运行。
