# Mini-Internet 全拓扑边监测

本案例在六节点网络上统计全部六个节点之间的有向转发邻接，比较逐轮冷启动和依据历史选流。

## 全拓扑边覆盖

全拓扑测量从两台主机和四台路由器各取一个现有 IPv4 地址。每个带标记的 UDP 探针只发一包，六个节点的入接口记录同一包的逐跳轨迹。主指标包含四条主机有向接入边和八条路由器有向邻接，健康时共十二条。实际关闭入口与次支之间 ix32 的两端后，全网有效有向边减至十条。两端恢复后回到十二条。历史代表流也按全部六节点中上一轮发现的边选取。[实际设置、统计口径和结果](results/topology-edges-all-nodes/README.md)

[measureTopologyEdges.py](testing/measureTopologyEdges.py) 控制冷启动、历史选流、撤支与恢复，从节点独立读取转发表，并评分输出。[probeTopologyEdges.py](testing/probeTopologyEdges.py) 在每个节点的网络命名空间中接收实验指令，发出 UDP 探针并记录入方向。同目录运行以下命令即可单独采集或重算。实测需要已经启动的六个 Compose 容器和通过 sudo 运行 nsenter 的权限。输出目录需是新目录。

```bash
python3 testing/measureTopologyEdges.py results-new/topology-edges-all-nodes
python3 testing/measureTopologyEdges.py results/topology-edges-all-nodes --score-only
```

另有一次独立的[只按路由器边选流的对照](results/topology-edges/README.md)，可用 `--edge-scope routers` 重做。

## 部署与连通性检查

在本目录执行以下命令。编译与汇总使用 Python 3 和 PyYAML。部署使用 Linux amd64 和 Docker Compose v2，在本机创建六个 t03-baywatch 容器及六个独立内部网络，占用 198.18.30.0/24 到 198.18.35.0/24。Docker 内核须支持按指定 IPv4 字段做多路径哈希。

```sh
python3 mini-internet.py
docker compose -f output/docker-compose.yml build
docker compose -f output/docker-compose.yml up -d
python3 ../../../seedemu/testing/cli.py readiness example.yaml
python3 ../../../seedemu/testing/cli.py probe example.yaml
```

## 链路延迟与绘图

在同一目录用以下命令给入口路由器的次支出口 `ix32` 设置单向延迟、读取状态并恢复拓扑配置的 0 ms。`setPath.sh` 继续控制 ECMP 权重和撤支。

```sh
python3 tc_baywatch.py set --delay-ms 10
python3 tc_baywatch.py show
python3 tc_baywatch.py reset
```

用 Matplotlib 从随附的全拓扑汇总绘制各阶段的有向边覆盖率和每快照平均实发包数。

```sh
python3 testing/plotTopologyEdges.py results/topology-edges-all-nodes/summary.json /tmp/baywatch-mini.pdf
```
