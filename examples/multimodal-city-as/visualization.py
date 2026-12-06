"""Optional upstream InternetMap deployment and example-local geography metadata."""

import ipaddress
import json
import re
from pathlib import Path


PROJECT_FILTER_PATH = "/usr/src/app/backend/compose-project-filter.cjs"
GEO_PRELOAD_PATH = "/usr/src/app/backend/example-geography.cjs"


def _geography_preload():
    return Path(__file__).with_name("map_geography.cjs").read_text()


def _project_filter_preload(project):
    # Located beside the backend package.json so require resolves its Dockerode.
    return """'use strict';
const Docker = require('dockerode');
const projectLabel = 'com.docker.compose.project=' + PROJECT_NAME;
for (const method of ['listContainers', 'listNetworks']) {
    const original = Docker.prototype[method];
    Docker.prototype[method] = function(options, callback) {
        if (typeof options === 'function') {
            callback = options;
            options = undefined;
        }
        const scoped = {...(options || {})};
        const serialized = typeof scoped.filters === 'string';
        const filters = {...(serialized ? JSON.parse(scoped.filters) : scoped.filters)};
        const labels = filters.label || [];
        if (!Array.isArray(labels)) {
            throw new TypeError('Docker label filters must be an array');
        }
        filters.label = [...new Set([...labels, projectLabel])];
        scoped.filters = serialized ? JSON.stringify(filters) : filters;
        return original.call(this, scoped, callback);
    };
}
""".replace("PROJECT_NAME", json.dumps(project))


def add_internet_map(
    emulator, compiler, ports=(18081, 18082, 18083), prefix="172.29.240.0/24", offline=False,
    *, project=None,
):
    """Add the map; optionally scope backend Docker discovery to a Compose project."""
    from seedemu.containerBundle import InternetMap
    from seedemu.containerBundle.ContainerBundle import PreparedContainer

    class OfflineContainer(PreparedContainer):
        def _generateDockerfile(self):
            if not self._files:
                return ""
            image = self._service.pop("image")
            self._service["privileged"] = True
            lines = [f"FROM {image}", "RUN command -v ip && command -v cat && command -v sh"]
            lines.extend(self._addFile(path, content) for path, content in self._files.items())
            return "\n".join(lines) + "\n"

    class OfflineInternetMap(InternetMap):
        def _createContainer(self, local_name, suffix):
            container = OfflineContainer(name=local_name, suffix=suffix, emulator=self._emulator)
            self._containers[local_name] = container
            return container

    class ExampleInternetMap(OfflineInternetMap if offline else InternetMap):
        def configure(self):
            super().configure()
            backend = self.getContainer("emulator_api_server")
            preloads = []
            if project is not None:
                backend.setFile(PROJECT_FILTER_PATH, _project_filter_preload(project))
                preloads.append(PROJECT_FILTER_PATH)
            backend.setFile(GEO_PRELOAD_PATH, _geography_preload())
            preloads.append(GEO_PRELOAD_PATH)
            backend._start_commands.append(
                'export NODE_OPTIONS="${NODE_OPTIONS:+$NODE_OPTIONS }'
                + ' '.join('--require=' + path for path in preloads) + '"'
            )

    if project is not None and (
        not isinstance(project, str)
        or re.fullmatch(r"[a-z0-9][a-z0-9_-]*", project) is None
    ):
        raise ValueError("map project must be a valid lowercase Compose project name")
    if (
        len(ports) != 3
        or len(set(ports)) != 3
        or any(type(p) is not int or not 1024 <= p <= 65535 for p in ports)
    ):
        raise ValueError("map ports must be three distinct integers in 1024..65535")
    network = ipaddress.IPv4Network(prefix)
    if not network.is_private or network.prefixlen > 28:
        raise ValueError("map network must be a private IPv4 subnet with at least 16 addresses")
    bundle = ExampleInternetMap(emulator, ".multimodal.map")
    bundle.setPorts(list(ports))
    gateway = str(network.network_address + 1)
    bundle.addExternalNetwork(
        network_name="multimodal_map",
        prefix=str(network),
        ip_addresses=[str(network.network_address + i) for i in range(10, 14)],
        default_route=gateway,
    )
    # Production geographic frontend reads these explicit node coordinates;
    # unlocated AS control-plane nodes inherit their city's known location.
    positioned_nodes = 0
    seen_nodes = set()
    geo_by_asn = {}
    for (_, kind, _), obj in emulator.getRegistry().getAll().items():
        if kind in {"hnode", "rnode", "brdnode"} and obj.getGeo() is not None:
            geo_by_asn.setdefault(obj.getAsn(), obj.getGeo())
    for (_, kind, _), node in emulator.getRegistry().getAll().items():
        if kind not in {"hnode", "rnode", "brdnode", "csnode", "snode", "rs"}:
            continue
        if id(node) in seen_nodes:
            continue
        seen_nodes.add(id(node))
        location = node.getGeo() or geo_by_asn.get(node.getAsn())
        if location is None:
            continue
        if node.getGeo() is None:
            node.setGeo(*location)
        lat, lon, _ = location
        node.setLabel("geo.lat", str(lat))
        node.setLabel("geo.lon", str(lon))
        positioned_nodes += 1
    compiler.addContainerBundle(bundle)
    return {
        "enabled": True,
        "ports": dict(zip(("observer", "topology", "geographic"), ports)),
        "network": str(network),
        "coordinate_contract": "org.seedsecuritylabs.seedemu.meta.geo.lat / geo.lon",
        "node_positions": "Node.getGeo exported through explicit custom labels",
        "positioned_nodes": positioned_nodes,
        "coordinate_mode": "AS city inheritance; network centroid backend preload",
        "network_positions": "attached-city schematic centroids; not physical IX facility locations",
        "offline_derived_images": offline,
        "browser_verified": False,
    }
