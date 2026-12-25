"""Исполнитель манифеста: шаги по порядку, журнал до и после действия, откат при сбое.

Состояния шага идут по TRANSITIONS из контракта: PLANNED -> INTENT_LOGGED ->
APPLYING -> APPLIED -> VERIFIED. Повторный запуск после обрыва продолжает с того
же состояния: действия идемпотентны, поэтому шаг в APPLYING выполняется заново.

Ошибка команды или расхождение при проверке пишется как FAILED, и все начатые
шаги откатываются в обратном порядке. Исключение: необязательный шаг, после
которого состояние в машине осталось прежним, пишется как SKIPPED и прогон идёт
дальше; если у него есть запасной шаг, выполняется запасной. Пропажа связи
ставит запись на паузу. Сторожевой таймер может потребовать отката (двукратный
перезапуск SystemUI, CarService и т. п.).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Literal

from bz3x_studio.contracts.rollback_manifest import RollbackManifest, StepState, WalStep
from bz3x_studio.orchestrator.actions import (
    SUPPORTED_KINDS,
    ActionContext,
    ActionError,
    Device,
    DeviceLost,
    UnsupportedAction,
    apply_action,
    describe_action,
    verify_action,
)
from bz3x_studio.orchestrator.journal import WalJournal

# Причина остановиться перед следующим шагом (машина засыпает и т. п.) или None.
# Сторожевой таймер вместо паузы может бросить RollbackRequired.
Guard = Callable[[], str | None]
# Проверка после пробных шагов: True, если машина работает нормально.
CanaryCheck = Callable[[tuple[WalStep, ...]], bool]

_ROLLBACK_STATES = frozenset({StepState.FAILED, StepState.COMPENSATING, StepState.COMPENSATED})
_DONE = frozenset({StepState.VERIFIED, StepState.SKIPPED})

STATE_LABELS: dict[StepState, str] = {
    StepState.PLANNED: "не начат",
    StepState.INTENT_LOGGED: "начат",
    StepState.APPLYING: "пишется",
    StepState.APPLIED: "записан",
    StepState.VERIFIED: "проверен",
    StepState.FAILED: "сбой",
    StepState.COMPENSATING: "откатывается",
    StepState.COMPENSATED: "откачен",
    StepState.SKIPPED: "пропущен",
}


class ExecutionError(RuntimeError):
    """Запись или откат не могут продолжаться без оператора."""


class RollbackLinkLost(ExecutionError, DeviceLost):
    """Связь пропала посреди отката: журнал цел, повтор продолжит с того же шага."""


class RollbackRequired(RuntimeError):
    """Сторожевой таймер увидел сбой системы: всё сделанное откатывается."""


Outcome = Literal["applied", "paused", "rolled_back"]


@dataclass(frozen=True, slots=True)
class RunResult:
    outcome: Outcome
    verified: tuple[int, ...] = ()
    failed_step: int | None = None
    reason: str | None = None
    compensated: tuple[int, ...] = ()
    skipped: tuple[tuple[int, str], ...] = field(default_factory=tuple)


@dataclass(frozen=True, slots=True)
class _StepOutcome:
    kind: Literal["verified", "skipped", "failed"]
    detail: str = ""


def _no_pause() -> str | None:
    return None


def _canary_accepted(_: tuple[WalStep, ...]) -> bool:
    return True


class Executor:
    def __init__(
        self,
        manifest: RollbackManifest,
        journal: WalJournal,
        device: Device | ActionContext,
        *,
        guard: Guard = _no_pause,
        canary_ok: CanaryCheck = _canary_accepted,
        notify: Callable[[str], None] = print,
    ) -> None:
        self._manifest = manifest
        self._journal = journal
        self._ctx = device if isinstance(device, ActionContext) else ActionContext(device)
        self._guard = guard
        self._canary_ok = canary_ok
        self._notify = notify

    def check_supported(self) -> None:
        """До первой записи: каждое действие и каждая компенсация исполнимы."""
        kinds = {step.action.kind for step in self._manifest.steps}
        kinds |= {step.compensation.kind for step in self._manifest.steps}
        missing = sorted(kinds - SUPPORTED_KINDS)
        if missing:
            raise UnsupportedAction("исполнитель не выполняет действия: " + ", ".join(missing))

    def _skipped(self) -> tuple[tuple[int, str], ...]:
        details = {
            record.step_seq: record.detail or ""
            for record in self._journal.records
            if record.state is StepState.SKIPPED
        }
        return tuple(sorted(details.items()))

    def _rolled_back(self, verified: list[int], reason: str, failed: int | None) -> RunResult:
        compensated = self.rollback()
        return RunResult(
            "rolled_back",
            tuple(verified),
            failed_step=failed,
            reason=reason,
            compensated=compensated,
            skipped=self._skipped(),
        )

    def apply(self) -> RunResult:
        self.check_supported()
        states = self._journal.states
        started_rollback = sorted(seq for seq, st in states.items() if st in _ROLLBACK_STATES)
        if started_rollback:
            raise ExecutionError(
                f"По журналу уже идёт откат (шаги {started_rollback}). "
                "Запись не продолжается: допишите откат командой rollback."
            )
        canary = tuple(step for step in self._manifest.steps if step.canary)
        verified: list[int] = []
        total = len(self._manifest.steps)
        for step in self._manifest.steps:
            state = self._journal.state(step.seq)
            if state in _DONE:
                continue
            if step.fallback_of is not None:
                primary = self._journal.state(step.fallback_of)
                if primary is StepState.VERIFIED and state in (
                    StepState.PLANNED,
                    StepState.INTENT_LOGGED,
                ):
                    detail = f"не нужен: основной шаг {step.fallback_of} прошёл"
                    self._journal.append(step.seq, StepState.SKIPPED, detail=detail)
                    continue
            if canary and not step.canary and state is StepState.PLANNED:
                try:
                    accepted = self._canary_ok(canary)
                except RollbackRequired as exc:
                    return self._rolled_back(verified, str(exc), None)
                except DeviceLost as exc:
                    return RunResult(
                        "paused",
                        tuple(verified),
                        reason=f"Связь с машиной пропала после пробных шагов: {exc}.",
                        skipped=self._skipped(),
                    )
                if not accepted:
                    return self._rolled_back(verified, "пробные шаги не прошли проверку", None)
                canary = ()
            try:
                reason = self._guard()
            except RollbackRequired as exc:
                self._notify(f"Сторожевой таймер: {exc}. Откатываю сделанное ...")
                return self._rolled_back(verified, str(exc), None)
            if reason is not None:
                return RunResult("paused", tuple(verified), reason=reason, skipped=self._skipped())
            self._notify(f"Шаг {step.seq}/{total}: {describe_action(step.action)}")
            try:
                outcome = self._run_step(step)
            except DeviceLost as exc:
                return RunResult(
                    "paused",
                    tuple(verified),
                    reason=f"Связь с машиной пропала: {exc}. Подключите машину и повторите.",
                    skipped=self._skipped(),
                )
            if outcome.kind == "failed":
                self._notify(f"Шаг {step.seq} не прошёл: {outcome.detail}. Откатываю сделанное ...")
                return self._rolled_back(verified, outcome.detail, step.seq)
            if outcome.kind == "skipped":
                self._notify(f"Шаг {step.seq} пропущен: {outcome.detail}")
                continue
            verified.append(step.seq)
        return RunResult("applied", tuple(verified), skipped=self._skipped())

    def _unchanged(self, step: WalStep) -> bool:
        """Машина в исходном состоянии цели шага: компенсация уже выполнена сама собой."""
        try:
            return verify_action(self._ctx, step.compensation) is None
        except DeviceLost:
            raise
        except ActionError:
            return False

    def _run_step(self, step: WalStep) -> _StepOutcome:
        journal = self._journal
        state = journal.state(step.seq)
        if state is StepState.PLANNED:
            journal.append(step.seq, StepState.INTENT_LOGGED)
            state = StepState.INTENT_LOGGED
        if state is StepState.INTENT_LOGGED:
            journal.append(step.seq, StepState.APPLYING)
            state = StepState.APPLYING
        try:
            if state is StepState.APPLYING:
                apply_action(self._ctx, step.action)
                journal.append(step.seq, StepState.APPLIED)
            mismatch = verify_action(self._ctx, step.action)
        except DeviceLost:
            raise
        except ActionError as exc:
            if step.optional and self._unchanged(step):
                detail = f"машина отказала, состояние прежнее: {exc}"
                journal.append(step.seq, StepState.SKIPPED, detail=detail)
                return _StepOutcome("skipped", detail)
            journal.append(step.seq, StepState.FAILED, detail=str(exc))
            return _StepOutcome("failed", str(exc))
        if mismatch is None:
            journal.append(step.seq, StepState.VERIFIED)
            return _StepOutcome("verified")
        if step.optional and self._unchanged(step):
            detail = f"машина не приняла запись, состояние прежнее: {mismatch}"
            journal.append(step.seq, StepState.SKIPPED, detail=detail)
            return _StepOutcome("skipped", detail)
        journal.append(step.seq, StepState.FAILED, detail=mismatch)
        return _StepOutcome("failed", mismatch)

    def rollback(self) -> tuple[int, ...]:
        """Компенсирует начатые шаги в обратном порядке. Повторный запуск дописывает откат."""
        self.check_supported()
        compensated: list[int] = []
        for step in self._manifest.rollback_plan(self._journal.states):
            self._notify(f"Откат шага {step.seq}: {describe_action(step.compensation)}")
            self._journal.append(step.seq, StepState.COMPENSATING)
            try:
                # Сначала проверка: если запись не состоялась (отказ прав, обрыв до
                # команды), машина уже в исходном состоянии и писать ничего не нужно.
                mismatch = verify_action(self._ctx, step.compensation)
                if mismatch is not None:
                    apply_action(self._ctx, step.compensation)
                    mismatch = verify_action(self._ctx, step.compensation)
            except DeviceLost as exc:
                raise RollbackLinkLost(
                    f"Связь с машиной пропала на откате шага {step.seq}: {exc}. "
                    "Подключите машину и повторите откат."
                ) from exc
            except ActionError as exc:
                raise ExecutionError(f"Откат шага {step.seq} не выполнен: {exc}") from exc
            if mismatch is not None:
                raise ExecutionError(f"Откат шага {step.seq} не подтвердился: {mismatch}")
            self._journal.append(step.seq, StepState.COMPENSATED)
            compensated.append(step.seq)
        return tuple(compensated)
