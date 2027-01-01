"""Record one failure against a fresh state directory without pre-creating the schema."""
import sys
import json

sys.dont_write_bytecode = True
sys.path.insert(0, sys.argv[1])
from tool_first.mcp_proxy import McpGateStore

store = McpGateStore(sys.argv[2], server_id="cold-start", failure_limit=100)
print(json.dumps(store.record(store.key("tool", {"a": 1}), "failure")))
