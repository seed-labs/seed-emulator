# A64: Generating transit AS topologies from IX weights and locations

This example uses the eBGP peering relationships from B00 and generates the internal topology of five transit autonomous systems (AS2, AS3, AS4, AS11, and AS12). For each transit AS, the example specifies which Internet exchange (IX) each edge router joins and where the router is located. Before the first call to `render()`, the AS reads the IX weights from the `Base` layer and generates the routers and links for its points of presence (PoPs). [Example script](./mini_internet.py)

## IX weights and PoP roles

| IX | City | Weight | Connected transit ASes |
| --- | --- | ---: | --- |
| IX100 | Chengdu | 12 | AS2, AS3, AS4 |
| IX101 | Beijing | 5 | AS2, AS12 |
| IX102 | Xi'an | 1 | AS2, AS4, AS11 |
| IX103 | Guangzhou | 1 | AS3 |
| IX104 | Shanghai | 1 | AS3, AS4, AS12 |
| IX105 | Hangzhou | 1 | AS2, AS3, AS11 |

`IX_WEIGHTS` sets the weight of each exchange in this example. The weight is a nonnegative integer and defaults to 1. For example, `exchange.setWeight(12)` sets the weight of the Chengdu exchange, and `exchange.getWeight()` reads it back. All ASes connected to an IX see the same weight. Each AS compares the weights of its own PoPs to assign their roles.

In AS2, the PoPs in Chengdu, Beijing, Xi'an, and Hangzhou have weights of 12, 5, 1, and 1. The first drop by a factor of two or more occurs between 12 and 5, so Chengdu is the only core PoP. AS2's edge router in Hangzhou peers only with the route server. The Hangzhou PoP still has a weight of 1 from IX105. In AS11, Xi'an and Hangzhou both have weight 1, so both are core PoPs.

## How the AS generates its topology

`Makers.makeTransitAsWithLocation()` creates an edge router at each IX used by a transit AS. For example, the router in Chengdu joins the peering LAN with `router.joinNetwork("ix100")` and records its location with `router.setGeo(lat, lon, city)`. Once the IX attachments, coordinates, and weights are in place, the AS can generate its physical topology and select route reflectors (RRs). [Makers implementation](../../../seedemu/utilities/Makers.py)

```python
from seedemu.utilities import DS3Topology

transit = base.getAutonomousSystem(2)
transit.generateNetworkTopology(model=DS3Topology(), plane_num=2, topologySeed=42)
plan = transit.getTopologyplan()
transit.generateRRTopology()
```

1. `generateNetworkTopology()` calls `_collect_snapshot()`, which uses `_getEdgeRouters()` to match each router's declared network attachments to the IX peering LANs in `Base`. If an AS-local network has the same name as an IX LAN, the local network takes precedence, as it does during node configuration.
2. `_collect_snapshot()` records each edge router's coordinates, IX IDs, and IX weights. It also collects known locations of existing internal routers so the model can estimate the cost of opening an aggregation site.
3. `NetworkTopology.generate()` groups edge routers at the same coordinates into one PoP. A PoP's `pop_weight` is the sum of its IX weights, counting each distinct IX once. The model decides which PoPs to connect, then assigns core routers and physical links to each plane.
4. `_apply_plan()` adds the generated routers and links to the AS. Existing internal links stay in place and do not influence which PoPs the model connects. By default, the AS allocates a subnet for each new link. To allocate the link subnets from a specific IPv4 pool, pass an argument such as `internal_pool="10.64.0.0/16"`. Each link receives a `/24`.
5. `getTopologyplan()` returns the plan saved by `generateNetworkTopology()`, or `None` before generation. Each entry in `plan["pops"]` records the site's `ix_weights`, `pop_weight`, `role`, `aggregation` flag, and list of `cores`. The two weights at the core/local boundary are in `plan["core_weight_cut"]`, which is `None` when there is no cutoff. Call `generateRRTopology()` separately to configure iBGP. [AS implementation](../../../seedemu/core/AutonomousSystem.py) · [Topology model](../../../seedemu/utilities/NetworkTopology.py)

## Inter-PoP links and the dual-plane design

