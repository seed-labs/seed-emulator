# 100-AS 骨干上的 BayWatch 实验

`large-internet.py` 读取随附的 [transit100_topozoo50](transit100_topozoo50/README.md) 底图，编译 2,157 个边界路由器、1,856 个核心路由器和 38 个交换点路由服务器，共 4,051 个 Kubernetes 工作负载。50 个 transit AS 各使用一张不同的 Topology Zoo 图。实验在已有的路由器上取样，测量源额外安装 Python 3。

| 路径 | 用途 |
| --- | --- |
| [large-internet.py](large-internet.py)、[config.yaml](config.yaml) | 拓扑编译入口和 Kubernetes、镜像、VLAN 配置 |
| [transit100_topozoo50/](transit100_topozoo50/README.md) | 原始底图快照、生成器、编译输入、逐 AS 和逐接口清单 |
| [experimentSites.py](experimentSites.py) | 源和目标的仿真 ASN、路由器和接口，从接口清单解析 IP，从运行中的命名空间定位源工作负载 |
| [tc_baywatch.py](tc_baywatch.py) | 设置和恢复实验源接口延迟，按底图接口为四组测量路径安装及撤销 WCMP |
| [testing/verifyReachability.py](testing/verifyReachability.py) | 对五对端点检查双向 FIB 出接口和 ICMP 收发 |
| [testing/runAuthorExperiments.py](testing/runAuthorExperiments.py)、[testing/plotAuthorExperiments.py](testing/plotAuthorExperiments.py) | 使用 BayWatch EM 与 Diamond-Miner 的原始调度，采集并汇总 A、B、C |
| [rr4954/](rr4954/README.md) | 旧 RR4954 的编译、端点部署脚本、原选点清单与历史记录，使用原 RR4954 工作区的配套数据 |

## 复现 BayWatch EM

[固定 1,584 对源宿的 A 实测结果](results/frozen-a-20261211/README.md) 在同一张图上展示原作者 BayWatch EM 和 Diamond-Miner 的全图节点、边 Recall。11 档共享 4,013 台路由器和 7,011 条边的固定分母。[实验口径与复跑命令](testing/designTopologyA.md)

[全拓扑节点、边与已有探针覆盖](results/topology-coverage/README.md) 提供逐节点、逐边的底图清单，并标出四个测试目的在各档 GC 下实际走到的位置。

[GC=0 重新选点及实测覆盖](results/gc0-endpoints-20261211/README.md) 给出后续实验使用的 1,584 对固定源宿。统一预算验证见证 4,010 台路由器和 6,902 条边，按缺口补测后为 4,012 台和 6,923 条。[完整源宿位置清单](results/gc0-endpoints-20261211/endpoint-pairs.csv)

[原 32 对源宿的 A 实测曲线和完整数据](results/global-a-20261211/README.md) 覆盖平均配置 GC 为 0.0 至 1.0 的 11 档、32 对固定源宿和 5 次重复。主图按全部 4,013 台路由器和 7,011 条邻接计分，另图按固定源宿基线的 313 台路由器和 349 条边计分。[配置、计分与复跑方法](testing/designTopologyA.md)

[2026-12-08 BayWatch EM 实测、图表与数据](results/t02-topozoo-author-v3-20261208/README.md)

[实验二 · 六类路由故障的监测结果](results/six-route-faults-20261211/README.md) 对照两个入口的 BayWatch 逐流观测、业务回显、BGP UPDATE 和实际转发表，覆盖部分可达性故障、BGP 僵尸路由、BGP 路由泄漏，以及下一跳集合、分流比例和下游可达性三种变化。

[实验 C 扩展 · 路由故障可见性](results/t02-topozoo-fault-visibility-20261211/README.md) 在 Heanet 双路径上比较均衡与低概率分支撤路、分流权重错误、回程切换、路由 MTU 配错和备用路径失效。记录每个事件的实际转发表、作者 Bootstrap 快照、逐流应答、独立业务与恢复结果。采集与绘图入口分别为 [runFaultVisibility.py](testing/runFaultVisibility.py) 和 [summarizeFaultVisibility.py](testing/summarizeFaultVisibility.py)。

