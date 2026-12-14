#!/usr/bin/env python3
"""Render and deploy isolated monitoring Pods beside T02's existing RR4954 topology.

Read the placement plan, live RR router assignments, and static Multus addresses.
Write output/sites.json and output/workload.json. 'up' also publishes a dedicated
runtime image in the local cluster registry and applies only BayWatch resources.
"""
import argparse
from collections import defaultdict
from ipaddress import ip_interface
import json
from pathlib import Path
import re
import subprocess
import sys
import urllib.error
import urllib.request

import yaml

CASE = Path(__file__).resolve().parent
RR = CASE.parents[2] / 'T02_rost/large-internet'
BACKGROUND = 'seedemu-t02-rost'
NAMESPACE = 'seedemu-t03-baywatch'
LABEL = {'app.kubernetes.io/part-of': 't03-baywatch'}
NETWORKS = 'k8s.v1.cni.cncf.io/networks'


def callKubectl(config, *args, manifest=None):
    """Run an explicit kubectl operation with optional stdin object and propagate diagnostics."""
    return subprocess.run(['kubectl', '--kubeconfig', str(config), *args], check=True, text=True,
                          input=json.dumps(manifest) if manifest else None, stdout=subprocess.PIPE).stdout


def readAddresses(config):
    """Collect current macvlan IPs from Multus, skipping only this namespace's own existing Pods."""
    occupied = defaultdict(set)
    template = ('{{range .items}}{{.metadata.namespace}}|{{.metadata.name}}|{{with .metadata.annotations}}'
                '{{with index . "k8s.v1.cni.cncf.io/network-status"}}{{.}}{{end}}{{end}}{{"\\n"}}{{end}}')
    rows = callKubectl(config, 'get', 'pods', '-A', '-o', 'go-template=' + template)
    decoder = json.JSONDecoder()
    header = re.compile(r'([^|\n]+)\|([^|\n]+)\|')
    pos = 0
    while pos < len(rows):
        match = header.match(rows, pos)
        if match is None:
            raise ValueError('Malformed Pod network-status boundary')
        namespace = match[1]
        pos = match.end()
        if rows.startswith('[', pos):
            networks, pos = decoder.raw_decode(rows, pos)
            for nic in networks:
                if namespace != NAMESPACE and nic['name'].startswith(BACKGROUND + '/'):
                    occupied[nic['name'].split('/')[1]].update(ip_interface(i).ip for i in nic.get('ips', []))
        pos += 1
    return occupied


def readSites(config):
    """Resolve the checked-in AS/IX plan to the running RR routers and unused ring addresses."""
    plan = json.loads((CASE / 'monitoring-sites.json').read_text())
    points = [(kind, src[kind]) for src in plan['source_placements'] for kind in ('same_ix', 'distinct_ix')]
    points.extend(('target', dst) for dst in plan['target_attachments'])
    asns = sorted({str(point['asn']) for _, point in points})
    selector = 'seedemu.io/asn in (' + ','.join(asns) + ')'
    items = json.loads(callKubectl(config, 'get', 'deploy', '-n', BACKGROUND, '-l', selector, '-o', 'json'))['items']
    routers = {}
    occupied = readAddresses(config)
    # Also reserve addresses from a temporarily stopped RR workload.
    for dep in items:
        labels = dep['metadata']['labels']
        routers[int(labels['seedemu.io/asn']), labels['seedemu.io/name']] = dep
        for nic in json.loads(dep['spec']['template']['metadata']['annotations'][NETWORKS]):
            occupied[nic['name']].update(ip_interface(i).ip for i in nic['ips'])
    sites = {'namespace': NAMESPACE, 'background_namespace': BACKGROUND, 'sources': [], 'targets': [],
             'base': plan['base'], 'input_sha256': plan['inputs_sha256']}
    for kind, point in points:
        asn = point['asn']
        dep = routers[asn, point['router']]
        if dep['status'].get('readyReplicas') != 1:
            raise RuntimeError('Attachment not ready: ' + dep['metadata']['name'])
        template = dep['spec']['template']
        ring = next(n for n in json.loads(template['metadata']['annotations'][NETWORKS])
                    if n['name'].startswith(f'net-{asn}-net-'))
        gw = ip_interface(ring['ips'][0])
        if gw.network.prefixlen != 24:
            raise ValueError('RR ring must be a /24')
        isTarget = kind == 'target'
        offsets = (230, 231, 232, 240) if isTarget else (221 if kind == 'same_ix' else 222,)
        ips = [gw.network[o] for o in offsets]
        if set(ips) & occupied[ring['name']]:
            raise ValueError(f'Address conflict on {ring["name"]}')
        occupied[ring['name']].update(ips)
        role = {'target': 'dst', 'same_ix': 'src-same', 'distinct_ix': 'src-distinct'}[kind]
        record = {**point, 'name': f'{role}-{asn}', 'ip': str(ips[0]), 'gateway': str(gw.ip),
                  'network': str(gw.network), 'nad': ring['name'], 'node': template['spec']['nodeName'],
                  'rr_deployment': dep['metadata']['name']}
        if isTarget:
            sites['targets'].append({**record, 'vip': str(ips[3]), 'branches': list(map(str, ips[1:3]))})
        else:
            sites['sources'].append({**record, 'placement': kind})
    return sites


