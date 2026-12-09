"""CodeCrewAgent — a director-driven coding agent crew over local LM Studio models.

The reasoning director runs a dynamic action loop (delegate / fan_out / run_tests / read /
done / escalate) instead of a fixed pipeline. Workers are stateless fresh-context calls.
The service enforces budgets, validates every schema, and records everything append-only.
"""

__version__ = "0.1.0"