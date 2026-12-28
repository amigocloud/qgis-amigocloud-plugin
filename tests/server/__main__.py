"""python3 -m tests.server: run the test API with demo data until Ctrl+C."""
import signal
import sys
import threading
import unittest

from . import TestServer
from .demo import seed


def main():
    done = threading.Event()
    for number in (signal.SIGINT, signal.SIGTERM):
        signal.signal(number, lambda *_: done.set())
    try:
        with TestServer(project_name="Demo project") as server:
            print("Link:        " + server.link)
            print("Token:       " + server.token)
            print("Read only:   " + server.token_for("READ"))
            print("User token:  " + server.user_token)
            for name, ds_id in seed(server).items():
                print("  dataset %d  %s" % (ds_id, name))
            print("Press Ctrl+C to stop.", flush=True)
            done.wait()
    except unittest.SkipTest as exc:
        sys.exit(str(exc))


main()
