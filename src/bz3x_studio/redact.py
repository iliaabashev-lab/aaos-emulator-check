"""Секреты, которые не должны попасть в журналы и отчёты.

Ключ облака ассистента уходит в машину аргументом команды `am start`. Каждая команда визита
пишется в debug.jsonl, а текст ошибки попадает в отчёт, поэтому значение ключа регистрируется
здесь до отправки и везде заменяется звёздочками.
"""

from __future__ import annotations

_SECRETS: set[str] = set()
MASK = "***"


def register_secret(value: str) -> None:
    if len(value) >= 8:
        _SECRETS.add(value)


def redact(text: str) -> str:
    for secret in _SECRETS:
        if secret in text:
            text = text.replace(secret, MASK)
    return text