[runAuthorExperiments.py](testing/runAuthorExperiments.py) 使用下文列出的四组 WCMP 路径。它先验收底图，再在每组原测量源的上一跳发包，保证 TTL 2 到达分流入口、TTL 3 到达下一跳、TTL 4 到达目的。四组端点的双向实测及全部 48 个权重配置的校准都须通过。每个目的只使用一个仿真地址，探针在相同五元组上关联相邻 TTL 的应答。每次试验使用独立数据库表，结束时导出逐 TTL 计划、原始应答、算法输入输出及发现的边。

- A 的两个方法分别调用作者 `baywatch_v3.0_with_em.py` 对应的完整测量循环和 Diamond-Miner 1.1.9 的 `InsertMDAProbes` 查询（发行版默认的 D-Miner Lite 计算，固定失误率 0.05）。首轮均按 TTL 2–32、每个 TTL 六包开始，后继预算由各自的算法决定。GC 指所选四个 WCMP 分流入口的平均归一化 GC。每档另存标准 GC。原论文图 3 同时绘制两种方法的节点与边 Recall，使用 100 张拓扑的全图真值。本例按四个入口及其下一跳计分，统计口径见[探针预算与 Recall 审计](results/t02-topozoo-author-v3-20261208/README.md#为什么-a-的-baywatch-recall-达到-100)。
- B 运行论文附录 G 四组十路权重，五次独立重复，每段十个快照。每个快照冷启动一次，统计所有实发 UDP 包、分流两跳的包数以及边 Recall。作者的两个公开入口接收当期观测；在固定提交中未找到连接历史快照的 Predictive 入口。
- C 在回程固定于健康分支时设置无变化对照，依次实施撤支、黑洞和仅抑制 ICMP 三类干预并恢复。每个状态保存一次作者 Bootstrap 的发现边集，用同一批见证流与独立 UDP 回显核对业务影响。异常判据由本地实验定义。

在本目录使用 Python 3.10、可访问集群的 kubeconfig 和独立 ClickHouse 24.8 实例运行。以下命令让数据库只监听本机，`k` 是 T02 kubeconfig 的实际路径。结果目录须为新路径。

```sh
python3.10 -m venv .author-venv
.author-venv/bin/pip install torch==2.1.1 --index-url https://download.pytorch.org/whl/cpu
.author-venv/bin/pip install -r ../code/requirements-author.txt
db=$(docker run -d --rm -p 127.0.0.1::8123 -e CLICKHOUSE_SKIP_USER_SETUP=1 clickhouse/clickhouse-server:24.8)
url="http://$(docker port "$db" 8123/tcp)"
until curl -fsS "$url/ping"; do sleep 1; done
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 .author-venv/bin/python testing/runAuthorExperiments.py results/author-run --kubeconfig "$k" --database "$url"
.author-venv/bin/python testing/plotAuthorExperiments.py results/author-run results/author-plots
docker stop "$db"
```

可用 `--events-only` 在新的结果目录单独复测 C。这个入口先检查双向可达性、重做 Heanet 两路均衡的概率校准，再注入事件。绘图可用 `--events <C 的结果目录>` 指定此次采集。Linux 的 1∶1 和 10∶10 通过约分匹配同一校准比例；重新激活后仍要用实发见证流检查路径。

部署适配保存在 [authorMeasurement.py](../code/authorMeasurement.py)。它把发布版逐 TTL 累计预算的增量转换为固定目的、随机源端口的真实探针，允许 ClickHouse 为仿真保留地址生成链路。CSV 直接包含真实轮次，用单工作线程执行每前缀估计，同步数据库写入后省去十秒等待。原版统计函数、EM、下一轮预算、完成状态和轮数上限均由 [上游入口及其依赖](../upstream/README.md) 提供。[作者代码](https://github.com/NASP-THU/BayWatch/tree/05dd244883386545a0c6c940a20784540567659b/examples) · [论文 §3.1、§4.3、§5、附录 G](https://www.usenix.org/system/files/nsdi26-guan-zhongxu.pdf)

## 本地编译

从本目录运行。拓扑编译需要 Python 3.10+ 及随附的依赖，测量主机上的 EM 与绘图另使用 NumPy 和 Matplotlib。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r transit100_topozoo50/requirements.txt numpy matplotlib
.venv/bin/python large-internet.py
```

默认写入新的 `output/`，其中 `k8s.yaml` 定义网络与部署，`images.yaml` 对应镜像构建上下文。已有输出时使用 `--output` 选择新目录。原先随底图复制的 `transit100_topozoo50/output/` 是底图编译产物。

`--config` 可替换随附配置。必填的 `compiler.namespace`、`registryPrefix`、`imagePullPolicy` 设置命名空间、镜像前缀与拉取策略。`cni.cniType` 和 `cni.localLinkCniType` 取 `macvlan`。`fabric.macvlanVlanMode` 启用 VLAN，`fabric.mtu` 设置 MTU。编译按 `fabric.vlanTrunks` 顺序，使用每条 trunk 的 `name`、`masterInterface`、`vlanStart`、`vlanEnd` 分配子接口。部署需要集群工作节点提供对应的物理 trunk、VLAN 子接口和 Multus macvlan 网络。

将 `images.yaml` 列出的节点镜像推送到清单指定的仓库后，可在已准备好 trunk 的集群中应用清单。命令中的 `kubeconfig.yaml` 由部署环境提供。

```sh
kubectl --kubeconfig kubeconfig.yaml apply -f output/k8s.yaml
```

## 正式实验顺序

1. **启动仿真网络。** 部署 `transit100_topozoo50`，核对目标命名空间、工作负载就绪情况和路由收敛状态。
2. **验收可达性。** 对本轮源、目的清单中的每一对，检查双向 FIB 出接口并在仿真接口间实际收发包。记录失败的端点及原因，修复后复测。
3. **配置路径概率。** 全拓扑 A 使用最终生成的整数权重计算各下一跳配置概率及平均 GC，下发后直接进入探测。需要时只抽查少数节点。历史四入口实验及 B、C 的校准口径见各自的实测报告。
4. **执行 A、B、C。** A 扫描 GC 并统计节点和边 Recall。B 使用实测 LBR 驱动的权重，报告已复现的 EM Bootstrap 的实发探针数和 Recall。C 在健康基线上注入路由事件，用事件时间和转发记录核验告警，恢复后复测可达性。

## T02 集群上的部署

T03 可以复用 T02 的 K3s 节点、镜像仓库和两个 VLAN trunk。两套清单重用 VLAN 编号，所以先清理 T02 工作负载并确认旧命名空间已经消失，再用 T02 的 kubeconfig 部署 T03。部分 AS 超过单个 worker 的 Pod 上限，这套集群采用 `roundRobin` 放置。T03 的镜像使用独立仓库前缀。

```sh
t=/home/lxl/k8s/examples/internet/T02_rost/large-internet
d=/data/lxl/seedemu-t03-baywatch
k="$t/kubeconfig.yaml"
python3 "$t/k8stools.py" up -f "$d/output" -k "$k" -d "$t/configK3s.yaml" --partition roundRobin --image-registry-prefix 192.168.157.11:5057
```

| 测量组 | 入口 | 并行分支 | 目的 |
| --- | --- | ---: | --- |
| Heanet，AS873 | e1c1 | 2 | e205c1 |
| Airtel，AS909 | e20c1 | 3 | e321c1 |
| Navigata，AS926 | e40c1 | 4 | p11c1 |
| 跨 AS，IX1 | AS1001 r1 | 10 | AS889 r1 |

[tc_baywatch.py](tc_baywatch.py) 从接口清单解析每一跳，在测量 Pod 内设置专用策略路由表。每组使用一个 `198.18.x.0/30`，入口使用 `net.ipv4.fib_multipath_hash_policy=1`。安装权重后读回 Linux FIB，根据同一五元组的 TTL 1、TTL 2 和目的端 UDP 端口不可达回复校准路径。一个完整流须同时命中入口、某个预设分支和目的。为测量应答，在参与的路由器上临时取消 ICMP 按目的限速，共享 IX 的分支临时关闭重定向，退出时恢复。每条路径记录发送数、完整流数、观测概率和 Wilson 95% 区间。校准与正式测量使用互不相交的源端口区间。