1. **Classify core and local PoPs.** Sort the distinct PoP weights in descending order. Find the first pair of consecutive weights that satisfies `upper >= 2 * lower`. PoPs with a weight of at least `upper` are core PoPs. The remaining PoPs are local. If no pair meets the condition, all PoPs are core.
2. **Select aggregation sites.** With three or more PoPs, DS3 chooses aggregation sites from all PoPs. Both core and local PoPs are eligible. The model uses the haversine formula to compute great-circle distances with a mean Earth radius of 6,371.0088 km. For each distinct known router location in the AS, it finds the distance to the nearest other location. The cost of opening an aggregation site is twice the median of those nearest-neighbor distances, with the same cost for every candidate. [DS3 paper](https://doi.org/10.1109/TPAMI.2015.2511748)
3. **Connect the core PoPs.** With three or more core PoPs, omitting `topologySeed` produces a ring built by visiting the nearest unvisited core PoP at each step. Two core PoPs connect directly. A single core PoP needs no inter-core link. With an integer seed, the model samples each pair independently using the Waxman probability `beta * exp(-d / (alpha * L))`, where `d` is the distance between the pair and `L` is the largest distance between any two core PoPs. The defaults are `alpha=0.5` and `beta=0.8`. If the sampled graph is disconnected, the model adds the shortest links between components until it is connected. The same ASN, inputs, and seed reproduce the same core links. To see the effect of the seed in AS2, set all four of its IX weights to 1 so that all four PoPs are core.
4. **Connect local and aggregation PoPs.** Each local PoP connects to its nearest aggregation site. If the local PoP itself serves as an aggregation site, that connection stays within the PoP. Each aggregation site connects to two distinct core PoPs at other sites when available, or to the available core PoPs if there are fewer than two. An AS with only two PoPs connects them directly.
5. **Expand each link across planes.** `plane_num` sets the number of core routers at every PoP, including local PoPs. In the default two-plane design, each edge router connects to both on-site core routers, and the two core routers connect directly to each other. Each inter-PoP link becomes one physical link per plane between the corresponding core routers. For example, the PoP at IX100 has edge router `r100` and core routers `e100c1` and `e100c2`.

## Import a TopoHub graph

Install the optional dependency from the SEED repository root with
`python -m pip install -e '.[topohub]'`. From the A64 example directory, run
either command to compile AS2 using an imported graph. The other four transit
ASes use DS3. The first command uses the published AS4134 topology. The second
chooses a 20-PoP graph and maps IX sites at random.

```bash
python mini_internet.py --as2-topohub caida/2024-08/4134 --output output-as4134
python mini_internet.py --as2-topohub 20 --map-algorithm random --topology-seed 42 --output output-20
```

To place AS2's four IX sites in the matching AS4134 cities, pass a dictionary
of IX IDs to source node IDs when creating the model.

```python
from seedemu.utilities import TopoHubTopology

transit = base.getAutonomousSystem(2)
ix_to_node = {
    100: 1113,   # Chengdu
    101: 66797,  # Beijing
    102: 8532,   # Xi'an
    105: 2425,   # Hangzhou
}
model = TopoHubTopology(dataset="caida/2024-08/4134", mapAlgorithm=ix_to_node)
transit.generateNetworkTopology(model=model, plane_num=2, internal_pool="10.64.0.0/14")
plan = transit.getTopologyplan()
print(plan["dataset"], plan["edge_to_pop"])
transit.generateRRTopology()
```

The A64 command accepts the same mapping as an inline JSON object.

```bash
python mini_internet.py --as2-topohub caida/2024-08/4134 \
  --map-algorithm '{"100":1113,"101":66797,"102":8532,"105":2425}' --output output-as4134-cities
```

Use one entry for every IX attached to the target AS. Each value must be a node
ID in the selected dataset. IXes at the same site must point to the same node,
and distinct sites must point to distinct nodes. For a fixed dataset, changing
the seed preserves the explicit mapping.

For an exact total number of PoPs, use `TopoHubTopology(external_pop_num=20, seed=42)`.
The model selects a complete CAIDA or Topology Zoo graph of that size. If no graph
matches, the error lists nearby sizes. With an explicit dataset, omit
`external_pop_num` or set it to zero. Explicit keys can also name a geographic
SNDlib or backbone graph. Every vertex in an imported backbone graph becomes a
simulated site, including submarine cable waypoints. Gabriel and pixel-based
SNDlib graphs use planar coordinates.

Omitting `mapAlgorithm` or passing `None` selects `"degree"`. The model matches
the highest-weight IX site to the highest-degree source node, then continues in
descending order. The seed breaks ties. Set `mapAlgorithm="random"` to sample
distinct PoPs uniformly. A call-level `topologySeed` overrides the model seed.
The plan records each original node's ID, name and `source_pos` (longitude,
latitude). A mapped site uses the existing IX-facing routers' location. Each
remaining site uses its source coordinates and contains only core routers.

