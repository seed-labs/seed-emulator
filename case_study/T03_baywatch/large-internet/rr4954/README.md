# RR4954 上的 BayWatch 拓展实验

本目录保留 RR4954 的编译和部署脚本、选点清单及历史实验记录。以下完整测量步骤使用原 RR4954 工作区的 T01、T02、testing 和 results 归档。本 checkout 中 100-AS 实验的入口见[上一级](../README.md)。

在相同的四个源 AS 中选择集中于同一交换点或分布于四个交换点的路由器。两种布点使用相同的四个源 AS、24 个目标 AS 和探测预算。比较的对象是流经过的 IP 接口和有向相邻跳。RR4954 成员关系供选点，运行时的转发表和逐流轨迹供核验发现结果。在每台选定路由器的原生 RR 环网 LAN 挂接源或目标主机，发送端通过该路由器访问远端 AS 内的目标。

| 文件 | 用途 |
| --- | --- |
| `testing/planMonitoringSites.py` | 本地选点入口，读取相邻 T01 案例的 RR4954 底图与 ASN 映射，按种子输出 JSON |
| [monitoring-sites.json](monitoring-sites.json) | 默认种子 20261120 的候选清单，含输入摘要、源 AS 的两种布点、目标附着点 |
| `testing/design.md` | 拟开展的拓扑与分流配置、部署核验、控制变量和指标 |

以下命令从本目录重建清单，并与随附版本逐字节比对。

```sh
python3 testing/planMonitoringSites.py > /tmp/baywatch-monitoring-sites.json
diff -u monitoring-sites.json /tmp/baywatch-monitoring-sites.json
```

`--seed` 可生成另一批候选。脚本复用 RR4954 读取器及其 input 目录（原归档 `../../../T01_lars/large-internet/topology/`）。输出使用底图映射后的 AS 和 IX 编号，`router` 是所属 AS 内的挂接路由器名称。每种布点将四个源与全部 24 个目标配对。清单供原生编译和向已运行底图挂接测量主机时共同使用。

本次实测在已运行的 RR4954 集群执行。采集器读取 `deployMonitoringSites.py` 从运行中 Pod 生成的 `output/sites.json`。另有完整拓扑的原生编译产物，供单独部署和复核节点配置。

## 独立编译完整拓扑

[large-internet.py](large-internet.py) 创建包含完整 RR4954 的新拓扑。[topology/buildExperiment.py](topology/buildExperiment.py) 在选定路由器的原生环网上加 8 个源和 24 个目的主机，共 4,986 个工作负载，其中 4,542 个是原 AS 边界路由器，412 个是交换点路由服务器。每个目的主机将该环网的空闲地址作为目标 VIP，代理回应对此地址的 ARP。到这个 /32 的转发先经主机的 Linux ECMP，两条分支和接收端各处于独立网络命名空间。原有 BGP 和 OSPF 负责源 AS 到目的 AS 的传递。

```bash
python3 large-internet.py
```

[config.yaml](config.yaml) 提供以下必需的编译字段。程序也可用 `--config` 提供另一个设置文件，用 `--plan` 选择清单，用 `--output` 指定输出目录。

| 配置组 | 字段和用途 |
| --- | --- |
| compiler | `output` 是生成目录，默认为 `output-native/`。`namespace` 指定资源所在命名空间。`registryPrefix` 用于生成镜像引用，应与部署环境匹配。`schedulingStrategy` 和 `imagePullPolicy` 控制按 AS 调度与镜像获取。 |
| cni | `cniType`、`localLinkCniType` 指定两类链路均使用 macvlan，`defaultMasterInterface` 给出网卡名。 |
| fabric | `mtu` 设置链路 MTU。`macvlanVlanMode`、`vlanStart`、`vlanTrunks` 指定 VLAN 和可用 trunk、网卡与标签范围。 |

生成的 `k8s.yaml`、`images.yaml` 和节点镜像上下文供 K3s 部署。生成的 `baywatch-manifest.json` 保存实际挂接的 AS、环网、源和目的 IP、原生下一跳、主次接口别名以及规模计数。独立部署时需为此底图提供专用 VLAN 和节点资源。复用已经运行的同一 RR 底图可专门部署实验主机。

