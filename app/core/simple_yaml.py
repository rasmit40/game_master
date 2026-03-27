from __future__ import annotations

from typing import Any


def safe_load(text: str) -> dict[str, Any]:
    root: dict[str, Any] = {}
    stack: list[tuple[int, dict[str, Any]]] = [(-1, root)]

    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.strip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        line = raw_line.strip()
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()

        while stack and indent <= stack[-1][0]:
            stack.pop()
        current = stack[-1][1]

        if value == "":
            child: dict[str, Any] = {}
            current[key] = child
            stack.append((indent, child))
            continue
        current[key] = _coerce(value)
    return root


def safe_dump(payload: dict[str, Any]) -> str:
    lines: list[str] = []
    _write_mapping(lines, payload, indent=0)
    return "\n".join(lines) + "\n"


def _write_mapping(lines: list[str], payload: dict[str, Any], indent: int) -> None:
    prefix = " " * indent
    for key, value in payload.items():
        if isinstance(value, dict):
            lines.append(f"{prefix}{key}:")
            _write_mapping(lines, value, indent + 2)
        else:
            lines.append(f"{prefix}{key}: {value}")


def _coerce(value: str) -> Any:
    lowered = value.lower()
    if lowered in {"true", "false"}:
        return lowered == "true"
    if value.isdigit():
        return int(value)
    return value
