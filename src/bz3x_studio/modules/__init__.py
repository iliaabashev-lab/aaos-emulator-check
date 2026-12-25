"""Модули 2–4 и общий вид плана модуля для запуска в одну кнопку."""

from __future__ import annotations

from dataclasses import dataclass

from bz3x_studio.orchestrator.plan import PlannedStep

# Имена модулей в отчёте и вопросах оператору (ТЗ, раздел 4).
MODULE_TITLES = {
    "center": 'Модуль 1, экран 14,6"',
    "cluster": "Модуль 2, приборка",
    "voice": "Модуль 3, голос",
    "apps": "Модуль 4, приложения",
    "autonomy": "Слой автономности",
}


def size_text(value: int) -> str:
    """Размер для оператора: 5,02 ГиБ, 812,4 МиБ, 10 КиБ (запятая, как в русском тексте)."""
    if value >= 1024**3:
        text = f"{value / 1024**3:.2f} ГиБ"
    elif value >= 1024**2:
        text = f"{value / 1024**2:.1f} МиБ"
    else:
        text = f"{max(1, round(value / 1024))} КиБ"
    return text.replace(".", ",")


@dataclass(frozen=True, slots=True)
class ModulePlan:
    """План одного модуля. skipped: модуль не пишет ничего, причина для отчёта.

    problems: план расходится с машиной, запись этого модуля запрещена.
    """

    module: str
    title: str
    steps: tuple[PlannedStep, ...] = ()
    notes: tuple[str, ...] = ()
    problems: tuple[str, ...] = ()
    skipped: str | None = None
