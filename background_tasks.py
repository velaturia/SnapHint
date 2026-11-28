from __future__ import annotations

from PySide6.QtCore import QCoreApplication, QObject, QThread, Qt, Signal, Slot


class BackgroundTasks(QObject):
    """Own running Qt threads independently of the windows that display their results."""

    idle = Signal()

    def __init__(self, app: QCoreApplication) -> None:
        super().__init__(app)
        self._running: set[QThread] = set()

    @property
    def busy(self) -> bool:
        return bool(self._running)

    def start(
        self, worker: QThread, priority: QThread.Priority = QThread.Priority.InheritPriority
    ) -> None:
        worker.setParent(self)
        self._running.add(worker)
        worker.finished.connect(self._release, Qt.ConnectionType.QueuedConnection)
        worker.start(priority)

    @Slot()
    def _release(self) -> None:
        worker = self.sender()
        self._running.discard(worker)
        worker.deleteLater()
        if not self._running:
            self.idle.emit()


def background_tasks() -> BackgroundTasks:
    app = QCoreApplication.instance()
    tasks = app.findChild(BackgroundTasks)
    if tasks is None:
        tasks = BackgroundTasks(app)
    return tasks
