#!/usr/bin/env python3
"""
Notification service for the charging page: checks every rule every CHECK_SECONDS and
sends through Apprise (e.g. Signal) when a rule fires. Chargers, rules and recipients are edited at /charging.
"""
import logging
import os
import signal
import threading

import charging
import push
from db import connect

CHECK_SECONDS = int(os.environ.get("CHECK_SECONDS", "20"))
log = logging.getLogger("notify")
stop = threading.Event()


def main():
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    conn = connect()
    log.info("checking rules every %ds", CHECK_SECONDS)
    while not stop.is_set():
        try:
            for rid, ok, text in charging.tick(conn):
                log.info("rule %s %s: %s", rid, "sent" if ok else "FAILED", text)
            for cid, topic, n in push.tick(conn):
                log.info("push %s to charger %s: %d device(s)", topic, cid, n)
        except Exception:
            log.exception("check failed")
        stop.wait(CHECK_SECONDS)
    log.info("stopped")


if __name__ == "__main__":
    main()
