"""A minimal stdio MCP server, standard library only, that reports who it runs
as. Run with the system's python3 by the account it reports on, which cannot
read the test runner's environment."""
import json
import os
import sys

for line in sys.stdin:
    request = json.loads(line)
    if "id" not in request:
        continue                                   # a notification
    method, result = request["method"], {}
    if method == "initialize":
        result = {"protocolVersion": request["params"]["protocolVersion"],
                  "capabilities": {"tools": {}}, "serverInfo": {"name": "whoami", "version": "1"}}
    elif method == "tools/list":
        result = {"tools": [{"name": "whoami", "inputSchema": {"type": "object"}}]}
    elif method == "tools/call":
        facts = {"uid": os.getuid(), "gid": os.getgid(), "groups": os.getgroups(),
                 "cwd": os.getcwd(), "env": dict(os.environ)}
        result = {"content": [{"type": "text", "text": json.dumps(facts)}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
