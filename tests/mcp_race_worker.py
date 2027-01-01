"""Synchronize a historical unprotected read while allowing transactional reads."""
from pathlib import Path
import json
import os
import sqlite3
import sys
import time

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
from tool_first.mcp_proxy import McpGateStore

flags = []
original_connect = sqlite3.connect


class Row:
    def __init__(self, value):
        self.value = value

    def fetchone(self):
        return self.value


class Connection(sqlite3.Connection):
    def execute(self, sql, parameters=()):
        cursor = super().execute(sql, parameters)
        if sql.startswith("SELECT failures,") and "failure_gates" in sql:
            value = cursor.fetchone()
            cursor.close()
            protected = self.in_transaction
            flags.append(protected)
            if not protected:
                folder = Path(sys.argv[3])
                (folder / f"ready-{os.getpid()}").write_text("ready", encoding="utf-8")
                deadline = time.monotonic() + 15
                while len(list(folder.glob("ready-*"))) != 2:
                    if time.monotonic() > deadline:
                        raise TimeoutError("The second process did not reach the read")
                    time.sleep(0.005)
            return Row(value)
        return cursor


def connect(*args, **kwargs):
    return original_connect(*args, **kwargs, factory=Connection)


sqlite3.connect = connect
store = McpGateStore(sys.argv[2], server_id="atomic-fixture")
result = store.record(store.key("check", {"value": 1}), "failure")
print(json.dumps({"result": result, "reads_in_transaction": flags}))
