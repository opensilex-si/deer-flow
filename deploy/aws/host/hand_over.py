#!/usr/bin/env python3
"""hand_over.py [directory] — serve the new users' credential files on 127.0.0.1:8099.

The operator forwards the port, saves a file (GET /<name>), then deletes it
(DELETE /<name>). Only credential files of added users are reachable, and the
request log holds their names, never their content.
"""

import re
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = 8099
NAME = re.compile(r"/(user_initial_credentials_[0-9a-f]+\.txt)")


def serve(directory: Path, port: int = PORT) -> ThreadingHTTPServer:
    class Files(BaseHTTPRequestHandler):
        def _file(self) -> Path | None:
            match = NAME.fullmatch(self.path)
            path = directory / match.group(1) if match else None
            if path is None or path.is_symlink() or not path.is_file():
                self.send_error(404)
                return None
            return path

        def do_GET(self):
            if path := self._file():
                content = path.read_bytes()
                self.send_response(200)
                self.send_header("Content-Length", str(len(content)))
                self.end_headers()
                self.wfile.write(content)

        def do_DELETE(self):
            if path := self._file():
                path.unlink()
                self.send_response(204)
                self.end_headers()

    return ThreadingHTTPServer(("127.0.0.1", port), Files)


if __name__ == "__main__":
    home = Path(sys.argv[1] if len(sys.argv) > 1 else "/data/deer-flow")
    with serve(home) as server:
        print(f"serving credential files from {home} on 127.0.0.1:{server.server_port}; Ctrl-C to stop", flush=True)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
