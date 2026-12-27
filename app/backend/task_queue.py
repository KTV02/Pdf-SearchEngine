import collections
import contextlib
import logging
import queue
import threading
import time

logger = logging.getLogger(__name__)

# A waiting backup asks all long tasks for a break at the same time. If one of them
# cannot stop, the others go on working for a while before the backup asks again.
BACKUP_ASK_SECONDS = 10 * 60
BACKUP_ASK_INTERVAL_SECONDS = 40 * 60
BACKUP_POLL_SECONDS = 1


class ReadingLock:
    """
    The lock of an index for a short read. It never waits. It is also free while a task
    has the index but is at rest. The task then goes on after the read.
    """

    def __init__(self, manager, index_name):
        self._manager, self._index_name = manager, index_name
        self._lock = manager.get_lock(index_name)
        self._beside_a_task = False

    def acquire(self, blocking=False):
        if blocking:
            raise ValueError("A reading lock never waits")
        self._beside_a_task = self._manager._start_reading(self._index_name)
        return self._beside_a_task or self._lock.acquire(blocking=False)

    def release(self):
        if self._beside_a_task:
            self._manager._end_reading(self._index_name)
        else:
            self._lock.release()


class TaskQueueManager:
    def __init__(self):
        self.queues = {}  # index_name -> Queue
        self.locks = {}   # index_name -> Lock
        self.threads = {}  # index_name -> Thread
        self.manager_lock = threading.Lock()
        self._changed = threading.Condition()  # guards the fields below
        self._resting = collections.Counter()  # index_name -> open `at_rest` blocks
        self._saved = collections.Counter()  # index_name -> those of them without unsaved work
        self._readers = collections.Counter()  # index_name -> reads beside a resting task
        self._backup_asks = False
        self._backup_runs = False

    def _ensure_queue(self, index_name):
        with self.manager_lock:
            if index_name in self.queues:
                return

            index_queue, lock = queue.Queue(), threading.Lock()
            thread = threading.Thread(target=self._worker, args=(index_name, index_queue, lock), daemon=True)
            # If this fails, the next attempt starts from scratch.
            thread.start()
            self.locks[index_name] = lock
            self.threads[index_name] = thread
            self.queues[index_name] = index_queue

    def get_lock(self, index_name):
        self._ensure_queue(index_name)
        return self.locks[index_name]

    def enqueue(self, index_name, task_func, *args, **kwargs):
        self._ensure_queue(index_name)
        self.queues[index_name].put((task_func, args, kwargs))

    def _worker(self, index_name, q, lock):
        while True:
            try:
                task_func, args, kwargs = q.get()
                with lock:
                    task_func(*args, **kwargs)
            except Exception as e:
                logger.error(f"Task execution failed for index '{index_name}': {e}", exc_info=True)
            finally:
                q.task_done()

    # A task can hold the lock of its index for days, for example a large cloud sync.
    # Backups and short reads need not wait that long: the task says when the files of
    # the index fit together, and they use these files then as if they had the lock.

    @contextlib.contextmanager
    def at_rest(self, index_name, saved=True):
        """
        For a task of this index: in this block it changes nothing in the folder of the
        index, so others can read it. If all its work is saved, a backup is possible, too.
        The block ends after the reads and the backup that started meanwhile.
        """
        if threading.current_thread() is not self.threads.get(index_name):
            yield  # Not a task of this index, so it cannot speak for its files.
            return
        states = [self._resting, self._saved] if saved else [self._resting]
        with self._changed:
            for state in states:
                state[index_name] += 1
            self._changed.notify_all()
        try:
            yield
        finally:
            with self._changed:
                for state in states:
                    state[index_name] -= 1
                self._changed.wait_for(
                    lambda: not self._readers[index_name] and not (saved and self._backup_runs))

    def reading_lock(self, index_name):
        """For a short read during which the index must not change."""
        return ReadingLock(self, index_name)

    def _start_reading(self, index_name):
        with self._changed:
            if not self._resting[index_name]:
                return False
            self._readers[index_name] += 1
            return True

    def _end_reading(self, index_name):
        with self._changed:
            self._readers[index_name] -= 1
            self._changed.notify_all()

    def backup_asks(self):
        """Whether a long task should save its work and call `let_backup_run`."""
        return self._backup_asks

    def let_backup_run(self, index_name):
        """For a task of this index. Its files must fit together."""
        with self.at_rest(index_name), self._changed:
            self._changed.wait_for(lambda: not self._backup_asks)

    def _set_backup_state(self, asks, runs):
        self._backup_asks, self._backup_runs = asks, runs
        self._changed.notify_all()

    @contextlib.contextmanager
    def all_at_rest(self, index_names):
        """For the backup: waits until no task changes one of these indexes, and keeps it so."""
        locks = {name: self.get_lock(name) for name in index_names}
        started = time.monotonic()
        with self._changed:
            try:
                while True:
                    held = [lock for lock in locks.values() if lock.acquire(blocking=False)]
                    if all(lock in held or self._saved[name] for name, lock in locks.items()):
                        break
                    # The other indexes stay usable while one is busy.
                    for lock in held:
                        lock.release()
                    waited = (time.monotonic() - started) % BACKUP_ASK_INTERVAL_SECONDS
                    self._set_backup_state(asks=waited < BACKUP_ASK_SECONDS, runs=False)
                    self._changed.wait(BACKUP_POLL_SECONDS)
            except BaseException:
                self._set_backup_state(asks=False, runs=False)
                raise
            self._set_backup_state(asks=False, runs=True)
        try:
            yield
        finally:
            for lock in held:
                lock.release()
            with self._changed:
                self._set_backup_state(asks=False, runs=False)
