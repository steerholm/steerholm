"""GitHub, as the released `holm update` and install scripts reach it, serving a
build of ours as the latest release.

Every released updater (0.1.0 – 0.1.2) is pinned to api.github.com and
github.com, so the only way to upgrade one to an unreleased build the way a
user will is to answer for those names. The CI job points them here through
/etc/hosts, and trusts this server's certificate through the system's store.

Serves, for one release tag:
  /repos/steerholm/steerholm/releases/latest        the release, as JSON
  /repos/steerholm/steerholm/releases/tags/<tag>    the same
  /steerholm/steerholm/releases/download/<tag>/<f>  a file of it
  /steerholm/steerholm/releases/latest/download/<f> the same

Usage: github_standin.py --dir RELEASE_DIR --tag v9.9.9 --cert C --key K [--port 443]
"""
import argparse
import json
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = "steerholm/steerholm"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--dir", required=True, type=Path)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--cert", required=True)
    parser.add_argument("--key", required=True)
    parser.add_argument("--port", type=int, default=443)
    args = parser.parse_args()
    files = {p.name: p for p in args.dir.iterdir() if p.is_file()}
    release = {
        "tag_name": args.tag,
        "assets": [{"name": name,
                    "browser_download_url": f"https://github.com/{REPO}/releases/download/{args.tag}/{name}"}
                   for name in sorted(files)],
    }

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = self.path.split("?")[0]
            if path in (f"/repos/{REPO}/releases/latest", f"/repos/{REPO}/releases/tags/{args.tag}"):
                # Indented, as GitHub sends it: install.sh reads it line by line.
                return self._send(200, json.dumps(release, indent=2).encode(), "application/json")
            for prefix in (f"/{REPO}/releases/download/{args.tag}/", f"/{REPO}/releases/latest/download/"):
                if path.startswith(prefix) and path[len(prefix):] in files:
                    return self._send(200, files[path[len(prefix):]].read_bytes(),
                                      "application/octet-stream")
            self._send(404, b'{"message": "Not Found"}', "application/json")

        def _send(self, status, body, kind):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(args.cert, args.key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