[topology/controlTarget.sh](topology/controlTarget.sh) 在目标 Pod 内创建两条 veth 分支。每个实验端点有自己的网络命名空间，内部分支间可复用运输地址。控制器将这些地址映射到该目标在原生 AS 环网内的两条分支应答 IP。`equal`、`three`、`skew` 分别设置 1∶1、3∶1、15∶1 的按流分流，`cut` 撤去次支并关闭其入口 veth，`down` 关闭两条分支，`silent` 仅抑制次支的 ICMP Time Exceeded。`restore` 恢复上一次分流权重，`show` 输出内核路由、接口状态和代理 ARP 条目。

## 在运行中的 RR4954 集群部署测量端点

本次实验复用了 T02 的 RR4954 路由器、交换点和已宣告的 AS 内部前缀。8 个源和 24 个目的 Pod 分布在 16 台工作节点上，在 `seedemu-t03-baywatch` 命名空间中通过 Multus 接入相应路由器的环网接口。一个目标 Pod 内的两条分支分别有可辨认的 ICMP 应答地址，受控撤支和 ICMP 抑制发生在该 Pod 内。源到目标入口之间的数据包先经过原有 RR4954 转发面。

以下命令从本目录执行。默认使用相邻 T02 案例生成的 `kubeconfig.yaml` 和 `configK3s.yaml`。后者提供内网镜像所在节点的 SSH 设置，首次部署时将已缓存的 Python/iproute2 镜像以 T03 专属名字推送到该集群的私有仓库。可用 `--kubeconfig`、`--cluster-config` 指定对应文件。

```bash
python3 deployMonitoringSites.py render
python3 deployMonitoringSites.py up
python3 testing/verifyBackboneRoutes.py
python3 testing/recordDeployment.py --output output/deployment.json
```

[deployMonitoringSites.py](deployMonitoringSites.py) 按实际运行的 RR 路由器确定挂接点、工作节点和网关，核对环网地址占用，再生成 `output/workload.json` 和 `output/sites.json`。verifyBackboneRoutes.py（原归档 `testing/verifyBackboneRoutes.py`） 在各源和目标的原生网关做双向 FIB 查表，将每对的实际输出接口和可探测标记写入 `output/reachability.json`。正式探测仅使用双向均命中仿真接口的组合。本次两种布点各有 92/96 对通过。recordDeployment.py（原归档 `testing/recordDeployment.py`） 把 Ready 且未终止的 Pod 与 RR4954 原始 AS/IX 清单逐一匹配，记录采集时刻及缺失项。随附的 运行规模快照（原归档 `results/deployment.json`） 来自测量期间的实际集群。

## 采集与核验

在本目录运行下列命令。它们在现存的 T02 RR4954 K3s 中创建本例专用的源和目标，在目标私有转发段上切换链路，记录数据后移除测量工作负载。结果目录必须是新目录。一次正式采集应独占这些测量端点。

```sh
rr_config=../../../T02_rost/large-internet/kubeconfig.yaml
python3 deployMonitoringSites.py up --kubeconfig "$rr_config"
kubectl --kubeconfig "$rr_config" -n seedemu-t03-baywatch wait --for=condition=Ready pods --all --timeout=180s
python3 testing/measureBackbone.py --kubeconfig "$rr_config" results-new
python3 testing/recordDeployment.py --kubeconfig "$rr_config" --output results-new/deployment.json
python3 testing/auditForwarding.py --kubeconfig "$rr_config" --results results-new
python3 testing/summarizeMonitoring.py results-new
python3 testing/plotMonitoring.py results-new results-new/monitoring.pdf
kubectl --kubeconfig "$rr_config" delete namespace seedemu-t03-baywatch
```

实验时间表、策略、计分和路径校准见设计说明（原归档 `testing/design.md`）。实测结果及原始记录（原归档 `results/README.md`）包括逐流回复、逐轮算法决策、独立终点探测和校准失败的端点对。重算随附结果只需最后的统计与绘图脚本，输入目录改为 `results`。

## 在目标机独立核对业务转发