def createPod(site, sites, image):
    """Create a source or target Pod with its RR interface, return routes, and role-specific startup."""
    isTarget = 'vip' in site
    nic = {'name': site['nad'], 'namespace': BACKGROUND, 'interface': 'bwrr', 'ips': [site['ip'] + '/24']}
    routes = {peer['network'] for peer in sites['sources' if isTarget else 'targets']}
    env = {'RR_INTERFACE': 'bwrr', 'RR_ADDRESS': site['ip'], 'RR_GATEWAY': site['gateway'],
           'REMOTE_NETWORKS': ' '.join(sorted(routes))}
    command = """set -eu
for prefix in $REMOTE_NETWORKS; do
  ip -4 route replace "$prefix" via "$RR_GATEWAY" dev "$RR_INTERFACE"
done
"""
    if isTarget:
        env.update(TARGET_VIP=site['vip'], BRANCH_A=site['branches'][0], BRANCH_B=site['branches'][1])
        command += 'sh /case/controlTarget.sh init\n'
    command += 'touch /tmp/baywatch-ready\nexec sleep infinity'
    return {'apiVersion': 'v1', 'kind': 'Pod',
            'metadata': {'name': site['name'], 'namespace': NAMESPACE, 'labels': LABEL,
                         'annotations': {NETWORKS: json.dumps([nic])}},
            'spec': {'nodeName': site['node'], 'automountServiceAccountToken': False,
                     'volumes': [{'name': 'case', 'configMap': {'name': 'baywatch-control'}}],
                     'containers': [{'name': 'measure', 'image': image, 'imagePullPolicy': 'IfNotPresent',
                         'command': ['sh', '-c', command],
                         'env': [{'name': key, 'value': val} for key, val in env.items()],
                         'securityContext': {'privileged': True} if isTarget else {'capabilities': {'add': ['NET_ADMIN']}},
                         'resources': {'requests': {'cpu': '5m', 'memory': '12Mi'}},
                         'volumeMounts': [{'mountPath': '/case', 'name': 'case', 'readOnly': True}],
                         'readinessProbe': {'exec': {'command': ['test', '-f', '/tmp/baywatch-ready']},
                                            'periodSeconds': 2}}]}}


def publishImage(source, target, node, clusterConfig):
    """Publish the cached Python/iproute2 image under a T03-owned name on the private registry."""
    registry, reference = target.split('/', 1)
    repository, tag = reference.split(':', 1)
    url = f'http://{registry}/v2/{repository}/manifests/{tag}'
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(urllib.request.Request(url, method='HEAD', headers={
                'Accept': 'application/vnd.docker.distribution.manifest.v2+json, application/vnd.oci.image.manifest.v1+json'
        }), timeout=5):
            return
    except urllib.error.HTTPError as error:
        if error.code != 404:
            raise
    nodes = yaml.safe_load(clusterConfig.read_text())['nodes']
    worker = next(n for n in nodes if n['name'] == node)
    ssh = worker['ssh']
    subprocess.run(['ssh', '-o', 'BatchMode=yes', '-i', str(Path(ssh['key']).expanduser()),
                    ssh['user'] + '@' + worker['ip'], 'sudo', 'k3s', 'ctr', '-n', 'k8s.io', 'images',
                    'push', '--platform', 'linux/amd64', '--plain-http', target, source], check=True)


def renderEndpoints(args):
    """Write the resolved site map and manifest, optionally apply resources and wait for all endpoints."""
    existing = callKubectl(args.kubeconfig, 'get', 'namespace', NAMESPACE, '--ignore-not-found', '-o', 'json')
    if existing and json.loads(existing)['metadata'].get('labels', {}).get('app.kubernetes.io/part-of') != 't03-baywatch':
        raise RuntimeError('Refusing to reuse a namespace owned by another workload')
    rr = json.loads(callKubectl(args.kubeconfig, 'get', 'deploy/as43003h-repository-1.2.234.100',
                                '-n', BACKGROUND, '-o', 'json'))['spec']['template']['spec']
    original = rr['containers'][0]['image']
    runtime = original.split('/')[0] + '/t03-baywatch-runtime:rr4954-v1'
    sites = readSites(args.kubeconfig)
    items = [{'apiVersion': 'v1', 'kind': 'Namespace', 'metadata': {'name': NAMESPACE, 'labels': LABEL}},
             {'apiVersion': 'v1', 'kind': 'ConfigMap',
              'metadata': {'name': 'baywatch-control', 'namespace': NAMESPACE, 'labels': LABEL},
              'data': {'controlTarget.sh': (CASE / 'topology/controlTarget.sh').read_text()}}]
    items.extend(createPod(site, sites, runtime) for site in sites['sources'] + sites['targets'])
    manifest = {'apiVersion': 'v1', 'kind': 'List', 'items': items}
    args.output.mkdir(parents=True, exist_ok=True)
    for name, data in [('sites', sites), ('workload', manifest)]:
        (args.output / (name + '.json')).write_text(json.dumps(data, indent=2) + '\n')
    if args.action == 'up':
        publishImage(original, runtime, rr['nodeName'], args.cluster_config)
        print(callKubectl(args.kubeconfig, 'apply', '-f', '-', manifest=manifest), end='')
        print(callKubectl(args.kubeconfig, 'wait', 'pod', '-n', NAMESPACE, '-l', 'app.kubernetes.io/part-of=t03-baywatch',
                          '--for=condition=Ready', '--timeout=240s'), end='')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['render', 'up'], nargs='?', default='render')
    parser.add_argument('--kubeconfig', type=Path, default=RR / 'kubeconfig.yaml')
    parser.add_argument('--cluster-config', type=Path, default=RR / 'configK3s.yaml')
    parser.add_argument('--output', type=Path, default=CASE / 'output')
    renderEndpoints(parser.parse_args())
