"""Experiment-execution helpers.

Small, dependency-free utilities that generated experiment code can import
(or vendor) to run correctly. Everything here is standard-library only so a
launcher can ``from copanion.experiment.gpu_pool import gpu_pool_map`` when
Copanion is installed in the run environment, or copy the single file next to
the launcher when it is not.
"""

from copanion.experiment.gpu_pool import (
    JobResult,
    discover_gpu_ids,
    gpu_pool_map,
)

__all__ = ["JobResult", "discover_gpu_ids", "gpu_pool_map"]
