# 实验 A · 全拓扑平均 GC 与多路径发现 Recall

本方案在同一张 100-AS 仿真拓扑上比较原作者 BayWatch EM（Bootstrap）和 Diamond-Miner。每个方法输出节点 Recall、边 Recall 和实际发包数。旧数据只对四个目的做了正式测量。[完整节点和邻接清单](../results/topology-coverage/README.md)

本轮 GC 扫描采用已在 GC=0 完成覆盖实测的 1,584 对固定源宿。原先按路径长度抽取的 32 对属于首轮实验。[选点依据、TTL 上限与逐对清单](../results/gc0-endpoints-20261211/README.md)

## 固定计分图和分流位置

主图使用底图中 4,013 台转发路由器和 7,011 对已配置的无向路由邻接。38 台 IX 路由服务器列入工作负载清单。未来实验的测试前缀沿已有路由邻接转发。上一次四个测试目的另外经过的 17 对共用 IX 的路由器已在旧记录中标明。

启动仿真并验收可达性后，固定一组实验目的前缀。对每个前缀，在底图的实际邻接上构造符合路由策略的无环转发图。遍历全部 4,013 台转发路由器，为有多个合法下一跳的路由配置 WCMP，并记录其基线下一跳集合。只有一个合法下一跳时，流量自然全部走该下一跳，直接沿用这条路由。全部转发节点仍计入节点 Recall。路由清单和基线下一跳集合在 11 档中固定。

本轮直接复用冻结清单中的源、目的、IP 地址及合法去程和回程。清单涉及 100 个 AS，GC=0 且 TTL 为 2–32 时理论可见 4,013 台路由器和 6,930 条边。全网平均配置 GC 直接用整型权重清单计算。结果表同时给出每档的理论可见节点和边数。

## 随机生成十一档拓扑配置

每个目标平均 GC 对应一套带种子的全网随机 WCMP 权重。主图横轴为**全拓扑分流节点的平均配置 GC**，目标为 0.0、0.1、…、1.0。中间档允许节点间存在差异，例如三台双分支路由器可分别使用 60∶40、75∶25 和 90∶10，节点归一化 GC 分别为 0.2、0.5 和 0.8，均值为 0.5。

1. 在每个基线分流位置随机生成一组内核支持的整数权重。每个下一跳的配置概率为其权重除以权重之和。以这些概率计算归一化 GC，有限分支数修正为标准 GC 乘以 `k/(k−1)`，其中 k 为基线下一跳数。
2. 一个路由器有多个可分流的测试前缀时，先对这些前缀的 GC 求均值，再对全体基线分流节点等权平均。根据与目标的差额调整部分节点的整数权重，保存种子、最终权重、目标平均 GC 和计算得到的平均配置 GC。绘图使用最终配置值。
3. GC=0 时，各分流位置的下一跳等权。GC=1 时，各位置随机保留一个正权重下一跳，未启用的基线下一跳以零权重计入计算。基线就只有一个下一跳的路由无需调权。结果表另存全体转发节点的平均值。将无可配置分流的节点按 0 计入时，`全节点平均 GC = 分流节点平均配置 GC × 分流节点数 / 4,013`。
4. 每档下发生成的路由配置后，直接运行两种算法。权重核验为可选抽查，仅在需要确认转发行为时，从少数不同分支数的节点抽样比较观测比例与配置概率。各次流抽样重复共享当档的权重配置。

## 正式测量与输出

1. 两种算法共用抽样后固定的源宿、随机生成的整网权重及配对流种子，按各自原始测量循环决定探针预算和停止条件。使用独立的重复流样本，在不同 GC 档配对同一批种子。若执行了抽查，其流量单独统计。
2. 扩展现有 SEED 传输适配，使其接受完整测试端点清单并导出所有实际探测 TTL 的节点及相邻边。按接口和测试地址归并到路由器。每条计分边要求同一源宿、同一五元组在相邻 TTL 上有应答。缺答时不跨跳连边。论文和发布实现采用的 TTL 范围、源宿选择及接口到路由器归并方式都在报告里说明。
3. 对每个 GC 档和每次重复先合并全部源宿的观测、去重，再除以固定的 4,013 台路由器或 7,011 条边。补充图固定使用 GC=0 配置下同一批源宿在探测 TTL 范围内的真值并集，零权重或未被探测到的基线分支继续计入分母。每档仍可承载探测流的节点和边另作诊断。另列默认最大 TTL 之外的路径、选路或端点覆盖不到的边、可经过但未被发现的边。
4. 给出 11 档节点和边的 Recall 曲线、重复测量区间、成本，以及按节点和边可查的结果清单。区间反映这张拓扑上的重复抽样。用不同拓扑得出的分布需要单独实验。

