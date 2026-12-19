"""Generic, independently executable coding harness v1."""

from .agent import run_task
from .config import HarnessConfig

__all__ = ["HarnessConfig", "run_task"]
__version__ = "1.0.0"
