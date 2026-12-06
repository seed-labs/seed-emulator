# Multi-Modal City-AS Network

[中文版](README_cn.md)

This example builds a national-scale, multi-modal network on top of the SEED
Emulator. Forty cities are modeled as forty autonomous systems connected by a
BGP underlay. On top of that underlay, every city runs a modal gateway that
carries business traffic over five transport modalities — **IPv4, IPv6,
geoip, MPLS and SCION** — and can switch between them hop by hop. An
elastic-routing controller observes the health of every transport leg and
updates gateway routes and path redundancy at run time.

The example is intended as a platform for experimenting with heterogeneous
networks: how traffic crosses between different network architectures, how
routing reacts when a modality fails, and how multi-path redundancy trades
resources for reliability.

## Architecture

```
            city A                                        city B
 ┌───────────────────────────┐                ┌───────────────────────────┐
 │ business host (IPv4/IPv6) │                │ business host (IPv4/IPv6) │
 │            │              │                │             ▲             │
 │      modal gateway ───────┼── IPv4 / IPv6 ─┼──▶ modal gateway          │
 │   (TUN + MSH + agent)     │   geoip       │  (TUN + MSH + agent)      │
 │                           │   MPLS / SCION │                           │
 │ border / internal routers │◀── BGP/OSPF ──▶│ border / internal routers │
 └───────────────────────────┘                └───────────────────────────┘
                     ▲ probes / telemetry / routes ▲
                     └──────── elastic-routing controller ─────────┘
```

| Layer | Description |
|---|---|
| Underlay | One AS per city, two internal networks and two routers per AS, eBGP between cities and iBGP/OSPF inside each AS. Node names follow the city name and role. |
| Gateways | `ModalGatewayService` is a standard SEED Service/Server. Logical gateways are placed on nodes through `Binding`, and addresses and peers are resolved at configuration time. |
| Data plane | Business IPv4/IPv6 packets enter a dual-stack TUN interface, are wrapped in a 16-byte Modal Shim Header (MSH) carrying source/destination EIDs, and are forwarded over the leg chosen by the gateway's route table. |
| Modalities | IPv4 UDP and IPv6 UDP legs, geoip (UDP with a geographic coordinate header), MPLS (single-label Ethernet frames over AF_PACKET), and SCION (real SCION v0.12 user-space stack). |
| Observation | Every leg is probed independently. Gateways expose health, telemetry, probe state (`unknown`/`up`/`down`) and RTT through a management API. |
| Control | A destination-tree controller (BFS or NSGA-II policies) and a path-level redundancy controller (GROW/SHRINK with packet replication and de-duplication). |
| Visualization | Optional SEED Internet Map bundle with a 2D topology view, a geographic view and a traffic observer. |

## Topology

The default deployment uses the national profile:

| Item | Count |
|---|---|
| Cities / ASes | 40 |
| Underlay inter-city links | 55 |
| Base nodes | 160 |
| Business hosts | 40 (one dual-stack host per city) |
| Transport legs | 130 — IPv4 55, geoip 55, IPv6 5, MPLS 5, SCION 10 |

IPv4 and geoip legs follow every underlay link. IPv6 and MPLS legs use
dedicated Ethernet adjacencies between selected neighboring cities, and SCION
legs connect selected cities through the SCION control and data plane. A full
deployment runs about 244 containers, including the map services.

## Requirements

- Linux with Docker Engine and Docker Compose v2. The host must provide
  `/dev/net/tun`; containers use `NET_ADMIN` and raw sockets.
- Python 3.10 or later (tested with 3.12).
- A SEED Emulator source checkout. The lifecycle commands use
  `seedemu.testing`, which is shipped with the source tree.
- Python packages for this example:

  ```sh
  pip install -r requirements-example.txt
  pip install -r requirements-validation.txt   # optional: NSGA-II and schema validation
  ```

- SEED base images: `handsonsecurity/seedemu-base:2.0` and
  `handsonsecurity/seedemu-router:2.0`.
- SCION tools (see below).
- Map images (needed because the default deployment includes the map bundle):

  ```sh
  docker pull handsonsecurity/seedemu-emulator-service:1.0
  docker pull handsonsecurity/seedemu-internet-toplogy:1.0
  docker pull handsonsecurity/seedemu-internet-map-geographic:1.0
  docker pull handsonsecurity/seedemu-traffic-observer-service:1.0
  ```

- A machine with enough memory and CPU for roughly 244 containers.

### SCION tools

The SCION legs need two inputs that are passed on the command line.

1. **A SCION v0.12 binary directory** containing `router`, `control`, `daemon`,
   `dispatcher`, `scion` and `scion-pki`. Download the `v0.12.0` release
   archive for your platform from
   <https://github.com/scionproto/scion/releases> and extract it into one
   directory, or build the same binaries from source.
