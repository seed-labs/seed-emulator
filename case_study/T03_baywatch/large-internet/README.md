# BayWatch 大规模实验

SEED 在 100 个 AS 上部署 4,013 台转发路由器和 38 台交换点路由服务器，共 4,051 个 Pod。实验 A 和 C 共用这张底图。测量机运行作者发布的 BayWatch EM Bootstrap，探针由选定的 Pod 发出。实验 A 还运行 Diamond-Miner 作为对照。

| 目标 | 入口 | 完成后查看 |
| --- | --- | --- |
| 比较不同分流权重下的拓扑发现能力 | [实验 A](#实验-a) | [GC 与 Recall 四条曲线](results/frozen-a-20261211/A-four-curves.pdf) · [逐档统计](results/frozen-a-20261211/A-summary.csv) |
| 检验六项路由故障在固定探测源是否可见 | [实验 C](#实验-c) | [各场景结果](results/six-route-faults-20261211/README.md) · [控制面记录](results/six-route-faults-20261211/control-truth.csv) |
| 只用仓库里的数据重绘曲线、复算故障统计 | [离线复核](#离线复核) | A 的 PNG 和 PDF、C 的 8 份 CSV |

## 目录和入口

| 路径 | 作用 |
| --- | --- |
| [transit100_topozoo50/](transit100_topozoo50/README.md) | 底图输入。`buildEmulator.py` 读取 `topology/topology.json`，测量脚本从 `topology/interfaces.csv` 解析邻接和地址 |
| [large-internet.py](large-internet.py) · [config.yaml](config.yaml) | 编译入口和部署参数，生成 `k8s.yaml`、`images.yaml` 及镜像构建目录 |
| [experimentSites.py](experimentSites.py) · [tc_baywatch.py](tc_baywatch.py) | 定位 Pod 和接口，设置链路参数、专用路由表及 WCMP |
| [../code/](../code/) · `../upstream/examples/` | 本例的探针与数据库适配代码，以及本地下载的作者源码 |
| [testing/](testing/) | 可达性检查、权重生成、实验采集、统计和绘图脚本 |
| [results/](results/) | 已归档的实验结果。A 从中读取 [GC=0 固定源宿计划](results/gc0-endpoints-20261211/plan.json.gz)，新测量写入独立工作目录 |

## 复现 BayWatch EM

以下命令在 **`case_study/T03_baywatch/large-internet` 目录的同一个 Bash 会话**中执行。首次使用先准备 Python 环境。仅做[离线复核](#离线复核)时，安装 NumPy、Matplotlib 和 PyYAML 即可。

```bash
work="$HOME/seedemu-t03-baywatch"
py="$work/author-venv/bin/python"
mkdir -p "$work/results"
python3.10 -m venv "$work/author-venv"
"$py" -m pip install numpy==1.26.4 matplotlib==3.10.9 PyYAML==6.0.4
```

**重新采集 A 或 C** 还需要作者代码和完整依赖。Git 忽略 `../upstream/`。从新克隆的仓库执行下列命令会下载固定提交。已有本地副本时直接校验 EM 文件并测试导入。[作者源码](https://github.com/NASP-THU/BayWatch/tree/05dd244883386545a0c6c940a20784540567659b/examples) · [原论文](https://www.usenix.org/system/files/nsdi26-guan-zhongxu.pdf)

```bash
(
  set -euo pipefail
  revision=05dd244883386545a0c6c940a20784540567659b
  if [[ ! -e ../upstream ]]; then
    git clone --no-checkout https://github.com/NASP-THU/BayWatch.git ../upstream
    git -C ../upstream checkout --detach "$revision"
  fi
  echo '4da712c68456ef189adac5226f66ae69a5c18557fbf37a8c262d60744e2a5944  ../upstream/examples/utils/algorithm_em.py' | sha256sum -c -
  "$py" -m pip install torch==2.1.1 --index-url https://download.pytorch.org/whl/cpu
  "$py" -m pip install -r ../code/requirements-author.txt -r transit100_topozoo50/requirements.txt
  "$py" -m pip check
  "$py" -c 'import sys; sys.path.insert(0, "../code"); import authorMeasurement; print(authorMeasurement.runner.__file__)'
)
```

最后一行应指向 `upstream/examples/utils/measurement_runner.py`。若校验失败，检查现有副本是否来自上面的提交，且 `examples/` 位于 `upstream/` 的第一层。[authorMeasurement.py](../code/authorMeasurement.py) 把作者的逐轮预算转换为真实 UDP 探针，并将应答写入 ClickHouse。Diamond-Miner 使用 [requirements-author.txt](../code/requirements-author.txt) 锁定的 1.1.9 版本。

## 部署与可达性检查

测量机需有 Docker、Git、kubectl、SSH、curl 和 GNU tar。目标 K3s 集群需能容纳 4,051 个工作负载，已配置 Multus、macvlan、跨节点 VLAN 和可用镜像仓库。A 还需要通过 SSH 非交互登录各工作节点并执行 `sudo -n`，以便在 Pod 的网络命名空间内批量更新路由。测量端点需可执行 `python3`、`ip` 和 `ping`。C 使用路由器中的 BIRD 2、`birdc` 和 `tcpdump`。

### 指定集群和清单

将 `infra` 改为存放目标集群配置的目录。已有 T03 网络时把 `output` 指向部署时实际使用的编译目录，直接跳到[检查网络](#检查网络)。绘制 A 的曲线要从对应的 `k8s.yaml` 读取路由器回环地址。

```bash
infra="$HOME/k8s/examples/internet/T02_rost/large-internet"
k="$infra/kubeconfig.yaml"
cluster="$infra/configK3s.yaml"
output="$work/output"
manifest="$output/k8s.yaml"
ns=seedemu-t03-baywatch-topozoo
```

`kubeconfig.yaml` 用于访问 Kubernetes。`configK3s.yaml` 来自目标集群，A 按 `nodes[].name` 匹配 Pod 所在节点，并读取 `ip`、`ssh.user` 和 `ssh.key`。这两份文件由部署环境提供。

### 编译并启动

[config.yaml](config.yaml) 中以下字段均为 `large-internet.py` 的必填输入。按集群调整镜像仓库、MTU 和 trunk。测量脚本使用表中的固定命名空间。

| 配置项 | 随附值与用途 |
| --- | --- |
| `compiler.namespace` | `seedemu-t03-baywatch-topozoo`，工作负载所在命名空间 |
| `compiler.registryPrefix`、`compiler.imagePullPolicy` | `192.168.157.11:5057/t03-baywatch-topozoo`、`IfNotPresent`，编译镜像前缀和拉取策略 |
| `cni.cniType`、`cni.localLinkCniType` | 均为 `macvlan` |
| `fabric.macvlanVlanMode`、`fabric.mtu` | `true`、`1400`，通过 VLAN 隔离链路并设置 MTU |
| `fabric.vlanTrunks[]` | 按 `name`、`masterInterface`、`vlanStart`、`vlanEnd` 分配接口。示例在 `trunk0/ens3`、`trunk1/ens4` 上各使用 1–4094 的范围 |

编译时选用全新的输出目录。T02 与 T03 复用相同的 VLAN 时，先确认原 T02 工作负载已退出。下面两种部署方式择一执行。

```bash
"$py" large-internet.py --output "$output"
```

**已配置 macvlan 的集群**可用仓库内的 [k8sTools](../../../seedemu/k8sTools/README.md) 构建、推送镜像并部署工作负载。运行部署工具的 Python 环境须满足集群工具依赖。

```bash
python3 ../../../examples/internet/b61_k8s_compile/k8sTools.py up \
  -f "$output" -k "$k" -d "$cluster"
```

**复用论文实验的 T02 集群**时，部分 AS 的节点数超过单台工作节点的 Pod 上限。该环境使用支持 `--partition roundRobin` 的外部 `k8stools.py`。先核对其 `up --help`，镜像仓库地址应与集群设置匹配。

```bash
python3 "$infra/k8stools.py" up --help
python3 "$infra/k8stools.py" up -f "$output" -k "$k" -d "$cluster" \
  --partition roundRobin --image-registry-prefix 192.168.157.11:5057
```

### 检查网络

等待 Pod 就绪和路由收敛。[verifyReachability.py](testing/verifyReachability.py) 对五对端点分别检查双向转发表和 ICMP 回包。应看到 4,051 个就绪 Pod 和 10 个 `PASS`。若任一方向失败，先检查 `base.json` 中对应的路由与 ping 记录，恢复后重新执行本段。

```bash
(
  set -euo pipefail
  kubectl --kubeconfig "$k" -n "$ns" wait --for=condition=Ready pod --all --timeout=30m >/dev/null
  count=$(kubectl --kubeconfig "$k" -n "$ns" get pods -o name | wc -l)
  echo "$count / 4051 Pods"
  test "$count" -eq 4051
  "$py" testing/verifyReachability.py --kubeconfig "$k" --output "$work/base.json"
)
```

### 准备测量数据库

在同一 Bash 会话中定义下面两个函数，再选择[运行 A](#实验-a) 或[运行 C](#实验-c)。每个实例使用独立的本机端口，只有通过就绪检查后才开始测量。容器随实验退出而停止，逐包记录保存在工作目录。A 和 C 请串行执行，避免同时修改同一组路由器。

```bash
# $1 为实例数。调用者提供本次实验目录 out 和容器 ID 数组 dbIds。
startDatabases() {
  local count=$1 instance id address
  for ((instance=0; instance<count; instance++)); do
    id=$(docker run -d --rm -p 127.0.0.1::8123 --ulimit nofile=65536:65536 \
         --log-driver local --log-opt max-size=12m -e CLICKHOUSE_SKIP_USER_SETUP=1 clickhouse/clickhouse-server:24.8)
    dbIds+=("$id")
    address=$(docker port "$id" 8123/tcp)
    curl -fsS --retry 30 --retry-delay 1 --retry-all-errors "http://$address/ping" >/dev/null
    echo "$address" >> "$out/database-hosts.txt"
  done
}

# 只停止本次实验启动的实例。
stopDatabases() {
  if (( ${#dbIds[@]} )); then
    docker stop "${dbIds[@]}" >/dev/null
  fi
}
```

## 实验 A

[A 的固定基线](results/gc0-endpoints-20261211/README.md) 包含 1,584 对源宿。对 1,607 台可分流路由器的 4,884 个多路径路由项生成整数权重，按路由器等权平均归一化 GC。GC 从 0 到 1 按 0.1 递增。两种算法在每档各测一次，使用相同源宿和流种子。每档合并观测、去重后，路由器和无向链路的 Recall 分母分别固定为 4,013 和 7,011。

1. [planGlobalA.py](testing/planGlobalA.py) 读取固定的 GC=0 计划，写出 `plan.json.gz` 和 `gc.csv`。
2. `tc_baywatch.py global-a` 调用 [deployGlobalA.py](testing/deployGlobalA.py) 和 [globalAWorker.py](testing/globalAWorker.py)。`stage` 分发计划，`init` 在表 20319 安装等权基线，测试目的位于 `198.19.0.0/16`。可分流路由器采用 `fib_multipath_hash_policy=1`。
3. [checkGlobalEndpoints.py](testing/checkGlobalEndpoints.py) 验收全部 3,168 个方向。[runGlobalA.py](testing/runGlobalA.py) 在每档测量前切换 WCMP 权重，`trials/` 保存两种算法的逐次记录。
4. 退出测量阶段时撤销测试路由，再复查底图并运行 [plotFrozenA.py](testing/plotFrozenA.py)。论文运行使用 12 个 ClickHouse 实例和 96 个并发进程，资源有限时可同步调小 `startDatabases` 的参数和 `--parallel`。

```bash
a="$work/results/global-a-$(date +%Y%m%d-%H%M%S)"
(
  set -euo pipefail
  out="$a"
  mkdir "$out"
  reference=results/gc0-endpoints-20261211/plan.json.gz
  test -s "$manifest"
  "$py" testing/verifyReachability.py --kubeconfig "$k" --output "$out/base-reachability.json"
  kubectl --kubeconfig "$k" -n "$ns" get pods --no-headers \
    -o 'custom-columns=ASN:.metadata.labels.seedemu\.io/asn,NODE:.metadata.labels.seedemu\.io/name,HOST:.spec.nodeName,POD:.metadata.name,READY:.status.conditions[?(@.type=="Ready")].status' \
    > "$out/pods.txt"
  "$py" testing/planGlobalA.py "$out" --frozen-plan "$reference"
  "$py" tc_baywatch.py global-a "$out" "$cluster" stage
  (
    dbIds=()
    trap 'stopDatabases' EXIT
    startDatabases 12
    (
      trap '"$py" tc_baywatch.py global-a "$out" "$cluster" clean' EXIT
      "$py" tc_baywatch.py global-a "$out" "$cluster" init
      "$py" testing/checkGlobalEndpoints.py "$out" --kubeconfig "$k"
      OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1 \
        "$py" testing/runGlobalA.py "$out" --kubeconfig "$k" --cluster "$cluster" \
          --parallel 96 --repetitions 1 --pass-major
    )
  )
  "$py" tc_baywatch.py global-a "$out" "$cluster" audit
  "$py" testing/verifyReachability.py --kubeconfig "$k" --output "$out/restored.json"
  "$py" testing/plotFrozenA.py "$out" "$out/plots" \
    --manifest "$manifest" --frozen "$reference" --repetitions 1
)
```

完整运行产生 34,848 份测量记录（1,584 对 × 11 档 × 2 种算法）。`$a/plots/A-four-curves.png` 和同名 PDF 共用一组坐标，实线为路由器，虚线为链路。`A-summary.csv` 有 22 行数据，`A-trials.csv` 保存逐对结果。[论文数据与曲线](results/frozen-a-20261211/README.md)

## 实验 C

六项实验及对照均重复三次，分别比较健康、故障和恢复时的作者 EM Bootstrap 快照。每个源独立判读，同一流在同一 TTL 的应答与 UDP 业务回显分开统计。这里评估故障信号的可见性，Predictive 自动告警的检出率和时延需另行测量。

| 类别 | 两项实验 | 对照 |
| --- | --- | --- |
| 入口转发 | 活动分支撤回、分流权重误配 | 等权双分支与撤回一路，1∶1 与 9∶1，另对比相同权重的计划内调权 |
| 下游可达性 | 分支黑洞、源相关的部分可达性故障 | 健康分支与受损分支，固定源 S 与访问同一目的的固定源 V |
| BGP 控制面 | 僵尸路由、路由泄漏 | 有无可用覆盖路由，泄漏路径被选中或仅被接收 |

[双分支采集脚本](testing/runPaperRouteFaults.py) 负责入口两项和分支黑洞，自行创建 `wcmp/` 并检查前后可达性。[双入口采集脚本](testing/runBgpFaultVisibility.py) 负责源相关中断和两项 BGP 事件，使用 Heanet 内独立的实验 BIRD 实例。附加的 `--covering-route` 只复测有覆盖前缀的僵尸路由。每次双入口运行需要新目录，名称以 `bgp-faults-` 开头，后缀只含数字和连字符，采集前后分别写入 `base.json` 和 `restored.json`。

```bash
stamp=$(date +%Y%m%d-%H%M%S)
c="$work/results/six-route-faults-$stamp"
(
  set -euo pipefail
  out="$c"
  mkdir "$out"
  dbIds=()
  trap 'stopDatabases' EXIT
  startDatabases 1
  url="http://$(head -n 1 "$out/database-hosts.txt")"
  export OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=1 MKL_NUM_THREADS=1 NUMEXPR_NUM_THREADS=1

  # $1 是双入口运行目录，其余参数传给采集脚本。
  measureBgp() {
    local dir=$1
    shift
    mkdir "$dir"
    "$py" testing/verifyReachability.py --kubeconfig "$k" --output "$dir/base.json"
    "$py" testing/runBgpFaultVisibility.py "$dir" --kubeconfig "$k" \
      --database "$url" --repetitions 3 "$@"
    "$py" testing/verifyReachability.py --kubeconfig "$k" --output "$dir/restored.json"
  }

  bgp="$out/bgp-faults-$stamp-1"
  cover="$out/bgp-faults-$stamp-2"
  measureBgp "$bgp"
  "$py" testing/runPaperRouteFaults.py "$out/wcmp" \
    --kubeconfig "$k" --database "$url" --repetitions 3
  measureBgp "$cover" --covering-route

  "$py" testing/summarizePaperRouteFaults.py "$out/wcmp" "$out/summary"
  (cd "$out/wcmp" && tar -czf "$out/wcmp-evidence.tar.gz" -- *.json *.json.gz)
  "$py" testing/auditBgpFaultVisibility.py "$bgp" "$out/wcmp-evidence.tar.gz" \
    "$out/summary" --covering-run "$cover"
)
```

完整运行的 `$c/summary/measurements.csv` 应有 105 个不同的快照，双入口主实验 60 个、双分支 27 个、覆盖路由对照 18 个。`summary.csv` 给出各源的配对探针和回显统计，`route-fault-summary.csv` 给出两条分支各自的结果，`control-truth.csv` 和 `bgp-updates.csv` 用于确认真实的 BGP 事件。[六项实验结果和逐次证据](results/six-route-faults-20261211/README.md)

## 离线复核

本节只读取 Git 中的结果，在安装好绘图依赖的环境中即可执行。输出放入 `$work/results/` 下的新目录。

**A · 从逐档统计重绘。** 仓库提供 [A-summary.csv](results/frozen-a-20261211/A-summary.csv) 和完整权重计划。下面调用论文绘图函数。若要重新从逐包应答计算 Recall，需要使用实验 A 生成的 `trials/`、`plan.json.gz` 和相应的部署清单。

```bash
"$py" - "$work/results" <<'PY'
import csv
from pathlib import Path
import sys
import tempfile

sys.path.insert(0, "testing")
from plotFrozenA import draw

with Path("results/frozen-a-20261211/A-summary.csv").open() as stream:
    rows = list(csv.DictReader(stream))
for row in rows:
    for key in ("configured_gc", "node_recall", "edge_recall"):
        row[key] = float(row[key])
dest = Path(tempfile.mkdtemp(prefix="plot-a-", dir=sys.argv[1]))
draw(rows, dest, True, 1584, 1, 4013, 7011)
print(dest)
PY
```

**C · 从原始记录复算。** 解压双入口的两次采集和双分支记录，运行[分支统计](testing/summarizePaperRouteFaults.py)和[配对与控制面核对](testing/auditBgpFaultVisibility.py)。最后逐份比较 8 份 CSV，全部一致时打印结果目录。

```bash
(
  set -euo pipefail
  ref=results/six-route-faults-20261211
  replay=$(mktemp -d "$work/results/replay-c-XXXXXX")
  (cd "$ref" && sha256sum -c SHA256SUMS)
  for name in bgp covering wcmp; do
    mkdir "$replay/$name"
    tar -xzf "$ref/$name-evidence.tar.gz" -C "$replay/$name"
  done
  "$py" testing/summarizePaperRouteFaults.py "$replay/wcmp" "$replay/summary"
  "$py" testing/auditBgpFaultVisibility.py "$replay/bgp" "$ref/wcmp-evidence.tar.gz" \
    "$replay/summary" --covering-run "$replay/covering"
  for file in "$ref"/*.csv; do
    cmp "$file" "$replay/summary/${file##*/}"
  done
  echo "$replay/summary"
)
```
