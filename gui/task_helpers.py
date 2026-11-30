"""Tiny helper to run a function in a QgsTask and get the result back on the GUI thread."""

from qgis.core import QgsApplication, QgsTask


class FnTask(QgsTask):
    def __init__(self, description, fn, on_done):
        super().__init__(description, QgsTask.CanCancel)
        self._fn = fn
        self._on_done = on_done
        self.result = None
        self.error = None

    def run(self):
        try:
            self.result = self._fn(self)
            return True
        except Exception as e:   # never let an exception escape a QgsTask
            self.error = f"{type(e).__name__}: {e}" if not str(e) else str(e)
            return False

    def finished(self, ok):
        try:
            self._on_done(ok, self.result, self.error)
        except RuntimeError:
            pass   # the widget was deleted while the task was running


_RUNNING = set()


def run_task(description, fn, on_done, on_progress=None):
    """fn(task) runs in a worker thread; on_done(ok, result, error) on the GUI thread."""
    task = FnTask(description, fn, None)

    def done(ok, result, error):
        _RUNNING.discard(task)
        on_done(ok, result, error)

    task._on_done = done
    if on_progress is not None:
        task.progressChanged.connect(on_progress)
    _RUNNING.add(task)
    QgsApplication.taskManager().addTask(task)
    return task
