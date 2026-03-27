from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable
import traceback

from PyQt5.QtCore import QObject, QThread, pyqtSignal


ProgressCallback = Callable[[int, str], None]


class TaskWorker(QObject):
    progress = pyqtSignal(int, str)
    finished = pyqtSignal(object)
    failed = pyqtSignal(str)

    def __init__(self, task: Callable[..., Any], kwargs: dict[str, Any] | None = None) -> None:
        super().__init__()
        self.task = task
        self.kwargs = dict(kwargs or {})

    def run(self) -> None:
        try:
            result = self.task(progress_callback=self.report_progress, **self.kwargs)
        except Exception as exc:  # pragma: no cover - surfaced in GUI
            message = f"{exc}"
            if not message.strip():
                message = traceback.format_exc().strip()
            self.failed.emit(message)
            return
        self.finished.emit(result)

    def report_progress(self, percent: int, message: str = "") -> None:
        self.progress.emit(max(0, min(100, int(percent))), str(message))


@dataclass
class TaskHandle:
    thread: QThread
    worker: TaskWorker

