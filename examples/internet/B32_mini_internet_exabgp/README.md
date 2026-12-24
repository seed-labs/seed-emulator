# Mini Internet With ExaBGP Speaker

**Start ExaBGP manually.** The AS180 host boots with ExaBGP installed and
stopped. Follow the [startup instructions](#start-exabgp) after the network converges.

This example is based on `examples/internet/B00_mini_internet`. It keeps the
same mini-Internet topology and adds one external BGP control-plane speaker:

```text
AS180/exabgp joins IX100 at 10.100.0.180.
AS180 peers with AS2/r100 at 10.100.0.2.
AS180 announces 198.51.100.0/24.
```

The purpose is to show how the `ExaBgpService` from
`examples/basic/A13_exabgp` can be attached to a larger Internet emulator. AS2
continues to use the normal mini-Internet routing stack. ExaBGP is an external
BGP speaker that injects selected routes into AS2.

## Implementation

The example first builds the B00 mini Internet:

```python
emu = mini_internet.build_emulator(hosts_per_as=hosts_per_as)
```

It then adds AS180 on IX100 and installs the ExaBGP service:

```python
ebgp = emu.getLayer("Ebgp")
as180 = base.createAutonomousSystem(180)
host = as180.createHost("exabgp").joinNetwork("ix100", address="10.100.0.180")
host.enableBgpSpeaker()

exabgp = ExaBgpService()
exabgp.install("as180_exabgp").addAnnouncement("198.51.100.0/24")
emu.addBinding(Binding("as180_exabgp", filter=Filter(asn=180, nodeName="^exabgp$")))
ebgp.addPrivatePeering(100, 2, 180, PeerRelationship.Provider, aRouter="r100", bRouter="exabgp")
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
comes up, ExaBGP announces `198.51.100.0/24` to `AS2/r100`.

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

## Standard Arguments

```sh
python examples/internet/B32_mini_internet_exabgp/mini_internet_exabgp.py amd
python examples/internet/B32_mini_internet_exabgp/mini_internet_exabgp.py --platform amd --output examples/internet/B32_mini_internet_exabgp/output
python examples/internet/B32_mini_internet_exabgp/mini_internet_exabgp.py --dumpfile examples/internet/B32_mini_internet_exabgp/base_internet_exabgp.bin
```

Supported arguments:

- `amd|arm`: optional legacy platform argument.
- `--platform amd|arm`: named platform argument.
- `--output PATH`: output folder for Docker compiler results.
- `--dumpfile PATH`: save a serialized emulator instead of compiling Docker output.
- `--hosts-per-as N`: number of hosts created in each stub AS.
- `--override` / `--no-override`: control whether existing output is replaced.
- `--skip-render`: compile without calling `emu.render()` first.

## TestRunner Lifecycle

Run these commands from the repository root:

```sh
python seedemu/testing/cli.py clean examples/internet/B32_mini_internet_exabgp/example.yaml
python seedemu/testing/cli.py compile examples/internet/B32_mini_internet_exabgp/example.yaml --artifact-dir ci-artifacts/b32
python seedemu/testing/cli.py build examples/internet/B32_mini_internet_exabgp/example.yaml --artifact-dir ci-artifacts/b32
python seedemu/testing/cli.py up examples/internet/B32_mini_internet_exabgp/example.yaml --artifact-dir ci-artifacts/b32
python seedemu/testing/cli.py probe examples/internet/B32_mini_internet_exabgp/example.yaml --artifact-dir ci-artifacts/b32
python seedemu/testing/cli.py test examples/internet/B32_mini_internet_exabgp/example.yaml --artifact-dir ci-artifacts/b32
python seedemu/testing/cli.py down examples/internet/B32_mini_internet_exabgp/example.yaml --artifact-dir ci-artifacts/b32
```

The full lifecycle can also be run with:

```sh
python seedemu/testing/cli.py all examples/internet/B32_mini_internet_exabgp/example.yaml --artifact-dir ci-artifacts/b32
```

The readiness stage checks representative B00 nodes plus the ExaBGP speaker.
The probe checks IX100 reachability. The runtime test waits 60 seconds,
starts ExaBGP, and checks its process, configuration, and control FIFO.
It also verifies that `AS2/r100` establishes the eBGP session and learns
`198.51.100.0/24` from AS180.