正式测量结束、各目标恢复等权后，auditForwarding.py（原归档 `testing/auditForwarding.py`） 从通过校准的事件组中取一条短路径，在 3∶1 分流下各选一条稳定经过主、次支的 UDP 流。两流源端口在五个阶段保持固定。接收端命名空间的两条入口分别运行 tcpdump，按 UDP 五元组和每包唯一负载核对实际到达接口，审计结束恢复该目标原先的权重。

```sh
python3 testing/auditForwarding.py --results results --kubeconfig ../../../T02_rost/large-internet/kubeconfig.yaml
```

本次从 AS1392 到 AS1464，各流每阶段发送 3 个高 TTL 数据包。在 3∶1、次支 ICMP 静默、次支切断、两支均断、恢复 3∶1 五个阶段，主/次接收接口依次收到 3/3、3/3、6/0、0/0、3/3 个包，两个捕获进程的内核丢包计数均为零。第二阶段，同一条次支流的 TTL 4 探针超时，高 TTL 的 3 个数据包仍经次支交付。五元组、探针与内核读回（原归档 `results/forwarding-audit.json`） · 主支 PCAP（原归档 `results/forwarding-audit-bwa.pcap`） · 次支 PCAP（原归档 `results/forwarding-audit-bwb.pcap`）

## 全网 IPv4 转发表快照

collectNetworkFib.py（原归档 `testing/collectNetworkFib.py`） 将 RR4954 的 AS、IX 和路由器身份与当前 Ready Pod 逐一匹配，通过 SSH 在各工作节点查询 containerd 任务，读取对应网络命名空间内的 IPv4 主表、策略路由规则和接口地址。每个成员路由器使用第一个原生环网接口的 IPv4 作为代表地址。每条 JSONL 记录保留工作节点、Pod UID、网络命名空间 inode、读取时间以及内核给出的下一跳和权重。仅经管理接口 eth0 转发的路由以排除计数和是否存在管理默认路由表示。

```bash
python3 testing/collectNetworkFib.py --output results-new/network-fib --parallel 16
```

本次采集在 31 秒内读取 4,542 台成员路由器和 412 台交换点路由服务器，采集前后核对 Pod 和容器身份一致。24 份 gzip 压缩 JSONL 中共有 19,059,389 条 IPv4 主表项，797,667 条含多个下一跳。各路由器的 FIB 在自己的记录时间读取；该清单描述可供内核选择的下一跳，逐流实际转发情况另行测量。逐节点清单（原归档 `results/network-fib/inventory.json`） · 分片路径及 SHA-256（原归档 `results/network-fib/manifest.json`）

## 仅从源端观察完整路径

measureEndpointVisibility.py（原归档 `testing/measureEndpointVisibility.py`） 在每个原生 AS 成员路由器按预设种子选择至多四个其他成员，覆盖同 AS、跨 AS 多路径以及相对较短和较长的跨 AS 路径。短、长两层分别依据该源所有跨 AS 合格目标的最短跳数第 25、75 百分位选取。每对均需通过双向仿真 FIB 检查，所有潜在 TTL 应答者也要有到源的仿真路由。正式发送前，先在目的检查至源的 ICMP 回程，再在源核准各 UDP 五元组的实际出接口。

probeEndpointVisibility.py（原归档 `testing/probeEndpointVisibility.py`） 在原生成员的网络命名空间内运行。每条流固定源端口和目的端口，再从 TTL 1 开始逐跳发包。以 UDP 负载校验回引，记录 ICMP 类型、代码、应答 IP、往返时间和未应答 TTL。两个源端口为 59001、59002，目的端口为 45872。每个 worker 上的全部源共享速率上限，默认每秒 240 个包。summarizeEndpointVisibility.py（原归档 `testing/summarizeEndpointVisibility.py`） 把应答地址映射至已有路由器身份，只连接相邻 TTL 的已知回复；还可对同一批源目标提取分布式采集的真实逐跳包。

```bash
python3 testing/measureEndpointVisibility.py --paths results/network-paths --output results-new/endpoint-visibility
python3 testing/summarizeEndpointVisibility.py --results results-new/endpoint-visibility --paths results/network-paths
# 全网抓包完成后，在完全相同的源目标样本上比较两种观测方式
python3 testing/summarizeEndpointVisibility.py --results results-new/endpoint-visibility --paths results/network-paths --census results/network-census
```

