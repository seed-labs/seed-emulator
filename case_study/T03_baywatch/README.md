# T03 BayWatch

T03 在 SEED 仿真网络中运行原作者发布的 BayWatch EM，利用已知的路由器、链路和转发表核对探测结果。论文的两个实验都使用 [large-internet](large-internet/README.md) 的 100-AS 拓扑。

| 实验 | 测量内容 | 操作与结果 |
| --- | --- | --- |
| A · 多路径发现（实验一） | 固定 1,584 对源宿，将平均 GC 从 0 到 1 按 0.1 递增，比较 BayWatch EM 与 Diamond-Miner 的路由器和链路 Recall | [运行 A](large-internet/README.md#实验-a) · [四条曲线](large-internet/results/frozen-a-20261211/A-four-curves.pdf) · [结果表](large-internet/results/frozen-a-20261211/A-summary.csv) |
| C · 路由故障监测（实验二） | 分别改变入口转发、下游可达性和 BGP 控制面，比较固定源的探针应答与业务影响 | [运行 C](large-internet/README.md#实验-c) · [六项实验与证据](large-internet/results/six-route-faults-20261211/README.md) |

## 目录

| 目录 | 用途 |
| --- | --- |
| [code/](code/) | 两种规模共用的探针收发、原作者算法适配和链路延迟设置 |
| `upstream/` | 本地保存的 BayWatch 原作者源码，Git 已忽略该目录。[获取固定版本](large-internet/README.md#复现-baywatch-em) |
| [large-internet/](large-internet/README.md) | 100-AS 拓扑、K3s 编译与部署、WCMP 配置、实验脚本和结果 |
| [mini-internet/](mini-internet/README.md) | 独立的六节点 Docker Compose 示例，用于验证分流、撤支和恢复 |

## 如何复现

从仓库根目录进入大规模示例，按[环境准备](large-internet/README.md#复现-baywatch-em)安装依赖。已有测量记录可直接[离线重绘 A 并复核 C](large-internet/README.md#离线复核)。重新采集时，先[部署并检查仿真网络](large-internet/README.md#部署与可达性检查)，再选择 A 或 C。两个实验可单独运行，共用同一张底图时依次执行。

```bash
cd case_study/T03_baywatch/large-internet
```
