"""Explicit offline compiler for the verified official amd64 image pair."""

from seedemu.compiler import Docker, Platform
from seedemu.compiler.DockerImage import DockerImage

ROUTER = "handsonsecurity/seedemu-router:2.0"
BASE = "handsonsecurity/seedemu-base:2.0"


class OfflineDocker(Docker):
    """Preserve upstream staging; fail closed instead of installing packages.

    The supplied router image contains Python although the upstream catalog does
    not declare it. Gateway hosts use that actual image, not a retagged image.
    This adapter depends on the target snapshot's protected compiler hooks.
    """

    def _getSystemImageCatalog(self, platform):
        if platform != Platform.AMD64:
            raise ValueError("offline images have only been verified on amd64")
        catalog = super()._getSystemImageCatalog(platform)
        catalog = {
            profile: DockerImage(
                image.getName(),
                sorted(
                    image.getSoftware()
                    | ({"python3"} if image.getName() == ROUTER else set())
                ),
            )
            for profile, image in catalog.items()
        }
        return catalog

    def _selectImageFor(self, node):
        image, missing = super()._selectImageFor(node)
        if image.getName() not in {BASE, ROUTER} or missing:
            raise ValueError(
                f"offline prerequisite missing: {node.getName()}: "
                f"{image.getName()} packages={sorted(missing)}"
            )
        return image, missing


def configure_offline(compiler, emulator):
    """Use public image APIs and add checks for network-disabled builds."""
    seen = set()
    for (_, kind, _), node in emulator.getRegistry().getAll().items():
        if kind not in {"hnode", "rnode", "brdnode"} or id(node) in seen:
            continue
        seen.add(id(node))
        commands = "sh bash zsh ip tc curl ping sysctl jq tcpdump chmod ipcalc sed grep cut sleep"
        if "python3" in node.getSoftware():
            compiler.setImageOverride(node, ROUTER)
            node.addBuildCommand(
                "python3 -c 'import http.server,socket,struct,threading,json,fcntl,"
                "ipaddress,urllib.request'"
            )
            commands += " python3"
        if "bird2" in node.getSoftware():
            commands += " bird birdc"
        node.addBuildCommand(f"for x in {commands}; do command -v $x || exit 1; done")
        if "gettext" in node.getSoftware():
            node.addBuildCommand("command -v envsubst")
