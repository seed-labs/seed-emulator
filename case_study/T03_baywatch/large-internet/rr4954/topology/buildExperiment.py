"""Attach eight source hosts and 24 target fixtures to selected native RR4954 ring LANs."""
from pathlib import Path

HERE = Path(__file__).resolve().parent


def selectAttachment(base, site):
    """Select the native ring LAN incident to the AS/router described by site."""
    system = base.getAutonomousSystem(site["asn"])
    links = []
    for name in system.getNetworks():
        if name.startswith("net_"):
            ends = tuple(map(int, name.split("_")[1:]))
            if site["ix"] in ends:
                links.append((ends, name))
    if not links:
        raise ValueError(f"No native ring attachment for {site}")
    _, name = min(links)
    return system, system.getNetwork(name)


def attachHosts(base, plan):
    """Add hosts to the RR4954 Base using the source and target locations in plan."""
    rows = []
    for i, pair in enumerate(plan["source_placements"], 1):
        for group, offset in (("same_ix", 221), ("distinct_ix", 222)):
            rows.append((f"bwsrc{i}{offset}", group, pair[group], offset))
    for i, site in enumerate(plan["target_attachments"], 1):
        rows.append((f"bwdst{i}", "target", site, 230))

    hosts = []
    for node_name, role, site, offset in rows:
        system, net = selectAttachment(base, site)
        prefix = net.getPrefix()
        address = str(prefix[offset])
        host = system.createHost(node_name).joinNetwork(net.getName(), address)
        host.addSoftware("python3 iproute2" if role != "target" else "python3 iproute2 iptables")
        router = system.getRouter(site["router"])
        entry = {
            "role": role, "asn": site["asn"], "ix": site["ix"], "router": site["router"],
            "node": node_name, "network": net.getName(), "prefix": str(prefix), "address": address,
        }
        if role == "target":
            entry.update(branch_a=str(prefix[231]), branch_b=str(prefix[232]), vip=str(prefix[240]))
        hosts.append((entry, host, router))
    return hosts


def configureHosts(hosts):
    """Install startup routes and the target controller after rendering hosts and their gateways."""
    entries = [row for row, _, _ in hosts]
    sources = [row for row in entries if row["role"] != "target"]
    targets = [row for row in entries if row["role"] == "target"]
    script = (HERE / "controlTarget.sh").read_text()
    for row, node, router in hosts:
        name = row["network"]
        addr, = [iface.getAddress() for iface in router.getInterfaces() if iface.getNet().getName() == name]
        row["gateway"] = str(addr)
        if row["role"] == "target":
            peers = [source["address"] for source in sources]
            node.setFile("/case/control.sh", script)
            settings = {
                "RR_INTERFACE": name, "RR_ADDRESS": row["address"], "RR_GATEWAY": str(addr),
                "TARGET_VIP": row["vip"], "BRANCH_A": row["branch_a"], "BRANCH_B": row["branch_b"],
            }
            node.setFile("/case/controlTarget.sh", "#!/bin/sh\n" +
                         "".join(f"export {key}={value}\n" for key, value in settings.items()) +
                         'exec sh /case/control.sh "$@"\n')
        else:
            peers = [target["vip"] for target in targets]
        for ip in peers:
            node.appendStartCommand(f"ip route replace {ip}/32 via {addr} dev {name} src {row['address']}")
        if row["role"] == "target":
            node.appendStartCommand("chmod +x /case/controlTarget.sh && /case/controlTarget.sh init")
    return {"sources": sources, "targets": targets}


def resolveWorkloads(inventory, namespace, workload_yaml):
    """Resolve inventory endpoints to deployment names in the compiled workload_yaml namespace."""
    import yaml

    workload_by_node = {}
    for doc in yaml.load_all(workload_yaml, Loader=getattr(yaml, "CSafeLoader", yaml.SafeLoader)):
        if not doc or doc["kind"] != "Deployment":
            continue
        meta = doc["metadata"]
        if meta["namespace"] == namespace:
            labels = meta["labels"]
            workload_by_node[int(labels["seedemu.io/asn"]), labels["seedemu.io/name"]] = meta["name"]

    for row in [*inventory["sources"], *inventory["targets"]]:
        asn = row["asn"]
        row["name"] = "deploy/" + workload_by_node[asn, row["node"]]
        row["rr_deployment"] = workload_by_node[asn, row["router"]]
        row["ip"] = row["address"]
        if row["role"] == "target":
            row["branches"] = [row["branch_a"], row["branch_b"]]
        else:
            row["placement"] = row["role"]
    inventory["background_namespace"] = namespace
