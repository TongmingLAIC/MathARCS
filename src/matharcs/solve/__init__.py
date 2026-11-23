"""The team collaboration engine: a supervisor, autonomous workers and a shared proof board.

Solve runs it on an informal problem. Formalize runs the same engine on Lean sources,
with the controller's kernel check gating acceptance.
"""

from matharcs.solve.board import Message, SolveBoard

__all__ = ["Message", "SolveBoard"]
