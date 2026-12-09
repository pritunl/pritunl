from pritunl.helpers import *
from pritunl import logger

import threading
import collections

class CallQueue(object):
    def __init__(self, checker=None, maxsize=0):
        if checker is None:
            self._check = check_global_interrupt
        else:
            self._check = checker
        self._maxsize = maxsize
        self._close = False
        self._stop = False
        self._queue = collections.deque()
        self._lock = threading.Lock()
        self._not_empty = threading.Condition(self._lock)
        self._not_full = threading.Condition(self._lock)

    def put(self, func, *args, **kwargs):
        with self._lock:
            while self._maxsize > 0 and not self._stop and \
                    len(self._queue) >= self._maxsize:
                self._not_full.wait()

            if self._stop:
                return

            self._queue.append((func, args, kwargs))
            self._not_empty.notify()

    def size(self):
        return len(self._queue)

    def _get(self):
        with self._lock:
            while not self._queue:
                if self._close or self._stop:
                    return

                self._not_empty.wait()

            if self._stop:
                return

            item = self._queue.popleft()
            self._not_full.notify()
            return item

    def _thread(self):
        while not self._check():
            item = self._get()
            if not item:
                return

            func, args, kwargs = item
            try:
                func(*args, **kwargs)
            except:
                logger.exception('Error in queued called', 'callqueue')

    def start(self, threads=1):
        for _ in range(threads):
            thread = threading.Thread(name="CallQueue", target=self._thread)
            thread.daemon = True
            thread.start()

    def close(self):
        with self._lock:
            self._close = True
            self._not_empty.notify_all()

    def stop(self):
        with self._lock:
            self._stop = True
            self._not_empty.notify_all()
            self._not_full.notify_all()
