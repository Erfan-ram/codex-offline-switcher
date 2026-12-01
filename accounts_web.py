"""Loopback HTTP interface for the local Codex Accounts store."""

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile
from threading import Lock, Thread
import webbrowser

import codex_accounts as accounts


WEB = Path(__file__).with_name("web")
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
}
MAX_UPLOAD = 32 * 1024 * 1024


def active_credentials():
    try:
        return accounts.read_active()[1]
    except (OSError, ValueError):
        return None


def dashboard():
    active = active_credentials()
    fingerprint = accounts.identity(active) if active else None
    active_email, active_plan = accounts.credential_labels(active) if active else ("", "")
    active_name = None
    profiles = []
    for name, saved_fingerprint in sorted(accounts.profile_ids().items()):
        is_active = fingerprint == saved_fingerprint
        if is_active:
            active_name = name
            email, plan = active_email, active_plan
        else:
            try:
                email, plan = accounts.credential_labels(accounts.read_saved(name))
            except (OSError, ValueError):
                email, plan = "", ""
        profiles.append({"name": name, "email": email, "plan": plan, "active": is_active})
    return {"profiles": profiles, "active": {
        "name": active_name, "email": active_email, "plan": active_plan
    } if active else None}


def quota_for(name):
    fingerprint = accounts.profile_ids().get(name)
    if fingerprint is None:
        raise ValueError("This profile is no longer saved.")
    quota = accounts.account_quota(name, fingerprint, active_credentials())
    if "error" in quota:
        return quota
    result = {"credits": quota["credits"]}
    for key in ("five_hour", "weekly"):
        window = quota[key] or {}
        used = window.get("used_percent")
        reset = window.get("reset_at")
        result[key] = {
            "remaining": 100 - min(100, max(0, used))
            if type(used) is int or (type(used) is float and math.isfinite(used)) else None,
            "reset": reset if type(reset) is int and 0 < reset < 253402300799 else None,
        }
    return result


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, port):
        super().__init__(("127.0.0.1", port), DashboardHandler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"
        self.token = secrets.token_urlsafe(32)
        self.actions = Lock()

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(15)
        return connection, address


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def respond(self, status, content_type, size, download=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         "default-src 'none'; script-src 'self'; style-src 'self'; "
                         "connect-src 'self'; img-src 'self' data:; "
                         "base-uri 'none'; frame-ancestors 'none'; form-action 'none'")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{download}"')
        self.end_headers()

    def send_json(self, payload, status=HTTPStatus.OK):
        body = json.dumps(payload).encode()
        self.respond(status, "application/json", len(body))
        self.wfile.write(body)

    def authorized(self, *, post=False, api=False):
        allowed = self.headers.get("Host") == self.server.host
        if api:
            token = self.headers.get("X-Codex-Token", "")
            allowed = allowed and secrets.compare_digest(token.encode(), self.server.token.encode())
        if post:
            allowed = allowed and self.headers.get("Origin") == self.server.origin
        if not allowed:
            self.send_json({"error": "Open the dashboard from the local URL printed by Codex Accounts."},
                           HTTPStatus.FORBIDDEN)
        return allowed

    def do_GET(self):
        if not self.authorized(api=self.path.startswith("/api/")):
            return
        if self.path in ASSETS:
            name, content_type = ASSETS[self.path]
            body = (WEB / name).read_bytes()
            if self.path == "/":
                body = body.replace(b"__CODEX_TOKEN__", self.server.token.encode())
            self.respond(HTTPStatus.OK, content_type, len(body))
            self.wfile.write(body)
        elif self.path == "/api/dashboard":
            try:
                self.send_json(dashboard())
            except (OSError, ValueError) as error:
                self.send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)
        else:
            self.send_json({"error": "Page not found."}, HTTPStatus.NOT_FOUND)

    def request_body(self, content_type, limit):
        if self.headers.get_content_type() != content_type:
            raise ValueError("The request uses an unexpected file or data format.")
        size = int(self.headers.get("Content-Length", 0))
        if not 0 < size <= limit:
            raise ValueError(f"Request size must be between 1 and {limit:,} bytes.")
        data = self.rfile.read(size)
        if len(data) != size:
            raise ValueError("The request was incomplete. Try again.")
        return data

    def do_POST(self):
        if not self.authorized(post=True, api=True):
            return
        try:
            if self.path == "/api/import":
                contents = self.request_body("application/zip", MAX_UPLOAD)
                name = self.headers.get("X-Profile-Name", "")
                with self.server.actions:
                    result = self.import_package(contents, name)
            else:
                body = json.loads(self.request_body("application/json", 4096))
                if not isinstance(body, dict) or not isinstance(body.get("name", ""), str):
                    raise ValueError("Enter a valid profile name.")
                name = body.get("name", "")
                if self.path == "/api/quota":
                    result = quota_for(name)
                else:
                    with self.server.actions:
                        if self.path == "/api/export":
                            self.download_package(name)
                            return
                        result = self.apply_action(name)
            self.send_json(result)
        except (BrokenPipeError, ConnectionResetError):
            return
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self.send_json({"error": str(error)}, HTTPStatus.BAD_REQUEST)

    def apply_action(self, name):
        if self.path == "/api/save":
            label = accounts.save_profile(name, accounts.read_active()[1])
            return {"message": f"Saved {label}."}
        if self.path == "/api/switch":
            return {"message": accounts.change_account(name, print, confirm=False)}
        if self.path == "/api/remove":
            return {"message": accounts.remove_profile(name, confirm=False)}
        if self.path == "/api/sign-out":
            return {"message": accounts.change_account(None, print, confirm=False)}
        raise ValueError("Unknown account action.")

    def import_package(self, contents, name):
        with tempfile.TemporaryDirectory(prefix="codex-import-") as directory:
            path = Path(directory) / "accounts.zip"
            accounts.write_private(path, contents)
            if name:
                saved = [accounts.save_profile(name, accounts.read_package(path))]
            else:
                saved = accounts.import_all(path)
        return {"message": f"Imported {len(saved)} profile{'s' if len(saved) != 1 else ''}."}

    def download_package(self, name):
        with tempfile.TemporaryDirectory(prefix="codex-export-") as directory:
            destination = Path(directory)
            path = accounts.export_active(destination, profile=name) if name else accounts.export_all(destination)
            filename = path.name if not name or accounts.valid_profile_name(name) else "codex-profile.zip"
            with path.open("rb") as package:
                self.respond(HTTPStatus.OK, "application/zip", path.stat().st_size, filename)
                shutil.copyfileobj(package, self.wfile)


def run_web(port=0, *, open_browser=True):
    if not 0 <= port <= 65535:
        raise ValueError("Choose a web port from 0 to 65535.")
    with DashboardServer(port) as server:
        print(f"Codex Accounts dashboard: {server.origin}", flush=True)
        print("Press Ctrl+C to stop the dashboard.", flush=True)
        if open_browser:
            # Start serving before the browser needs the page.
            Thread(target=webbrowser.open, args=(server.origin,), daemon=True).start()
        server.serve_forever()