2. **A `scion-netcat` executable** from scion-apps 3.4.2. It is published as
   the `scion-apps-netcat` package in the SCIONLab Debian repository, and can be
   extracted without installing its dependencies:

   ```sh
   echo "deb [trusted=yes] https://packages.netsec.inf.ethz.ch/debian all main" \
     | sudo tee /etc/apt/sources.list.d/scionlab.list
   sudo apt-get update
   apt-get download scion-apps-netcat
   dpkg-deb -x scion-apps-netcat_*.deb scion-apps
   # executable: scion-apps/usr/bin/scion-netcat
   ```

The binaries are copied into the node images during the build, so the
generated Compose project does not depend on host paths at run time.

## Quick start

Run all commands from this directory. Replace the placeholders with your own
paths.

```sh
python3 run_example.py all \
  --seed-root /path/to/seed-emulator \
  --scion-binaries /path/to/scion-v0.12 \
  --scion-netcat /path/to/scion-netcat \
  --project seed-multimodal \
  --artifact-dir reports/run-1
```

`all` runs the complete lifecycle: clean, compile, build, start, readiness
checks, probes, tests, and finally shuts the deployment down. Reports for each
stage are written to the artifact directory.

## Step-by-step lifecycle

To keep the network running for exploration, run the stages separately. Every
stage accepts the same options as above.

```sh
OPTS="--seed-root /path/to/seed-emulator \
      --scion-binaries /path/to/scion-v0.12 \
      --scion-netcat /path/to/scion-netcat \
      --project seed-multimodal --artifact-dir reports/run-1"

python3 run_example.py compile $OPTS   # generate output-national-platform/
python3 run_example.py build   $OPTS   # build images
python3 run_example.py up      $OPTS   # start containers and wait for readiness
python3 run_example.py probe   $OPTS   # check the gateway management API
python3 run_example.py test    $OPTS   # unit tests and full40 runtime tests
python3 run_example.py down    $OPTS   # stop and remove this project's containers
```

The generated files are placed in `output-national-platform/`. The most useful
ones are `docker-compose.yml` and `resolved_topology.json`, which records every
gateway, leg, address and EID of the deployment.

### Visualization

With the network running, open:

| Service | URL |
|---|---|
| 2D topology | <http://localhost:18182/> |
| Geographic map | <http://localhost:18183/pro/map> |
| Traffic observer API | <http://localhost:18181/> |

### Interacting with the network

Each gateway serves a management API on port 50051 of its gateway address
(for example `10.1.1.10` in Beijing):

| Endpoint | Method | Content |
|---|---|---|
| `/health` | GET | gateway status |
| `/telemetry` | GET | per-modality packet counters |
| `/probes` | GET | state and RTT of every leg |
| `/routes` | GET/POST | read or replace the route table |
| `/redundancy` | GET/POST | read or replace redundancy policies |

```sh
docker compose -p seed-multimodal -f output-national-platform/docker-compose.yml \
  exec hnode_4200000001_beijing-gateway curl -s http://10.1.1.10:50051/probes
```

Business hosts use the addresses listed in `data/national_transport_plan.json`
(for example Beijing `198.19.0.1` / `fd00:198:19::1`). Ordinary tools such as
`ping`, `curl` or `iperf` can be run between business hosts, and the traffic
is carried by the modal gateways.

## Elastic-routing controller

The controllers run on the host and talk to the gateways through
`resolved_topology.json`.

Destination-tree routing:

```sh
# BFS over legs that probes report as up
python3 controller/resilient.py \
  --topology output-national-platform/resolved_topology.json \
  --report reports/controller.jsonl --poll 2

# NSGA-II candidate analysis, or NSGA-II routes applied as a compatible tree
python3 controller/resilient.py \
  --topology output-national-platform/resolved_topology.json \
  --policy nsgaii-compatible-tree --metrics metrics.json --seed 7 \
  --report reports/optimized.jsonl --once
```

| Policy | Behavior |
|---|---|
| `bfs` | Builds a shortest-hop tree towards every destination using legs reported as up, then installs and reads back the route table of every gateway. |
| `nsgaii-shadow` | Runs NSGA-II over per-leg metrics (delay, capacity, jitter, ...) and reports candidate paths without installing them. |
| `nsgaii-compatible-tree` | Installs NSGA-II paths that fit into a consistent destination tree, falling back to BFS where needed. |

Path-level redundancy:

```sh
python3 controller/redundancy.py \
  --topology output-national-platform/resolved_topology.json \
  --profile demand.json --report reports/redundancy.jsonl --poll 2
```

The demand profile names a source and destination gateway, the required
reliability, the minimum and maximum number of paths (1–4) and per-leg
reliability values. The controller **grows** the path set when the estimated
reliability is below the requirement and **shrinks** it after five consecutive
evaluations show that a weaker path is no longer needed. The source gateway
replicates each packet onto every selected path, relays follow the explicit
source route, and the destination gateway de-duplicates copies before
delivery. Failed paths are repaired using legs that probes report as up.

## Tests

