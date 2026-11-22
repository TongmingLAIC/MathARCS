"""Bounded native Solve teams with isolated conversations and shared evidence."""

from matharcs.solve.allocation import Allocation, enabled
from matharcs.solve.attempts import bounded_backend
from matharcs.solve.board import Message, SolveBoard
from matharcs.solve.coordinator import SolveCoordinator

__all__ = ["Allocation", "Message", "SolveBoard", "SolveCoordinator", "bounded_backend", "enabled"]