此次 固定样本（原归档 `results/endpoint-visibility/sample.json.gz`） 含 4,542 个源和 18,168 个有序源目标对。原始逐 TTL 记录按工作节点存放在 `results/endpoint-visibility/traces/`。分母按源目标分别累计可行转发图上的有向路由器邻接，同一条物理邻接若可用于多个目标会分别计入相应路径。该抽样特意增加了多路径与长距离目标，其比例只描述所抽样本。计数及分层结果（原归档 `results/endpoint-visibility/visibility-summary.json`） 对有序完整路径另按端点对去重；每条必须收到目的应答、每一跳均可映射、全部有向相邻跳均合法。两端口合计核实 18,159/23,933 条可行序列（75.87%），18,037 对同时得到两个完整响应序列，其中端口变化后序列不同的有 0 对。159 次超时的直接证据仅为 350 毫秒窗口内缺少匹配回复。逐对完整序列与端口（原归档 `results/endpoint-visibility/confirmed-paths.jsonl.gz`）

## 原生 RR4954 的全网逐跳测量

每台路由器或交换点路由服务器各用一个已有的仿真网地址。先从全网转发表（原归档 `results/network-fib/manifest.json`）枚举每个有向端点对的候选路径，再在原有的全部 4,954 个节点挂接入方向采集器。每个可达端点对发一个带本次运行标记的 UDP 包，有多条候选路径的对再用三个源端口各发一次。对每个包按入接口上的 TTL 排序，检验源、目的和每一对相邻的路由器。网内记录与前节只靠源端 ICMP 的抽样各自保存。

以下命令从本目录执行。转发表分析可以离线重算。重新发包需要运行同一 RR4954 集群，使用按当前容器身份核实的输入清单和新的输出目录。工作节点各自限制发送速率，采集器只保留匹配本次标记的原生接口 UDP 入包，发送结束后关闭。

```sh
python3 testing/collectNetworkFib.py --output results-new/network-fib
python3 testing/analyzeNetworkPaths.py --fib results-new/network-fib --output results-new/network-paths
python3 testing/runNetworkCensus.py results-new/network-census --fib results-new/network-paths
python3 testing/scoreRouterTraces.py results-new/network-census --fib results-new/network-paths
```

随附的路径分母与转发表核对（原归档 `results/network-paths/README.md`）说明代表地址、允许的下一跳、候选路径计数和矩阵还原方法。全网发包清单（原归档 `results/network-census/run.json`）和逐包评分（原归档 `results/network-census/score.json`）按四种端点角色组合、是否有等价多径以及使用的源端口数给出结果。可查询一对端点的每条候选序列及其观测状态。

```sh
python3 testing/scoreRouterTraces.py results/network-census --pair 1694/r23 2240/r13
```

正式全网采集结束后按相同有序端点对提取入站包。网内有 18,168 对各观察到一条完整合法序列。其中 18,159 对的序列也由源端确认，另 9 对的源端两个端口均收到终点回应，但各有中间跳应答缺口。独立网内探针在这 9 对上补足了完整序列。两种方法的 UDP 端口、测量时间不同，这一对照能核实同一对端点上的路径，尚不足以判定某次 ICMP 无应答的原因。源端和网内分别核实 213,335 和 213,351 条按对累计的邻接，两者相差的 16 条分布于 8 对。逐对序列交叉核验（原归档 `results/endpoint-visibility/paired-paths.jsonl.gz`）

## 冷启动与历史复测的全网边覆盖

在 4,954 个原生节点上，按方向对本轮标记包经过的相邻节点去重。分母包括成员路由器之间的转发邻接，以及到达交换点路由服务器的最后一跳。两种策略在同一个稳定测量窗口分别实际发包，冷启动对每个网内可达的有向端点对发一个探针。历史方法从先前的实测轨迹选取代表流，补充新五元组探索，并根据新一轮收到的包重新计分。

本轮三项结果与复核命令（原归档 `results/topology-edges/README.md`）列出冷启动边覆盖率、历史复测边召回率和实发探针开销。冷启动原始分片（原归档 `results/topology-edges/cold/run.json`）、冻结的历史探针计划（原归档 `results/topology-edges/plan/README.md`）及独立转发表核对（原归档 `results/edge-monitoring-fib/before.json`）保存了各项计数的来源。
