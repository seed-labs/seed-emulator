# A63 Control-Plane Regression

**Start each ExaBGP speaker manually.** Both hosts boot with ExaBGP installed
and stopped. The [startup instructions](#start-exabgp) cover both hosts.

This example is the compact runtime regression entry for the control-plane
foundation work. It intentionally keeps several independent slices in one
emulation so a reviewer can run one example after changes to Routing, BGP
intent metadata, FRR rendering, ExaBGP service binding, or MPLS readiness.

Covered slices:

- IX100 uses the legacy BIRD route server path with AS150/AS151 clients.
- AS2 mixes a BIRD router and an FRR router from the same OSPF/iBGP/eBGP intent.
  R1 and R2 originate `192.0.2.0/25` and `192.0.2.128/25` with
  `addStaticAnnouncement()`. A single-interface ExaBGP host uses R1 as
  its gateway and injects `203.0.113.0/24` into both R1 and R2 through
  two explicit `ibgp.addPrivatePeering()` calls.
- AS3 uses an FRR route reflector and an FRR RR client.
- AS180 enables a host speaker and binds `ExaBgpService` to it.
  `ebgp.addPrivatePeering()` connects it to an FRR router in AS4.
- AS20 enables MPLS/LDP readiness with AS-level `setCoreForwarding("mpls")` on
  a small FRR transit chain. The default runtime test checks generated MPLS
  interface and FRR LDP config. Full MPLS dataplane validation remains
  host-gated because GitHub hosted runners may not provide MPLS kernel modules.

## Start ExaBGP

Wait until R1 can reach R2's loopback and R2 has a route back to the
injector. Open a separate shell for each speaker you want to start.

| Speaker | Neighbors | Static announcement |
| --- | --- | --- |
| AS2 `injector` | R1 and R2 over iBGP | `203.0.113.0/24` |
| AS180 `exabgp` | AS4 over eBGP | `198.51.100.0/24` |

For Docker Compose, run the corresponding command from this example directory.

```sh
# AS2
docker compose -f output/docker-compose.yml exec hnode_2_injector sh
# AS180
docker compose -f output/docker-compose.yml exec hnode_180_exabgp sh
```

For a Kubernetes deployment generated with the default namespace and names,
use the following commands instead.

```sh
# AS2
kubectl -n seedemu exec -it deploy/as2h-exabgp-control-plane-speaker-10.2.1.71 -- sh
# AS180
kubectl -n seedemu exec -it deploy/as180h-exabgp-control-plane-speaker-10.104.0.180 -- sh
```

Run these commands **inside each selected container**. Starting one speaker
leaves the other stopped. If an older image lacks `/etc/exabgp/start.sh`,
recompile the example and rebuild the speaker images.

```sh
sh /etc/exabgp/start.sh
pgrep -a -x exabgp
tail -n 20 /var/log/exabgp/exabgp.log
```

## Manual BGP updates

In the AS180 shell, announce a more specific prefix to AS4. SEED's
`manual-control` process forwards each line written to the named pipe
`/run/exabgp/manual.in` to the ExaBGP process API.

```sh
printf '%s\n' 'announce route 198.51.100.128/25 next-hop self' > /run/exabgp/manual.in
```

After checking the route on AS4, withdraw it from the same speaker.

```sh
printf '%s\n' 'withdraw route 198.51.100.128/25 next-hop self' > /run/exabgp/manual.in
```

## Automated checks

The probe stage checks network reachability with both speakers stopped.
The runtime test waits 60 seconds once, launches both speakers, then
checks their processes, control FIFOs, BGP sessions and advertised routes.
Run the full lifecycle from the repository root.

```bash
python -m seedemu.testing.cli clean examples/basic/A63_control_plane_regression/example.yaml
python -m seedemu.testing.cli compile examples/basic/A63_control_plane_regression/example.yaml
COMPOSE_PROJECT_NAME=seedemu-a63-control-plane python -m seedemu.testing.cli all examples/basic/A63_control_plane_regression/example.yaml
```
