"""One request per systemd socket activation. No path or token logging."""
from http.server import BaseHTTPRequestHandler
import json
import os
import pwd
from pathlib import Path
import socket
import sys
import time


class Feed(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_GET(self):
        item = self.server.get(self.path) if self.path.startswith("/") else None
        if not item or (item["expires"] and item["expires"] <= time.time()):
            self.send_error(404)
            return
        profile = self.server["template"]
        profile["outbounds"][0]["settings"]["vnext"][0]["users"][0]["id"] = item["uid"]
        body = json.dumps(profile).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "private, no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


if __name__ == "__main__":
    data = Path("/etc/antizapret-vless/feed.json").read_bytes()
    nobody = pwd.getpwnam("nobody")
    os.setgroups([])
    os.setgid(nobody.pw_gid)
    os.setuid(nobody.pw_uid)
    with socket.socket(fileno=sys.stdin.fileno()) as conn:
        conn.settimeout(5)
        Feed(conn, ("127.0.0.1", 0), json.loads(data))
