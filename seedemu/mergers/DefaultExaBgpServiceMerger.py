from seedemu.services import ExaBgpService

from .ServiceMerger import ServiceMerger


class DefaultExaBgpServiceMerger(ServiceMerger):
    """Merge ExaBGP service installations while keeping their late bindings."""

    def getTargetType(self) -> str:
        return "ExaBgpServiceLayer"

    def _createService(self) -> ExaBgpService:
        return ExaBgpService()
