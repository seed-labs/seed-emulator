"""Media models for the traffic-control layer. Distances are in km and times in ms."""
from __future__ import annotations

import logging
from enum import Enum
from functools import lru_cache
from math import isfinite
from typing import TYPE_CHECKING

from geopy.distance import geodesic

if TYPE_CHECKING:
    from .Network import Network
    from .Node import Node


class CopperCategory(str, Enum):
    CAT5 = "cat5"
    CAT5E = "cat5e"
    CAT6 = "cat6"
    CAT6A = "cat6a"


class FiberMode(str, Enum):
    SINGLE_MODE = "singlemode"
    MULTI_MODE = "multimode"


@lru_cache(maxsize=4096)
def _distance(a: tuple, b: tuple) -> float:
    # Multiple properties and both directions can share the geodesic.
    return geodesic(a, b).km


def _number(name, value, maximum=None):
    if (isinstance(value, bool) or not isinstance(value, (int, float))
            or not isfinite(value) or value < 0 or (maximum is not None and value > maximum)):
        raise ValueError(f"Invalid {name}: {value!r}")
    return float(value)


class NetworkProfile:
    """Compute a shared bit rate and directed peer properties for one network.

    bandwidth is in bit/s (None selects the medium preset, 0 means unlimited).
    baseLatency is in ms, jitter and packetDrop are percentages, and
    propagationSpeed is in m/s. Subclasses may override any calculation.
    """

    def __init__(self, bandwidth: int | None = None, baseLatency: float = 0,
                 jitter: float = 0, packetDrop: float = 0,
                 propagationSpeed: float = 200_000_000):
        if bandwidth is not None and (type(bandwidth) is not int or bandwidth < 0):
            raise ValueError("bandwidth must be a non-negative integer in bit/s or None")
        self._bandwidth = bandwidth
        self._baseLatency = _number("baseLatency", baseLatency)
        self._jitter = _number("jitter", jitter, 100)
        self._packetDrop = _number("packetDrop", packetDrop, 100)
        self._propagationSpeed = _number("propagationSpeed", propagationSpeed)
        if not self._propagationSpeed:
            raise ValueError("propagationSpeed must be positive")

    @staticmethod
    def fiber(**kwargs) -> FiberProfile:
        return FiberProfile(**kwargs)

    @staticmethod
    def copper(**kwargs) -> CopperProfile:
        return CopperProfile(**kwargs)

    def getType(self) -> str:
        return "generic"

    def calculateBandwidth(self) -> int:
        return self._bandwidth if self._bandwidth is not None else self._defaultBandwidth()

    def _defaultBandwidth(self) -> int:
        return 0

    def requiresPeerCalculation(self) -> bool:
        """Whether this model computes different properties for each destination."""
        return True

    def getDistance(self, source: Node, destination: Node) -> float:
        """Return the surface distance in km, or zero if either location is unknown."""
        a, b = source.getGeo(), destination.getGeo()
        if a is None or b is None:
            return 0.0
        start, end = sorted((a[:2], b[:2]))
        return _distance(start, end)

    def calculateLatency(self, source: Node, destination: Node) -> float:
        """One-way fixed delay plus propagation delay in ms."""
        if not self.requiresPeerCalculation():
            return self._baseLatency
        return self._baseLatency + self.getDistance(source, destination) * 1e6 / self._propagationSpeed

    def calculateJitter(self, source: Node, destination: Node) -> float:
        """Return absolute jitter in ms for this directed link."""
        return self.calculateLatency(source, destination) * self._jitter / 100

    def calculatePacketDrop(self, source: Node, destination: Node) -> float:
        """Return the independent random packet loss percentage."""
        return self._packetDrop

    def calculate(self, network: Network) -> None:
        """Compute capacity once, then apply uniform or directed link effects."""
        network._setSharedBandwidth(self.calculateBandwidth())
        endpoints = network.getEndpoints()
        # Local media use the same NetEm parameters on every port. In particular,
        # an IX with N ports needs only N assignments and no pairwise distances.
        if not self.requiresPeerCalculation():
            jitter = self._baseLatency * self._jitter / 100
            for _, interface in endpoints:
                interface.setUniformProperties(self._baseLatency, jitter, self._packetDrop)
            return

        missing = [node.getName() for node, _ in endpoints if node.getGeo() is None]
        if missing and len(endpoints) > 1:
            logging.getLogger(__name__).warning(
                "%s: assuming zero distance for links involving nodes without coordinates: %s",
                network.getName(), ", ".join(missing))
        for source, interface in endpoints:
            for destination, peer in endpoints:
                if peer is interface:
                    continue
                interface.setLatency(peer, self.calculateLatency(source, destination))
                interface.setJitter(peer, self.calculateJitter(source, destination))
                interface.setPacketDrop(peer, self.calculatePacketDrop(source, destination))


class CopperProfile(NetworkProfile):
    """Local copper LAN with uniform delay, jitter and loss."""

    _RATES = {
        CopperCategory.CAT5: 100_000_000,
        CopperCategory.CAT5E: 1_000_000_000,
        CopperCategory.CAT6: 1_000_000_000,
        CopperCategory.CAT6A: 10_000_000_000,
    }

    def __init__(self, category: CopperCategory | str = CopperCategory.CAT5E, **kwargs):
        super().__init__(**kwargs)
        if not isinstance(category, str):
            raise ValueError("category must be a CopperCategory or a category name")
        self._category = CopperCategory(category.lower())

    def getType(self) -> str:
        return "copper"

    def requiresPeerCalculation(self) -> bool:
        return False

    def getCategory(self) -> CopperCategory:
        return self._category

    def _defaultBandwidth(self) -> int:
        return self._RATES[self._category]


class FiberProfile(NetworkProfile):
    """Single-mode models geographic paths. Multi-mode models a single site."""

    _RATES = {
        FiberMode.SINGLE_MODE: 1_000_000_000,
        FiberMode.MULTI_MODE: 10_000_000_000,
    }

    def __init__(self, mode: FiberMode | str = FiberMode.SINGLE_MODE,
                 lossPer100Km: float = 0, **kwargs):
        super().__init__(**kwargs)
        if not isinstance(mode, str):
            raise ValueError("mode must be a FiberMode or a mode name")
        self._mode = FiberMode(mode.lower().replace("-", "").replace("_", ""))
        self._lossPer100Km = _number("lossPer100Km", lossPer100Km, 100)

    def getType(self) -> str:
        return "fiber"

    def getMode(self) -> FiberMode:
        return self._mode

    def requiresPeerCalculation(self) -> bool:
        return self._mode == FiberMode.SINGLE_MODE

    def getLossPer100Km(self) -> float:
        return self._lossPer100Km

    def _defaultBandwidth(self) -> int:
        return self._RATES[self._mode]

    def calculatePacketDrop(self, source: Node, destination: Node) -> float:
        if not self.requiresPeerCalculation() or self._lossPer100Km == 0:
            return self._packetDrop
        distance = self.getDistance(source, destination)
        if distance == 0:
            return self._packetDrop
        survival = (1 - self._lossPer100Km / 100) ** (distance / 100)
        return 100 - (100 - self._packetDrop) * survival
