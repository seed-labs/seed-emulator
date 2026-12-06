"""Explicit offline SCION stack installation using upstream routing
lifecycle.
"""

from pathlib import Path

from seedemu.layers.Scion import ScionBuilder
from seedemu.layers.ScionRouting import ScionRouting

BINARIES = ("router", "control", "daemon", "dispatcher", "scion", "scion-pki")


class OfflineScionBuilder(ScionBuilder):
    def __init__(self, directory, delivery="copy"):
        super().__init__()
        if delivery not in {"copy", "shared"}:
            raise ValueError("SCION delivery must be copy or shared")
        self.delivery = delivery
        self.directory = Path(directory).resolve()
        for name in BINARIES:
            if not (self.directory / name).is_file():
                raise ValueError(f"missing offline SCION binary: {name}")

    def installSCION(self, node):
        if self.delivery == "shared":
            node.addSharedFolder("/bin/scion", str(self.directory), read_only=True)
        else:
            for name in BINARIES:
                node.importFile(str(self.directory / name), f"/bin/scion/{name}")
        node.addDockerCommand("ENV PATH=/bin/scion:$PATH")
        # Go 1.22 sees all host CPUs, not the share available to each of the
        # many emulated ASes. Bound scheduler/GC fan-out; docker's environment
        # can override this default without rebuilding the image.
        node.addDockerCommand("ENV GOMAXPROCS=2")
        # Ordinary routers also run sciond, but upstream only creates its
        # database directory for border routers and control-service nodes.
        node.appendStartCommand("mkdir -p /cache")
        if self.delivery == "copy":
            node.appendStartCommand("chmod +x /bin/scion/*")
        else:
            # Never chmod a read-only shared host directory from a container.
            node.appendStartCommand(
                "for x in router control daemon dispatcher scion scion-pki; "
                "do test -x /bin/scion/$x || exit 1; done"
            )
        self.installHelpers(node)


class OfflineScionRouting(ScionRouting):
    def __init__(self, directory, delivery="copy"):
        super().__init__(static_routing=False)
        self.offline_builder = OfflineScionBuilder(directory, delivery=delivery)

    def getBuilder(self):
        return self.offline_builder
