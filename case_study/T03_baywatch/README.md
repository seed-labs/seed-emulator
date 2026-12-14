# T03 BayWatch

两个规模共用 UDP/ICMP 采集代码。大规模主实验直接使用作者发布的 BayWatch EM 测量循环和 Diamond-Miner 查询。mini 用六节点菱形拓扑验证分流、撤支和恢复；large 使用 100 个 transit AS 的骨干，在三个 Topology Zoo 子图和一个跨 AS 交换点配置 WCMP，测量 GC 与 Recall、两种模式的成本以及路由故障。

| 目录 | 内容 |
| --- | --- |
| [upstream/](upstream/README.md) | BayWatch 固定提交的作者原文件，以及实际调用和参考的函数清单 |
| [code/](code/) | 我们编写的探针、容器内采集会话、采样预算估计、作者 EM 的数据适配和 SEED 接口延迟设置 |
| [mini-internet/](mini-internet/README.md) | 六节点 Docker Compose 拓扑、`tc_baywatch.py`、`testing/` 下的采集、重算与绘图，以及原有 `results/` |
| [large-internet/](large-internet/README.md) | `transit100_topozoo50` 的 Kubernetes 编译、实验布点、`tc_baywatch.py` 和 `testing/` 下的校准、实验与绘图 |

BayWatch EM 的 A、B、C 的测量范围、成本和结果见[大规模实测报告](large-internet/results/t02-topozoo-author-v3-20261208/README.md)。整张底图及当前探针实际走到的范围见[全拓扑清单](large-internet/results/topology-coverage/README.md)。

原 RR4954 的编译和部署资料单独保存在 [large-internet/rr4954/](large-internet/rr4954/README.md)。
