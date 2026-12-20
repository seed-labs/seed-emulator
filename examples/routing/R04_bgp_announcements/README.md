# R04 BGP announcements and provider-customer policy

Each AS has one router named `r`. The arrows point from provider to customer.
Each private peering has its own IX with no route server. AS3 runs FRR by
default. Use `--transit-backend bird` to run the same topology with BIRD at AS3.

```text
AS2 (BIRD) -- IX100 --\                  /-- IX102 --> AS150 (BIRD)
                       >-- AS3 (FRR) ---<
AS4 (FRR)  -- IX101 --/                  \-- IX103 --> AS180 (ExaBGP)
```

Each router calls `addAnnouncement("172.20.<asn>.0/24")`. These prefixes
have no attached interfaces or hosts. The test inspects the BGP control plane.
AS180 acts as a stub speaker and originates its route with next hop self.

## Expected routes

| Receiver | Learned origins | Origins blocked by AS3 |
| --- | --- | --- |
| AS3 | AS2, AS4, AS150, AS180 | |
| AS150 | AS2, AS3, AS4, AS180 | |
| AS2 | AS3, AS150, AS180 | AS4 |
| AS4 | AS3, AS150, AS180 | AS2 |

BIRD and FRR attach `ASN:0:0` to local announcements. Each receiving AS
adds `ASN:1:0` for a route from a customer or `ASN:3:0` for a route from a
provider. For example, AS150 sees `2:0:0`, `3:3:0` and `150:3:0` on
`172.20.2.0/24`. AS2 sees `3:1:0` and `2:1:0` on the ExaBGP prefix.

The test also verifies AS3's BGP `LOCAL_PREF` for each prefix. AS3 assigns
40 to its own announcement, 30 to the two customer routes from AS150 and
AS180, and 10 to the two provider routes from AS2 and AS4.

## Run

Run the lifecycle test from the repository root with Docker Compose available.

```sh
python seedemu/testing/cli.py all examples/routing/R04_bgp_announcements/example.yaml
```

To inspect the routers interactively, run these commands in this directory.
The runtime test reads each router's backend from its Compose labels.

```sh
python bgp_announcements.py
docker compose -f output/docker-compose.yml up -d --build
python test_runtime.py
docker compose -f output/docker-compose.yml exec brdnode_150_r birdc 'show route table t_bgp all'
docker compose -f output/docker-compose.yml exec brdnode_3_r vtysh -c 'show bgp ipv4 unicast 172.20.180.0/24 json'
docker compose -f output/docker-compose.yml down
```

After bringing down the default topology, repeat the test using BIRD at AS3.

```sh
python bgp_announcements.py --transit-backend bird
docker compose -f output/docker-compose.yml up -d --build
python test_runtime.py
docker compose -f output/docker-compose.yml exec brdnode_3_r birdc 'show route table t_bgp all'
docker compose -f output/docker-compose.yml down
```

The test waits for all expected imports before checking the two blocked
prefixes. Both checks also require the customer routes in the same table
snapshot to rule out a missing session or failed query.
