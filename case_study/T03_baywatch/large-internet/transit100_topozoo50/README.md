# 100 个 transit AS 的 Topology Zoo 骨干

本例从 B78 的 25,000 节点底图保留 100 个 transit AS。其中 50 个 AS 使用 A64 的 `TopoHubTopology`，各匹配一张不同的 Zoo 图，另外 50 个 AS 保留 B78 内部连接。2,157 台 IX 边界路由器、1,856 台核心路由器和 38 台 IX 路由服务器构成 4,051 个工作负载。

| 路径 | 用途 |
| --- | --- |
| [topology/topology.json](topology/topology.json) | 已裁切的编译输入，包括 AS、IX、对等关系、Zoo 数据集和地址池 |
| [topology/as_inventory.csv](topology/as_inventory.csv) | 原始 ASN、仿真 ASN、Zoo 图和逐 AS 节点数 |
| [topology/interfaces.csv](topology/interfaces.csv) | 每台节点的接口、所属网络、前缀、地址和 Zoo 站点 |
| [topology/topology_25000.json.gz](topology/topology_25000.json.gz)、[topology/build_topozoo_100.py](topology/build_topozoo_100.py) | 重建上述三个文件的 B78 输入快照和生成脚本 |
| [buildEmulator.py](buildEmulator.py) | 将编译输入构造成 SeedEMU 的 AS、IX 和路由层 |
| [k8s/compileTopology.py](k8s/compileTopology.py)、[requirements.txt](requirements.txt) | 本地 Kubernetes 编译入口和 Python 依赖。SeedEMU 从当前仓库加载 |
| `output/` | 生成的 Kubernetes 清单、镜像索引、节点及基础镜像构建上下文 |

## 编译

在本目录使用 Python 3.10 或更高版本执行。编译直接读取随附的拓扑 JSON。

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python k8s/compileTopology.py
```

上一级 [large-internet.py](../large-internet.py) 是 BayWatch 的主入口，并在源路由器安装 Python。此处保留原命令及其输出位置。默认输出为 `output/k8s.yaml` 和 `output/images.yaml`。再次编译时可用 `--output output-check` 指定新目录。编译器从上一级读取 BayWatch 的配置，可用 `--config` 指定另一份同格式的文件。[config.yaml](../config.yaml)

编译入口读取以下配置字段。随附配置使用两条 VLAN trunk，每个仿真网络分配一个独立的 macvlan 子接口。

| 必填字段 | 用途 |
| --- | --- |
| `compiler.namespace`、`compiler.registryPrefix`、`compiler.imagePullPolicy` | 命名空间按配置原样使用，另外两项决定镜像地址和拉取策略 |
| `cni.cniType`、`cni.localLinkCniType`、`fabric.macvlanVlanMode` | 使用 macvlan 和 VLAN 隔离 |
| `fabric.mtu`、`fabric.vlanTrunks` | 设置 MTU，按列表顺序使用每条 trunk 的 `name`、`masterInterface` 和闭区间 `vlanStart` 至 `vlanEnd` |

## 从母拓扑复现

以下命令在单独的目录重建并核对拓扑与两个 CSV。生成器按固定种子 42 选择 50 张图，每个 Zoo 站点生成双平面的两台核心路由器。

```sh
check_dir=$(mktemp -d)
.venv/bin/python topology/build_topozoo_100.py --output-dir "$check_dir"
for file in topology.json as_inventory.csv interfaces.csv; do
    cmp "topology/$file" "$check_dir/$file" || exit 1
done
```
