"""Write only explicitly selected operational metadata."""

import json
import time
import uuid
from pathlib import Path


class Trace:
    def __init__(self, directory, action):
        self.id = uuid.uuid4().hex
        self.start = time.monotonic()
        self.path = None
        if directory is not None:
            directory = Path(directory)
            directory.mkdir(parents=True, exist_ok=True)
            self.path = directory / f"{self.id}.jsonl"
        self.emit("start", action=action)

    def emit(self, event, **data):
        if self.path is not None:
            row = {"run_id": self.id, "event": event, "ms": round(1000 * (time.monotonic() - self.start), 2), **data}
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(row, ensure_ascii=False) + "\n")

    def finish(self, result):
        self.emit("end", status=result["status"])
        return {**result, "run_id": self.id}
