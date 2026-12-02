"""A64 示例专用的拓扑规划与仿真适配工具。"""

import sys

from .topologyGenerator import TopologyGenerator

# 旧版 emu.dump 通过 utilities.rr_planner.RoutingPlan 恢复已生成的路由计划。
sys.modules.setdefault(f"{__name__}.rr_planner", sys.modules[TopologyGenerator.__module__])

__all__ = ["TopologyGenerator"]
