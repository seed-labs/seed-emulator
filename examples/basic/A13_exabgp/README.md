# A13 ExaBGP routing backend

AS180 is a stub AS. Its ExaBGP router at `10.100.0.180` announces
`198.51.100.0/24` to the BIRD router in AS2 at `10.100.0.2`.

## Configure the speaker

Use the same Base, Routing and Ebgp layers as for a BIRD or FRR router.
Once AS2 and IX100 exist, add the speaker and its upstream.

```python
as180 = base.createAutonomousSystem(180)
speaker = as180.createRouter("exabgp", routingBackend="exabgp")
speaker.joinNetwork("ix100", address="10.100.0.180")
speaker.addStaticAnnouncement("198.51.100.0/24")
ebgp.addPrivatePeering(100, 2, 180, PeerRelationship.Provider)
```

The first AS in a Provider peering supplies transit. Here AS2 is the
provider and AS180 is the customer. For a specific router on the IX, pass
`aRouter="router0"` or `bRouter="exabgp"` to the same call.

AS180 has a single router. Its ExaBGP speaker can peer with providers,
peers or customers and only originates its own routes.

This example uses eBGP. A speaker needs at least one eBGP or
[explicit iBGP neighbor](../../../docs/designs/control-plane-extension-design.md#exabgp-speaker-capabilities).
It sends each declared IPv4 prefix to all neighbors. Omit
`addStaticAnnouncement()` for manual updates only. The speaker does not
automatically export connected networks, run OSPF or forward packets.

## Manual BGP Updates

The backend creates a FIFO in the speaker container at the following path.

```text
/run/exabgp/manual.in
```

Use `exabgpctl.sh` from this directory to send live BGP updates after the
emulator is running:

```bash
sh ./exabgpctl.sh announce 203.0.113.0/24 self
sh ./exabgpctl.sh withdraw 203.0.113.0/24 self
```

You can also send a raw ExaBGP command:

```bash
sh ./exabgpctl.sh command "announce route 203.0.113.0/24 next-hop self"
```

To inspect ExaBGP logs:

```bash
sh ./exabgpctl.sh log
```

The script defaults to `output/docker-compose.yml` and service
`brdnode_180_exabgp`. Override them if needed:

```bash
COMPOSE_FILE=/path/to/docker-compose.yml EXABGP_SERVICE=brdnode_180_exabgp sh ./exabgpctl.sh announce 203.0.113.0/24 self
```

## Test Runner

```bash
python3 -m seedemu.testing.cli clean examples/basic/A13_exabgp/example.yaml
python3 -m seedemu.testing.cli compile examples/basic/A13_exabgp/example.yaml
python3 -m seedemu.testing.cli build examples/basic/A13_exabgp/example.yaml
COMPOSE_PROJECT_NAME=seedemu-a13 python3 -m seedemu.testing.cli all examples/basic/A13_exabgp/example.yaml
```

The runtime test verifies the backend, IX100 reachability and AS2's
received routes. It announces and withdraws `203.0.113.0/24` through the
FIFO and checks that the static prefix remains available throughout.
