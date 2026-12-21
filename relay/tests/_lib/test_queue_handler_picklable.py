import logging
import multiprocessing
import queue
import threading

from _lib.file_logging import PicklableQueueHandler


def test_record_with_unpicklable_extra_crosses_queue():
    q = multiprocessing.get_context("spawn").Queue(-1)
    log = logging.getLogger("t.picklable")
    log.propagate = False
    log.setLevel(logging.INFO)
    log.addHandler(PicklableQueueHandler(q))
    try:
        logging.LoggerAdapter(log, {"websocket": threading.RLock()}).info("connection open %s", 1)
        record = q.get(timeout=5)
    except queue.Empty:
        raise AssertionError("record was dropped")
    finally:
        log.handlers.clear()
    assert record.getMessage() == "connection open 1"
