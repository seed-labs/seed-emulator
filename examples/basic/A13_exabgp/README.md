# A13 ExaBGP

`A13` installs ExaBGP as a SEED service speaker through `ExaBgpService` and
`Binding`.

`Ebgp` records both ends of the session. `Routing` configures BIRD on AS2,
and the service renders the ExaBGP configuration on the AS180 host.

## What It Proves

- ExaBGP is installed on a bound host node.
- The ExaBGP node joins the IX peering LAN directly.
- `Routing` renders the peer session on the real router.
- Static IPv4 announcements are emitted from `/etc/exabgp/exabgp.conf`.

## Topology

- `AS2/router0` is a normal BIRD router on `ix100`.
- `AS180/exabgp` is a host on `ix100` at `10.100.0.180`.
- `AS180/exabgp` announces `198.51.100.0/24` to `AS2/router0`.

The ExaBGP peer is declared by IX and AS number:

```python
ebgp = Ebgp()
exabgp = ExaBgpService()
as180 = base.createAutonomousSystem(180)
host = as180.createHost("exabgp").joinNetwork("ix100", address="10.100.0.180")
host.enableBgpSpeaker()

exabgp.install("as180_exabgp").addAnnouncement("198.51.100.0/24")
emu.addBinding(Binding("as180_exabgp", filter=Filter(asn=180, nodeName="^exabgp$")))
ebgp.addPrivatePeering(100, 2, 180, PeerRelationship.Provider)
emu.addLayer(ebgp)
emu.addLayer(exabgp)
```

AS2 provides transit to AS180. The binding matches the physical host by ASN
and name. For each AS, Ebgp selects the first router attached to the IX.
If no router is attached, it selects the first BGP-enabled host on that IX.
Use `aRouter` or `bRouter` to select another node by its physical name.
Keep node names unique within each AS.

## Manual BGP Updates

The ExaBGP service also creates a manual control FIFO inside the ExaBGP
container:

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
`hnode_180_exabgp`. Override them if needed:

```bash
COMPOSE_FILE=/path/to/docker-compose.yml EXABGP_SERVICE=hnode_180_exabgp sh ./exabgpctl.sh announce 203.0.113.0/24 self
```

## Test Runner

```bash
python3 -m seedemu.testing.cli clean examples/basic/A13_exabgp/example.yaml
python3 -m seedemu.testing.cli compile examples/basic/A13_exabgp/example.yaml
python3 -m seedemu.testing.cli build examples/basic/A13_exabgp/example.yaml
COMPOSE_PROJECT_NAME=seedemu-a13 python3 -m seedemu.testing.cli all examples/basic/A13_exabgp/example.yaml
```

The runtime test checks `/etc/exabgp/exabgp.conf`, the ExaBGP process, IX100
reachability, the manual control FIFO, and the generated BGP peer on
`AS2/router0`.
