"""Stage execution seam shared by the protocol registration workflow.

Split out of ``registration_handlers`` (2026-10-01). ``RegistrationAbort`` is the
sanitized failure signal every exit path funnels through, and
``RegistrationStageRunner`` is the single place a stage is executed against a
runtime context and the state machine -- the workflow keeps stage *ordering*,
this module keeps stage *execution*.

Neither class knows about the workflow, so this module has no cycle back to
``registration_handlers``.
"""

from __future__ import annotations

from typing import Any, Callable

from .stage_contracts import STAGE_CONTRACTS, StageIO
from .state import (
    RegistrationStage,
    RegistrationState,
    RegistrationStateMachine,
)


class RegistrationAbort(RuntimeError):
    """Expected workflow failure that is converted to a sanitized result."""


class RegistrationStageRunner:
    """Run one production stage against a shared runtime and state machine.

    ``context`` is whatever the caller wants handlers to see; the email
    workflow passes its ``RegistrationRuntimeState`` (not a
    ``RegistrationContext``) and handlers mutate that same runtime. ``run_stage``
    is the only execution seam.
    """

    def __init__(
        self,
        context: Any,
        machine: RegistrationStateMachine,
        *,
        runtime: Any = None,
        record_stage_io: bool = False,
    ) -> None:
        self.context = context
        self.machine = machine
        # D9: the runtime state the explicit stage contracts capture from. Kept
        # separate from ``context`` because ``handlers._run_stage`` swaps
        # ``context`` to the trimmed RegistrationContext once identity is ready.
        self.runtime = runtime
        # Opt-in: production never reads ``last_stage_io``; snapshotting every
        # declared field into frozen dataclasses per stage is pure hot-path cost.
        self.record_stage_io = bool(record_stage_io)
        self.last_stage_io: StageIO | None = None

    def run_stage(
        self,
        state: RegistrationState,
        handler: Callable[[], Any],
        *,
        timeout_seconds: float | None = None,
    ) -> Any:
        capture = self.record_stage_io and self.runtime is not None
        contract = STAGE_CONTRACTS.get(state) if capture else None
        inputs = contract.capture_inputs(self.runtime) if contract is not None else None
        try:
            return RegistrationStage(
                state,
                lambda _context: handler(),
                timeout_seconds=timeout_seconds,
            ).run(self.context, self.machine)
        finally:
            if contract is not None:
                self.last_stage_io = StageIO(
                    stage=state,
                    inputs=inputs,
                    outputs=contract.capture_outputs(self.runtime),
                )


__all__ = [
    "RegistrationAbort",
    "RegistrationStageRunner",
]
