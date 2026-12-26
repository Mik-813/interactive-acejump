"""Stands in for daemon/client.py; HINTS_TEST_DIR/scenario selects its behaviour."""
import json
import os
import signal
import sys
import time

DIR = os.environ["HINTS_TEST_DIR"]
MODE = sys.argv[2]
PID = os.getpid()


def log(*parts):
    with open(os.path.join(DIR, "client.log"), "a") as f:
        f.write(" ".join(map(str, (PID, MODE, *parts))) + "\n")


def out(obj):
    print(json.dumps(obj), flush=True)


def scan(name="HEADLESS-1", labels=("s",), count=1, done=True):
    items = [
        {"id": i, "line_id": i, "label": lbl, "rect": [90, 90 + 40 * i, 90, 20], "cx": 100, "cy": 100 + 40 * i}
        for i, lbl in enumerate(labels)
    ]
    return {
        "kind": MODE,
        "session_id": PID,
        "monitor": {"name": name, "w": 1920, "h": 1080},
        "monitor_count": count,
        "done": done,
        "items": items,
        "lines": [{"id": i["id"], "rect": i["rect"], "word_ids": [i["id"]]} for i in items],
    }


def main():
    with open(os.path.join(DIR, "scenario")) as f:
        scenario = f.read().strip()
    log("start")
    if scenario == "silent":
        pass
    elif scenario == "exit":
        return
    elif scenario == "error":
        out({"kind": "error", "message": "specific reason"})
        return
    elif scenario == "starting":
        out({"event": "starting"})
    elif scenario == "exit_after":
        out(scan())
        time.sleep(1)
        return
    elif scenario == "empty_then_silent":
        out(scan(labels=(), count=2, done=False))
    elif scenario == "empty_then_scan_done":
        out(scan(labels=(), count=2, done=False))
        out({"event": "scan_done", "session_id": PID, "done": True})
    elif scenario == "partial":
        out(scan(count=2, done=False))
    elif scenario == "gone":
        out(scan(name="GONE-1"))
    elif scenario == "gone_first":
        out(scan(name="GONE-1", labels=("a",), count=2, done=False))
        out(scan(labels=("s",), count=2))
    elif scenario == "second_screen":
        out(scan(name=os.environ["HINTS_TEST_SECOND"]))
    elif scenario == "two_letter":
        out(scan(labels=("ss", "sa")))
    elif scenario == "two_words":
        out(scan(labels=("l", "s", "d")))
    elif scenario == "empty_ocr":
        out(scan())
        out({"event": "ocr", "session_id": PID, "monitor": "HEADLESS-1", "lines": {"0": {"text": "", "words": {}}}})
    elif scenario == "failed_ocr":
        out(scan())
        out({"event": "ocr", "session_id": PID, "monitor": "HEADLESS-1", "lines": {}, "failed": [0]})
    elif scenario == "late_output":
        def late(*_):
            out(scan(labels=("old",)))
            sys.exit(0)

        signal.signal(signal.SIGTERM, late)
        out(scan(labels=(), count=2, done=False))
        time.sleep(10)
    else:
        out(scan())
    for line in sys.stdin:
        log("in", line.strip())
        if line.strip() == "quit":
            break
    log("end")


main()
