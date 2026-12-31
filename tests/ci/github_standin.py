"""GitHub and releases.steerholm.ai, as `holm update` and the install scripts
reach them, serving a build of ours as the latest release.

Every released updater (0.1.0 – 0.1.2) is pinned to api.github.com and
github.com; later ones and the scripts, and the scripts themselves, go through
releases.steerholm.ai's redirects. So the only way to upgrade one to an
unreleased build the way a user will is to answer for those names. The CI job points them here through
/etc/hosts, and trusts this server's certificate through the system's store.

Serves, for one release tag (by the Host it was asked for):
  api.github.com
    /repos/steerholm/steerholm/releases/latest        the release, as JSON
    /repos/steerholm/steerholm/releases/tags/<tag>    the same
  github.com
    /steerholm/steerholm/releases/latest              redirect to its tag page
    /steerholm/steerholm/releases/tag/<tag>           the tag page (empty)
    /steerholm/steerholm/releases/download/<tag>/<f>  redirect to the file, as GitHub's
    /steerholm/steerholm/releases/latest/download/<f> redirect to .../download/<tag>/<f>
  release-assets.githubusercontent.com
    /<f>                                              a file of it
  releases.steerholm.ai, as its Cloudflare redirect rules do
    /download/latest/<f>     -> github.com/.../releases/latest/download/<f>
    /download/v<...>/<f>     -> github.com/.../releases/download/v<...>/<f>

Usage: github_standin.py --dir RELEASE_DIR --tag v9.9.9 --cert C --key K [--port 443]
"""
import argparse
import json
import ssl
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO = "steerholm/steerholm"
ASSETS = "release-assets.githubusercontent.com"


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

    gh = f"https://github.com/{REPO}/releases"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self._answer(body=True)

        def do_HEAD(self):
            self._answer(body=False)

        def _answer(self, body):
            self._body = body
            path = self.path.split("?")[0]
            host = (self.headers.get("Host") or "").split(":")[0]
            if host == "releases.steerholm.ai":
                if path.startswith("/download/latest/"):
                    return self._redirect(f"{gh}/latest/download/{path[len('/download/latest/'):]}")
                if path.startswith("/download/v"):
                    return self._redirect(f"{gh}{path}")
            elif path in (f"/repos/{REPO}/releases/latest", f"/repos/{REPO}/releases/tags/{args.tag}"):
                # Indented, as GitHub sends it: install.sh reads it line by line.
                return self._send(200, json.dumps(release, indent=2).encode(), "application/json")
            elif path == f"/{REPO}/releases/latest":
                return self._redirect(f"{gh}/tag/{args.tag}")
            elif path == f"/{REPO}/releases/tag/{args.tag}":
                return self._send(200, b"", "text/html")
            if host == ASSETS and path[1:] in files:
                return self._send(200, files[path[1:]].read_bytes(), "application/octet-stream")
            latest = f"/{REPO}/releases/latest/download/"
            if host == "github.com" and path.startswith(latest) and path[len(latest):] in files:
                return self._redirect(f"{gh}/download/{args.tag}/{path[len(latest):]}")
            tagged = f"/{REPO}/releases/download/{args.tag}/"
            if host == "github.com" and path.startswith(tagged) and path[len(tagged):] in files:
                return self._redirect(f"https://{ASSETS}/{path[len(tagged):]}")
            self._send(404, b'{"message": "Not Found"}', "application/json")

        def _redirect(self, location):
            self.send_response(302)
            self.send_header("Location", location)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def _send(self, status, body, kind):
            self.send_response(status)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            if self._body:
                self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", args.port), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(args.cert, args.key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.serve_forever()


if __name__ == "__main__":
    main()
