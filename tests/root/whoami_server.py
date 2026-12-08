"""A minimal stdio MCP server, standard library only, that reports who it runs
as. Run with the system's python3 by the account it reports on, which cannot
read the test runner's environment."""
import json
import os
import subprocess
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
        facts = {"cwd": os.getcwd(), "env": dict(os.environ)}
        if os.name == "nt":
            facts["sid"] = subprocess.run(["whoami", "/user", "/fo", "csv", "/nh"],
                                          capture_output=True, text=True).stdout.strip()
        else:
            facts.update(uid=os.getuid(), gid=os.getgid(), groups=os.getgroups())
        result = {"content": [{"type": "text", "text": json.dumps(facts)}]}
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
