"""Serial job gate with pause-after-current and batch-order preservation."""
import threading


class ProcessingGate:
    def __init__(self):
        self._condition = threading.Condition()
        self._waiting = []
        self._pending = {}
        self._priority = []
        self.selected = None
        self._drain = set()
        self._owner = None
        self._paused = False
        self._reserved = False
        self._active = False

    def pause(self):
        with self._condition:
            self._paused = True

    def resume(self):
        with self._condition:
            self._paused = False
            self._condition.notify_all()

    def snapshot(self):
        with self._condition:
            return self._paused, self._active

    def safe_to_stop(self, workers):
        """Paused queue entries are persisted. Exports and active jobs must finish."""
        with self._condition:
            return (not self._active and not self._drain and
                    all(not worker.is_alive() or (self._paused and worker in self._waiting)
                        for worker in workers))

    def start(self, thread, ids=()):
        """Reserve queue order before the OS schedules the worker."""
        with self._condition:
            self._waiting.append(thread)
            self._pending[thread] = set(ids)
            try:
                thread.start()
            except Exception:
                self._waiting.remove(thread)
                del self._pending[thread]
                raise

    def drain_cancelled(self):
        """Let workers whose queued rows were cancelled exit even while paused."""
        with self._condition:
            self._drain.update(self._waiting)
            if self._owner:
                self._drain.add(self._owner)
            self._condition.notify_all()

    def prioritize(self, ids):
        """Install the committed priority order without disturbing the current turn."""
        with self._condition:
            self._priority = list(ids)
            self._condition.notify_all()

    def _next(self):
        for rid in self._priority:
            for thread in self._waiting:
                if rid in self._pending.get(thread, ()):
                    return thread, rid
        return self._waiting[0], None

    def __enter__(self):
        thread = threading.current_thread()
        with self._condition:
            if thread not in self._waiting:
                self._waiting.append(thread)
            while (self._reserved or self._next()[0] is not thread
                   or (self._paused and thread not in self._drain)):
                self._condition.wait()
            self._owner, self.selected = self._next()
            self._reserved = self._active = True
        return self

    def between_jobs(self, remaining):
        """Yield one turn while retaining the batch's original FIFO position."""
        with self._condition:
            self._pending[self._owner] = set(remaining)
            self._release()
            self.__enter__()

    def _release(self):
        self._owner = self.selected = None
        self._active = self._reserved = False
        self._condition.notify_all()

    def __exit__(self, exc_type, exc_value, traceback):
        with self._condition:
            self._drain.discard(self._owner)
            self._waiting.remove(self._owner)
            self._pending.pop(self._owner, None)
            self._release()
        return False