AS4134 has 125 nodes and 300 adjacencies. With AS2's four edge routers, two planes
create 250 core routers and 733 link subnets. These include 125 within sites, 600
between sites and 8 connecting edges to cores. Reserve a non-overlapping IPv4 pool
with enough `/24` subnets. The example's `/14` provides 1,023 after the allocator skips the
first subnet. [TopoHub dataset](https://github.com/piotrjurkiewicz/topohub/blob/7a6cc7f6bdddad87ea3e63c4d73dcb3ca14f98cb/data/caida/2024-08/4134.json)

## Route reflectors

`generateRRTopology(rr_num=None)` honors an existing manual iBGP configuration. When the AS has a generated physical plan, the default is a full iBGP mesh for one PoP and two RRs for two or more PoPs. Pass `rr_num=0` to select a full mesh, or a positive integer to request that many RRs.

The AS selects RRs from the on-site core routers. It gives priority to aggregation sites and spreads the RRs across sites and planes where possible. In AS2, Xi'an is the only aggregation site, so its two core routers, `e102c1` and `e102c2`, serve as RRs. In AS3, both Hangzhou and Chengdu are aggregation sites, so each hosts one RR. If the aggregation sites have too few eligible core routers, the AS also considers core routers at other sites. With two RRs, every other iBGP participant peers with both as a client. The two RRs establish an ordinary iBGP session with each other.

For a manually built AS without a generated physical plan, `transit.generateRRTopology(rr_num=2)` selects two distinct routers at random from the iBGP participants. Routers with iBGP disabled are ineligible, and the selection must leave at least one participant to serve as a client. Omitting `rr_num` or passing `0` selects a full mesh.

## Run and inspect the example

Run these commands from the example directory in a Python 3.10+ environment with SEED Emulator installed. The generated Docker Compose project includes InternetMap.

```bash
python -m pip install -r requirements.txt
python mini_internet.py
python -m seedemu.testing.cli build example.yaml
docker compose -f output-mini-internet/docker-compose.yml up -d
docker compose -f output-mini-internet/docker-compose.yml exec -T brdnode_2_r100 birdc show protocols
```

The probes for this example check BGP sessions, reachability between ASes, and both InternetMap views. The manual test script targets the older AS64 scenario and requires that scenario's exported `topology.json`. [Runtime probes](./example.yaml) · [Legacy AS64 test script](./test_runtime.py)

Open the topology view on port 8082 or the geographic view on port 8083. The Docker compiler supplies the traffic observer, `traffic_observer.system.seed`, through `SystemBundle`. Its control port is 19090. Each IX peering LAN has `geo.lat` and `geo.lon` labels. IX100 uses the `fiber` medium and IX101 uses `copper`. [Topology view](http://127.0.0.1:8082/pro/map) · [Geographic view](http://127.0.0.1:8083/pro/map/3d)

To inspect AS2's PoP roles and aggregation sites directly in Python, run the following from the example directory.

```python
from mini_internet import build_emulator

transit = build_emulator().getLayer("Base").getAutonomousSystem(2)
for site in transit.getTopologyplan()["pops"].values():
    print(site["label"], site["pop_weight"], site["role"], site["aggregation"])
```

Run `python mini_internet.py --help` for options including `--planes`, `--topology-seed`, `--rr-num`, and `--output`. To stop the example, run the following in the same directory.

```bash
docker compose -f output-mini-internet/docker-compose.yml down
```