## 在 T02 集群复跑

从 `large-internet` 目录运行。这里的 `k` 指向目标集群的 kubeconfig，`cluster` 指向对应的 configK3s.yaml，`manifest` 是部署时使用的 k8s.yaml。使用本例 README 的作者测量 Python 环境和已收敛的 T03 网络。工作目录名只使用字母、数字及连字符。下面的 shell 退出时会撤除测试路由并关闭这次建立的数据库。

```bash
set -euo pipefail
py=/data/lxl/seedemu-t03-baywatch/author-venv/bin/python
k=/home/lxl/k8s/examples/internet/T02_rost/large-internet/kubeconfig.yaml
cluster=/home/lxl/k8s/examples/internet/T02_rost/large-internet/configK3s.yaml
manifest=/data/lxl/seedemu-t03-baywatch/output/k8s.yaml
reference=results/gc0-endpoints-20261211/plan.json.gz
out=/data/lxl/seedemu-t03-baywatch/results/global-a-$(date +%Y%m%d-%H%M%S)
mkdir "$out"
kubectl --kubeconfig "$k" -n seedemu-t03-baywatch-topozoo get pods \
  -o 'custom-columns=ASN:.metadata.labels.seedemu\.io/asn,NODE:.metadata.labels.seedemu\.io/name,HOST:.spec.nodeName,POD:.metadata.name,READY:.status.conditions[?(@.type=="Ready")].status' \
  --no-headers > "$out/pods.txt"
"$py" testing/verifyReachability.py --kubeconfig "$k" --output "$out/base-reachability.json"
"$py" testing/planGlobalA.py "$out" --frozen-plan "$reference"
"$py" tc_baywatch.py global-a "$out" "$cluster" stage
dbs=()
cleanup() {
  "$py" tc_baywatch.py global-a "$out" "$cluster" clean
  if (( ${#dbs[@]} )); then docker stop "${dbs[@]}"; fi
}
trap cleanup EXIT
"$py" tc_baywatch.py global-a "$out" "$cluster" init
"$py" testing/checkGlobalEndpoints.py "$out" --kubeconfig "$k"
echo '<clickhouse><logger><level>warning</level><size>32M</size><count>2</count></logger></clickhouse>' > "$out/clickhouse-log.xml"
for instance in {1..12}; do
  mkdir -p "$out/db/$instance"
  db=$(docker run -d --rm --cpus 8 --memory 8g --ulimit nofile=65536:65536 \
       -v "$out/db/$instance:/var/lib/clickhouse" \
       -v "$out/clickhouse-log.xml:/etc/clickhouse-server/config.d/frozen-a-log.xml:ro" \
       --log-driver local --log-opt max-size=12m \
       -p 127.0.0.1::8123 -e CLICKHOUSE_SKIP_USER_SETUP=1 clickhouse/clickhouse-server:24.8)
  dbs+=("$db")
  address=$(docker port "$db" 8123/tcp)
  until curl -fsS "http://$address/ping" >/dev/null; do sleep 1; done
  echo "$address" >> "$out/database-hosts.txt"
done
OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 \
  "$py" testing/runGlobalA.py "$out" --kubeconfig "$k" --cluster "$cluster" --parallel 96 --repetitions 1 --pass-major
cleanup
trap - EXIT
"$py" tc_baywatch.py global-a "$out" "$cluster" audit
"$py" testing/plotFrozenA.py "$out" "$out/plots" --manifest "$manifest" --frozen "$reference" --repetitions 1
```

`plan.json.gz` 保存 1,584 对源宿、冻结计划的 SHA-256、合法下一跳、随机选中的主下一跳和 11 档局部权重参数。`weightVector()` 将每档参数解码为下发的整数权重。测试使用独立策略路由表 20319 和地址范围 `198.19.0.0/16`。逐包归档中的 `plan`、`responses`、`decisions` 和 `edges` 可用于核对原始调度、收包、EM 决策和数据库链路。

本轮依次执行 11 档，每档进行一次配对测量。同一档的两种算法都完成全部源宿后才计算各自的全图并集。带 `--follow` 启动绘图脚本可在采集期间更新阶段图。最终的 `A-four-curves.png` 与矢量 PDF 共用一组坐标，颜色区分算法，圆点实线表示节点，方点虚线表示边。`A-summary.csv` 给出各档的实际发现数与 Recall，`A-trials.csv` 给出每对源宿的测量记录。