| File | Scope | Needs a running network |
|---|---|---|
| `test_unit.py` | Topology and transport-plan validation, modality/adjacency contract, BFS route construction and failover, redundancy policy validation | No |
| `test_runtime.py` | Five-modality carrier traffic, cross-modal paths and dual-stack applications on the full40 deployment | Yes |
| `test_resilience.py` | Leg failure and recovery with the redundancy controller; brings an interface down and changes a policy, then restores both | Yes |

```sh
python3 test_unit.py

python3 test_runtime.py --compose output-national-platform/docker-compose.yml \
  --project seed-multimodal --report reports/runtime.json
```

`run_example.py test` runs `test_unit.py` and `test_runtime.py`. The
fault-injection test is run explicitly against a deployment that is already up:

```sh
python3 run_example.py test --faults $OPTS
```

## Data

The topology lives in `data/`:

| File | Content |
|---|---|
| `national_topology.json` | Cities, underlay links, modal connections and endpoints |
| `national_topology.schema.json` | Schema for the topology file |
| `national_transport_plan.json` | Business nodes and the 130 transport legs of the national deployment |
| `profiles/national.json`, `profiles/ci.json` | Profile selection: the 40-city national topology and a 5-city subset (Beijing, Guangzhou, Shanghai, Shenyang, Shenzhen) |

`national_topology.json` has the top-level keys `schema_version`,
`dataset_id`, `cities`, `underlay_links`, `modal_connections` and `endpoints`:

| Record | Fields |
|---|---|
| city | `id`, `name`, `location.lat`, `location.lon`, `asn` |
| underlay link | `id`, `from_city`, `to_city`, `bidirectional`, `distance_km`, `configured_delay_ms`, `bandwidth_mbps`, `ports.from`, `ports.to` |
| modal connection | `id`, `from_city`, `to_city`, `modality`, `bidirectional` |
| endpoint | `id`, `city`, `eid`, `ip`, `mask` |

`national_transport_plan.json` contains:

| Record | Fields |
|---|---|
| node | `city`, `business_ipv4`, `business_ipv6`, `host`, `gateway`, `eid` |
| transport leg | `id`, `underlay_edge`, `from_city`, `to_city`, `modality`, `adjacency.kind` (routed IPv4 or a dedicated Ethernet segment) |

The loader (`topology_data.py`) validates field types and ranges, uniqueness of
IDs, ASNs and EIDs, city references, duplicate links and graph connectivity:

```sh
python3 topology_data.py --profile national
```

## Generating the emulation directly

`multimodal.py` is the scenario script used by the lifecycle. It can also be
called directly:

```sh
python3 multimodal.py --profile national --gateway-runtime \
  --national-transport-plan data/national_transport_plan.json \
  --scion-binaries /path/to/scion-v0.12 --scion-netcat /path/to/scion-netcat \
  --internet-map --map-offline --map-ports 18181 18182 18183 \
  --seed-root /path/to/seed-emulator --output output-national-platform
```

| Option | Purpose |
|---|---|
| `--profile national\|ci` | Select the 40-city topology or the 5-city subset |
| `--gateway-runtime` | Deploy modal gateways and business routing |
| `--national-transport-plan FILE` | Deploy the five-modality transport plan |
| `--scion-binaries DIR`, `--scion-netcat FILE` | SCION tools for SCION legs |
| `--internet-map` | Add the map and traffic observer bundle |
| `--map-offline` | Use preloaded map images instead of installing packages |
| `--map-ports A B C` | Ports for observer, 2D topology and geographic map |
| `--offline-build` | Build node images from preloaded images without package downloads |
| `--output DIR` | Output directory |

The static geoip-only national deployment is available as
`example-baseline.yaml` and is selected with `python3 run_example.py all --baseline`.

## Directory layout

```
multimodal-city-as/
├── run_example.py             lifecycle wrapper
├── example.yaml               national five-modality manifest
├── example-baseline.yaml      national geoip-only manifest
├── multimodal.py              scenario script
├── topology_data.py           topology loader and validator
├── transport_plan.py          transport plan loader and validator
├── national_deployment.py     five-modality national deployment
├── offline_build.py           offline image build support
├── visualization.py           map bundle integration
├── map_geography.cjs          geographic map preload script
├── dataplane/                 gateway Service and runtime agent, SCION stack
├── controller/                BFS, NSGA-II and redundancy controllers
├── data/                      topology, schema, transport plan and profiles
└── test_unit.py, test_runtime.py, test_resilience.py
```

## Notes

- MSH and geoip are protocols defined by this example. geoip is a UDP
  transport with a geographic coordinate header. The MPLS modality forwards MSH
  payloads in single-label Ethernet frames between adjacent gateways.
- The gateway TUN MTU is 1400 bytes and the underlay MTU is 2560 bytes.
- The management API is meant for the isolated emulation network and does not
  use authentication.
- Container names and subnets are fixed per city, so only one deployment of
  this example can run on a host at a time.
- `test_runtime.py` and `test_resilience.py` temporarily change routes or
  interfaces and restore them when they finish. Run them against a dedicated
  project.
