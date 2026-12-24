# A13 ExaBGP

**Start ExaBGP manually.** The AS180 host boots with ExaBGP installed and
stopped. Follow the [startup instructions](#start-exabgp) after the network converges.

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

## Start ExaBGP

Once AS180 can reach AS2 on IX100, open a shell in the AS180 speaker.
For Docker Compose, run this command from the example directory.

```sh
docker compose -f output/docker-compose.yml exec hnode_180_exabgp sh
```

For a Kubernetes deployment generated with the default namespace and names,
use the following command instead.

```sh
kubectl -n seedemu exec -it deploy/as180h-exabgp-control-plane-speaker-10.100.0.180 -- sh
```

Run these commands **inside the AS180 container**. Once the eBGP session
comes up, ExaBGP announces `198.51.100.0/24` to `AS2/router0`.

```sh
sh /etc/exabgp/start.sh
pgrep -a -x exabgp
tail -n 20 /var/log/exabgp/exabgp.log
```

## Manual BGP updates

In the same shell, announce an additional prefix to AS2. SEED's
`manual-control` process forwards each line written to the named pipe
`/run/exabgp/manual.in` to the ExaBGP process API.

```sh
printf '%s\n' 'announce route 203.0.113.0/24 next-hop self' > /run/exabgp/manual.in
```

After checking the route on AS2, withdraw it from the same speaker.

```sh
printf '%s\n' 'withdraw route 203.0.113.0/24 next-hop self' > /run/exabgp/manual.in
```

## Test Runner

```bash
python3 -m seedemu.testing.cli clean examples/basic/A13_exabgp/example.yaml
python3 -m seedemu.testing.cli compile examples/basic/A13_exabgp/example.yaml
python3 -m seedemu.testing.cli build examples/basic/A13_exabgp/example.yaml
COMPOSE_PROJECT_NAME=seedemu-a13 python3 -m seedemu.testing.cli all examples/basic/A13_exabgp/example.yaml
```

The probe checks IX100 reachability. The runtime test waits 60 seconds,
starts ExaBGP, and checks its process, configuration, and control FIFO.
It also verifies that `AS2/router0` establishes the eBGP session and learns
`198.51.100.0/24` from AS180.
