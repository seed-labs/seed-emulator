# Mini Internet With ExaBGP Speaker

This example is based on `examples/internet/B00_mini_internet`. It keeps the
same mini-Internet topology and adds one external BGP control-plane speaker:

```text
AS180/exabgp joins IX100 at 10.100.0.180.
AS180 peers with AS2/r100 at 10.100.0.2.
AS180 announces 198.51.100.0/24.
```

## Implementation

Reuse B00's existing Base and Ebgp layers. AS2 supplies transit to stub
AS180. The optional `aRouter` selects the AS2 endpoint on IX100.

```python
emu = mini_internet.build_emulator(hosts_per_as=hosts_per_as)
base = emu.getLayer("Base")
ebgp = emu.getLayer("Ebgp")

as180 = base.createAutonomousSystem(180)
speaker = as180.createRouter("exabgp", routingBackend="exabgp")
speaker.joinNetwork("ix100", address="10.100.0.180")
speaker.addStaticAnnouncement("198.51.100.0/24")
ebgp.addPrivatePeering(100, 2, 180, PeerRelationship.Provider, aRouter="r100")
```

The [A13 example](../../basic/A13_exabgp/README.md) describes the ExaBGP
speaker and its control FIFO. The helper script targets `brdnode_180_exabgp` by default.

## Manual BGP Updates

The ExaBGP backend creates a manual control FIFO in the speaker container.

```text
/run/exabgp/manual.in
```

After the emulator is running, send live BGP updates with:

```sh
sh ./exabgpctl.sh announce 203.0.113.0/24 self
sh ./exabgpctl.sh withdraw 203.0.113.0/24 self
```

You can also send raw ExaBGP commands:

```sh
sh ./exabgpctl.sh command "announce route 203.0.113.0/24 next-hop self"
```

To inspect ExaBGP logs:

```sh
sh ./exabgpctl.sh log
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
The probe checks ExaBGP-to-AS2 reachability. The runtime test checks the
ExaBGP configuration and control FIFO, verifies that AS2/r100 learns the route
from AS180, and confirms that AS2/r101 receives it over iBGP.
