# A22 — Traffic control on a mini Internet

A22 calls [B00's topology builder](../../internet/B00_mini_internet/mini_internet.py)
and assigns a profile to **all 29 networks** before rendering. B00 supplies
the six exchanges, route servers, five transit ASes, twelve stub ASes, eBGP
relationships, iBGP and OSPF. A22 has **58** network nodes and 92
interfaces, including B00's extra host at 10.154.0.129.

A path from New York to San Jose can encounter all three link roles.

```text
AS150 host_0 (.71) -- Cat5 -- AS150 router0
                                   |
                        IX100 New York (multi-mode)
                                   |
                               AS2 r100
                                   |
                           single-mode fiber
                                   |
                               AS2 r101
                                   |
                        IX101 San Jose (multi-mode) -- AS12 r101
                                   |
AS152 host_0 (.71) -- Cat6 -- AS152 router0
```

AS2 and AS12 both connect to IX101. AS12 supplies transit to AS152.
The diagram shows physical attachments. BGP chooses the live route.

## Profile assignments

The [example](traffic_control.py) puts locations in `SITES`, maps stub ASes
to their local exchange and category in `ACCESS`, and sets the three groups of
profiles in `build_emulator()`. The rates below are shared by all transmitting
interfaces on the indicated network. Delays are one-way.

| Medium | Where | Networks | Shared capacity per network | Delay |
| --- | --- | ---: | --- | --- |
| Cat5 | AS150, AS154, AS163 | 3 | 100 Mbit/s | 0.8 ms |
| Cat5e | AS151, AS160, AS164 | 3 | 1 Gbit/s | 0.4 ms |
| Cat6 | AS152, AS161, AS170 | 3 | 1 Gbit/s | 0.2 ms |
| Cat6a | AS153, AS162, AS171 | 3 | 10 Gbit/s | 0.1 ms |
| Multi-mode fiber | IX100–105 | 6 | 10 Gbit/s | 0.1 ms |
| Single-mode fiber | AS2, AS3, AS4 | 9 | 1 Gbit/s | 0.5 ms plus propagation |
| Single-mode fiber | AS11, AS12 | 2 | 500 Mbit/s override | 0.5 ms plus propagation |

The copper delays are illustrative access-network settings. All copper LANs
have 5% jitter and 0.05% random loss. Multi-mode exchange ports have 5%
jitter and zero loss. Both use a single root NetEm queue on each interface.

Each backbone router gets the coordinates of its exchange. Single-mode fiber
uses 200,000,000 m/s propagation speed, 2% jitter, 0.01% base loss and
0.001% additional loss per 100 km. Each directed link's delay includes
0.005 ms per kilometer. For example, AS2's New York–San Jose span has
21.059 ms of delay and 0.421 ms of jitter, while New York–Houston has
11.916 ms of delay and 0.238 ms of jitter. The interface script classifies
frames by next-hop MAC before applying the peer's NetEm settings.

## Run the automated test

Use a local Linux Docker host with Compose v2, per-network MAC support,
Bash, iproute2 with JSON support for NetEm, jq, nsenter, and kernel support
for IFB, HTB, PRIO, flower, mirred and NetEm. Use Python 3.10+ with the
project dependencies. The system Python also needs PyYAML for the host script.
Run as root or with non-interactive sudo access (`sudo -n`) for the generated
host script and the Python network namespace measurements. Use a host where
B00's container names, subnets and map ports are free.

From the repository root, run the full lifecycle with one command.

```bash
python3 -m seedemu.testing.cli all examples/basic/A22_traffic_control/example.yaml --artifact-dir ci-artifacts/a22
```

The [manifest](example.yaml) compiles the topology, builds the images and
starts the deployment. It checks three cross-AS routes and the two kinds of
container queues before invoking [test_runtime.py](test_runtime.py).
The runner removes the deployment at the end. To repeat the measurements
on an already running A22 deployment, replace `all` with `test`.

The runtime test performs the following steps.

1. Check the 58 nodes, 92 interfaces, profile labels and all 29 shared
   capacities against independent reference values.
2. Run `output/traffic_control/host_tc.sh apply`. Leave this step to the test.
   It refuses to overwrite an existing IFB with the same name.
3. Inspect every live HTB parent and its port classes. Each port has a
   guaranteed rate of capacity divided by port count and can borrow up to
   the full capacity. Check NetEm delay and loss on all 92 interfaces,
   including both directions of each single-mode link.
4. Send about 40,000 small UDP datagrams between one directly connected pair
   per network. Use a single host clock for one-way delay. The median may be
   up to 0.04 ms early or 0.5 ms late given host scheduling. For a configured
   drop probability `p` and `N` packets, allow the observed drop count to
   vary by five binomial standard deviations from `N * p`. Require zero
   drops for a lossless link and at least one when 15 or more are expected.
   Jitter is configured but is not a pass criterion.
5. Measure throughput under contention on AS154's 100 Mbit/s LAN. The
   higher-capacity networks are checked through their active HTB classes.
6. Run `host_tc.sh clean` even if a check fails. The test runner writes
   individual measurements and failures to `ci-artifacts/a22/a22-runtime-test.json`.

### Expected throughput on AS154

A, B and C are `host_0`, `host_1` and `host_new`. Each sender can borrow
unused bandwidth. In the last case A opens two flows and still receives one
sender's share. Both each sender's rate and the total must be within
4 Mbit/s of the targets below.

| Active UDP flows | A total | B total | C total |
| --- | ---: | ---: | ---: |
| A → B | 100 | 0 | 0 |
| A → B, B → C | 50 | 50 | 0 |
| A → B, B → C, C → A | 33.3 | 33.3 | 33.3 |
| Same three plus A → C | 33.3 | 33.3 | 33.3 |

## Run manually

From this directory, run the following commands.

```bash
python3 traffic_control.py --platform amd
cd output
docker compose config --quiet
docker compose build ad739b7b201eccafa592110d2bf214a7 072d7840db6a44d06e5c5fd4d7ea8a7d
docker compose up -d --build
sudo ./traffic_control/host_tc.sh apply
```

The two base-image service names above apply to AMD64. For ARM64, compile
with `--platform arm` and build the service names listed by `ls dummies`.
The topology and geographic maps use ports 8081 and 8082 by default.

- `--output DIR` selects the build directory. `--no-override` protects existing output.
- `--dumpfile mini.bin` saves the configured topology before rendering and exits.
- Compiling again replaces the output directory by default. Clean the running
  deployment with its original files before rebuilding.

### Inspect the running emulation

The build prints a table for every network. In the Compose file, each
network has a `org.seedsecuritylabs.seedemu.meta.tc.profile` label.
From `output`, compare an access LAN, an exchange and a backbone interface.

```bash
docker compose exec -T hnode_150_host_0 tc qdisc show dev net0
docker compose exec -T brdnode_2_r100 cat /ifinfo.txt
docker compose exec -T brdnode_2_r100 tc qdisc show dev ix100
docker compose exec -T brdnode_2_r100 tc filter show dev net_100_101 parent 10:
docker compose exec -T brdnode_2_r100 birdc show protocols
docker compose exec -T hnode_150_host_0 ping -c 3 10.152.0.71
```

### Change a rate and clean up

The host script reads its adjacent `networks.yaml` each time. To try a
60 Mbit/s network, set `bandwidth_bps` under `net_154_net0` to `60000000` and
run `sudo ./traffic_control/host_tc.sh apply` again. Set it to 0 to disable
that limit. Keep IFB names and port identifiers intact. Reapply after
recreating containers.

Clean the manual deployment from `output` before removing its generated
files. Restore `100000000` or recompile before running the automated test.

```bash
sudo ./traffic_control/host_tc.sh clean
docker compose down
```
