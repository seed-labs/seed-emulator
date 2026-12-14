#!/usr/bin/env python3
"""Compile a four-AS SEED IPv4 multipath diamond into a local Compose project."""
import argparse
from pathlib import Path
import sys

import yaml

CASE = Path(__file__).resolve().parent
ROOT = next(p for p in CASE.parents if (p / 'seedemu').is_dir())
sys.path.insert(0, str(ROOT))
from seedemu.compiler import Docker, Platform
from seedemu.core import Emulator
from seedemu.layers import Base


def createTopology():
    """Create four independently routed ASes, two endpoints and six IPv4 LANs."""
    emu, base = Emulator(), Base()
    for ix in range(31, 35):
        base.createInternetExchange(ix, prefix=f'198.18.{ix}.0/24', create_rs=False)
    speakers = [base.createAutonomousSystem(asn) for asn in range(210, 214)]
    ingressAs, majorAs, minorAs, mergeAs = speakers
    ingressAs.createNetwork('sourceLan', '198.18.30.0/24')
    mergeAs.createNetwork('targetLan', '198.18.35.0/24')

    source = ingressAs.createHost('source').joinNetwork('sourceLan', '198.18.30.10')
    target = mergeAs.createHost('target').joinNetwork('targetLan', '198.18.35.10')
    source.addSoftware('python3')
    ingress = ingressAs.createRouter('ingress').joinNetwork('sourceLan', '198.18.30.254')
    ingress.joinNetwork('ix31', '198.18.31.10').joinNetwork('ix32', '198.18.32.10')
    major = majorAs.createRouter('major')
    major.joinNetwork('ix31', '198.18.31.20').joinNetwork('ix33', '198.18.33.10')
    minor = minorAs.createRouter('minor')
    minor.joinNetwork('ix32', '198.18.32.20').joinNetwork('ix34', '198.18.34.10')
    merge = mergeAs.createRouter('merge').joinNetwork('targetLan', '198.18.35.254')
    merge.joinNetwork('ix33', '198.18.33.20').joinNetwork('ix34', '198.18.34.20')

    source.appendStartCommand('ip route replace default via 198.18.30.254')
    target.appendStartCommand('ip route replace default via 198.18.35.254')
    for router, srcGateway, dstGateway in [
            (major, '198.18.31.10', '198.18.33.20'),
            (minor, '198.18.32.10', '198.18.34.20')]:
        router.appendStartCommand('ip route replace 198.18.30.0/24 via ' + srcGateway)
        router.appendStartCommand('ip route replace 198.18.35.0/24 via ' + dstGateway)
    merge.appendStartCommand('ip route replace 198.18.30.0/24 via 198.18.33.10')
    ingress.setFile('/baywatch-path.sh', (CASE / 'setPath.sh').read_text())
    ingress.appendStartCommand('sh /baywatch-path.sh restore')
    emu.addLayer(base)
    emu.render()
    return emu


def isolateCompose(output):
    """Give output project-local base images, isolated LANs and router-only sysctls."""
    path = output / 'docker-compose.yml'
    data = yaml.safe_load(path.read_text())
    data['name'] = 't03-baywatch-mini'
    # The compiler emits a build alias per SEED base image. Build nodes directly
    # from that base so Compose never publishes or reuses a global alias tag.
    nodes = data['services']
    # This compiler also emits a host-wide observer outside the six-node diamond.
    nodes.pop('traffic_observer.system.seed', None)
    aliases = {key: (output / s['build']['dockerfile']).read_text().strip()
               for key, s in nodes.items() if 'container_name' not in s}
    for alias in aliases:
        del nodes[alias]
    for node in nodes.values():
        buildFile = output / node['build'] / 'Dockerfile'
        alias, = node.pop('depends_on')
        original, sep, rest = buildFile.read_text().partition('\n')
        assert original == 'FROM ' + alias and aliases[alias].startswith('FROM ')
        buildFile.write_text(aliases[alias] + sep + rest)
        if node['container_name'].split('-')[-1] in ('ingress', 'major', 'minor', 'merge'):
            node.setdefault('sysctls', {}).update({
                'net.ipv4.ip_forward': '1',
                'net.ipv4.icmp_ratelimit': '0',
                'net.ipv4.icmp_ratemask': '0',
                'net.ipv4.conf.all.rp_filter': '0',
                'net.ipv4.conf.default.rp_filter': '0',
            })
        if node['container_name'] == 't03-baywatch-ingress':
            # Hash the packet's two IPv4 addresses, IP protocol and UDP/TCP ports.
            node['sysctls']['net.ipv4.fib_multipath_hash_policy'] = '3'
            node['sysctls']['net.ipv4.fib_multipath_hash_fields'] = '55'
    for net in data['networks'].values():
        net['internal'] = True
    path.write_text(yaml.safe_dump(data, sort_keys=False))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--output', type=Path, default=CASE / 'output')
    parser.add_argument('--platform', choices=['amd'], default='amd')
    args = parser.parse_args()
    output = args.output.resolve()
    if output.exists() and any(output.iterdir()):
        previous = output / 'docker-compose.yml'
        if not previous.is_file() or yaml.safe_load(previous.read_text()).get('name') != 't03-baywatch-mini':
            parser.error(f'{output} already contains files from another project')
    emu = createTopology()
    emu.compile(Docker(platform=Platform.AMD64, namingScheme='t03-baywatch-{name}'), str(output), override=True)
    isolateCompose(output)
