"""Loopback HTTP interface for the local Codex Accounts store."""

from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import hashlib
import math
import os
from pathlib import Path
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from threading import Lock, Thread
import webbrowser
import zipfile
import uuid
import urllib.error

import codex_accounts as accounts
import auth_recovery
import app_updater

AUTH_REFRESH_STATE = {}


WEB = Path(__file__).with_name("web")
ASSETS = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/dashboard.css": ("dashboard.css", "text/css; charset=utf-8"),
    "/dashboard.js": ("dashboard.js", "text/javascript; charset=utf-8"),
    "/fonts/Vazirmatn-Variable.woff2": ("fonts/Vazirmatn-Variable.woff2", "font/woff2"),
}
MAX_UPLOAD = 32 * 1024 * 1024
ACTION_ERRORS = {
    "/api/dashboard": "بارگیری پروفایل‌ها از دیتابیس ممکن نشد.",
    "/api/export": "ساخت فایل خروجی ممکن نشد.",
    "/api/import": "فایل ZIP خوانده نشد. نوع فایل و سالم بودنش رو بررسی کن.",
    "/api/import-preview": "پیش‌نمایش ZIP ممکن نشد. نوع فایل و صحت اطلاعاتش را بررسی کن.",
    "/api/quota": "سهمیهٔ این پروفایل قابل دریافت نیست.",
    "/api/warmup": "درخواست وارم‌آپ انجام نشد. سهمیه و اعتبار ورود حساب را بررسی کن.",
    "/api/refresh-auth": "تازه‌سازی ورود انجام نشد؛ پروفایل حذف نشده است.",
    "/api/reset-options": "گرفتن فهرست اعتبارهای ریست ممکن نشد.",
    "/api/remove": "حذف پروفایل ممکن نشد.",
    "/api/save": "ذخیرهٔ حساب فعال ممکن نشد.",
    "/api/sign-out": "غیرفعال‌کردن حساب ممکن نشد.",
    "/api/switch": "تعویض حساب ممکن نشد.",
    "/api/terminal": "باز کردن ترمینال ممکن نشد. برنامهٔ ترمینال دستگاه رو بررسی کن.",
}
PROFILE_ERRORS = {
    "VS Code did not quit normally": "VS Code هنوز بسته نشده. ذخیرهٔ فایل‌ها رو کامل کن یا VS Code رو ببند و دوباره تلاش کن.",
    "Use 1–40 ASCII": "نام پروفایل باید ۱ تا ۴۰ کاراکتر انگلیسی باشه و با حرف یا عدد شروع بشه. خط تیره و زیرخط هم مجازن.",
    "That profile name belongs": "این نام قبلاً برای حساب دیگه‌ای استفاده شده.",
    "This account is already saved as ": "این حساب قبلاً با نام «{name}» ذخیره شده. همون نام رو وارد کن.",
    "No active auth.json": "اول در کدکس وارد حساب شو.",
    "No usable ChatGPT account credential": "اطلاعات ورود کدکس معتبر نیست.",
    "The configured credential store": "ذخیره‌سازی اطلاعات ورود کدکس باید روی فایل تنظیم شده باشه.",
    "Unknown profile": "این پروفایل پیدا نشد.",
    "That profile is no longer saved": "این پروفایل دیگه ذخیره نیست.",
    "Active authentication changed during": "حساب فعال حین عملیات تغییر کرد. صفحه را تازه کن و دوباره تلاش کن.",
    "Package SHA-256 does not match": "صحت اطلاعات ورود داخل فایل ZIP تأیید نشد.",
    "Close ": "کدکس، ChatGPT و VS Code رو ببند و دوباره تلاش کن.",
}


class DashboardError(ValueError):
    """Error with a localized user-facing message."""


def localized_error(error, path):
    if isinstance(error, (DashboardError, app_updater.UpdateError)):
        return str(error)
    reason = str(error)
    for prefix, message in PROFILE_ERRORS.items():
        if reason.startswith(prefix):
            return message.format(name=reason.removeprefix(prefix).partition(". Use that name")[0])
    print(f"{path}: {reason}", file=sys.stderr)
    if reason.startswith("Could not migrate profile"):
        return "انتقال پروفایل‌های قبلی به دیتابیس ممکن نشد. جزئیات در ترمینال ثبت شد."
    return ACTION_ERRORS.get(path, "انجام درخواست ممکن نشد.")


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


def profile_fingerprint(name):
    fingerprint = accounts.profile_ids().get(name)
    if fingerprint is None:
        raise DashboardError("این پروفایل دیگه ذخیره نیست.")
    return fingerprint


def quota_for(name, *, allow_refresh=True):
    fingerprint = profile_fingerprint(name)
    active = active_credentials()
    source = active if active and accounts.identity(active) == fingerprint else accounts.read_saved(name)
    quota = accounts.account_quota(name, fingerprint, active)
    if quota.get("error") == "Sign in again to check quota." and allow_refresh:
        try:
            refresh_saved_auth(name, expected=source)
        except auth_recovery.RecoveryError as error:
            return {"error": str(error), "auth_status": "login_required" if error.login_required else "refresh_unavailable",
                    "refresh_available": not error.login_required}
        return quota_for(name, allow_refresh=False)
    if "error" in quota:
        if quota["error"] == "Sign in again to check quota.":
            message = "ورود هنوز رد می‌شود (401)؛ نیاز به لاگین مجدد تأیید نشده است. اگر حساب فعال است، اجازه بده خود Codex ورودش را تازه کند."
            if not (active and accounts.identity(active) == fingerprint):
                AUTH_REFRESH_STATE[(str(accounts.store_path()), name)] = (hashlib.sha256(source).hexdigest(),
                    auth_recovery.RecoveryError(message), time.monotonic() + 60)
            return {"error": message,
                    "auth_status": "refresh_unavailable", "refresh_available": True}
        return {"error": "سهمیهٔ این حساب در دسترس نیست."}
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


def refresh_saved_auth(name, *, expected=None):
    try:
        with accounts.auth_state_lock():
            return _refresh_saved_auth_locked(name, expected=expected)
    except accounts.AuthStateLockError as error:
        raise auth_recovery.RecoveryError(str(error)) from None


def _refresh_saved_auth_locked(name, *, expected=None):
    before = accounts.read_saved(name)
    # Another caller may already have refreshed the snapshot since the failed read.
    if expected is not None and before != expected:
        return
    fingerprint = accounts.identity(before)
    key = (str(accounts.store_path()), name)
    digest = hashlib.sha256(before).hexdigest()
    cached = AUTH_REFRESH_STATE.get(key)
    active = active_credentials()
    is_active = active and accounts.identity(active) == fingerprint
    if not is_active and cached and cached[0] == digest and (cached[1].login_required or time.monotonic() < cached[2]):
        raise cached[1]
    if is_active:
        # A running desktop owns its token rotation. Only sync its latest snapshot.
        updated, error = active, None
    else:
        updated, error = auth_recovery.refreshed_copy(before)
    if accounts.identity(updated) != fingerprint:
        raise auth_recovery.RecoveryError("هویت پاسخ تازه‌سازی مطابق نبود؛ پروفایل اصلی حفظ شد.")
    if updated != before:
        # Retain rotated credentials even if a concurrent import prevents the DB update.
        accounts.publish(accounts.store_path() / "auth-refresh-backups", uuid.uuid4().hex,
                         lambda stage: accounts.write_files(stage, updated))
        with accounts.account_database(write=True) as db:
            latest = db.execute("SELECT auth FROM snapshots WHERE profile = ? ORDER BY id DESC LIMIT 1", (name,)).fetchone()
            if not latest or latest[0] != before:
                raise DashboardError("پروفایل حین تازه‌سازی تغییر کرد؛ برای جلوگیری از بازنویسی، عملیات متوقف شد.")
            accounts.save_profile_record(db, name, updated)
    if error:
        failure = error if isinstance(error, auth_recovery.RecoveryError) else auth_recovery.RecoveryError(str(error))
        AUTH_REFRESH_STATE[key] = (digest, failure, time.monotonic() + 60)
        raise failure
    AUTH_REFRESH_STATE.pop(key, None)


def refresh_auth_for(name):
    try:
        refresh_saved_auth(name)
    except auth_recovery.RecoveryError as error:
        raise DashboardError(str(error)) from None
    quota = quota_for(name, allow_refresh=False)
    if quota.get("error"):
        return {"message": "نسخهٔ ورود بررسی و نگهداری شد، اما سهمیه هنوز در دسترس نیست: " + quota["error"],
                "verified": False}
    return {"message": "ورود تازه شد و دسترسی به سهمیه تأیید شد؛ پروفایل و حساب فعال حفظ شدند.", "verified": True}


def warmup_for(name):
    """One web-search inference; report actual usage without chasing a percentage."""
    fingerprint = accounts.profile_ids().get(name)
    if fingerprint is None:
        raise DashboardError("این پروفایل پیدا نشد.")
    active = active_credentials()
    data = active if active and accounts.identity(active) == fingerprint else accounts.read_saved(name)
    tokens = json.loads(data)["tokens"]
    before = quota_for(name)
    initial = (before.get("five_hour") or {}).get("remaining")
    initial_reset = (before.get("five_hour") or {}).get("reset")
    if before.get("error") or not isinstance(initial, (int, float)):
        raise DashboardError("سهمیهٔ پنج‌ساعته قابل اندازه‌گیری نیست؛ برای جلوگیری از مصرف نامشخص، وارم‌آپ ارسال نشد.")
    if initial <= 0:
        raise DashboardError("سهمیهٔ پنج‌ساعته تمام شده؛ تا بازنشانی صبر کن.")
    result = warmup_request(tokens)
    after = quota_for(name)
    remaining = (after.get("five_hour") or {}).get("remaining")
    reset = (after.get("five_hour") or {}).get("reset")
    changed_window = initial_reset and reset and initial_reset != reset
    measured = isinstance(remaining, (int, float)) and not changed_window
    reached = measured and initial - remaining >= 1
    comparison = f"قبل {initial:g}٪، بعد {remaining:g}٪" if measured else "سهمیهٔ تازه قابل مقایسه نیست"
    search = "جست‌وجوی وب تأیید شد." if result["web_search"] else "اجرای جست‌وجوی وب تأیید نشد."
    outcome = "کاهش قابل مشاهده ثبت شد." if reached else "درصد فعلاً تغییر نکرده؛ درخواست دیگری ارسال نشد."
    return {"message": f"یک درخواست وارم‌آپ کامل شد. {search} ماندهٔ پنج‌ساعته: {comparison}. {outcome}",
            "requests": 1, "quota_decreased": bool(reached), "before": before, "after": after, **result}


def warmup_request(tokens):
    body = {"model": "gpt-6.2-sol", "instructions": "Perform one web search using official sources. Summarize the result in under 250 words. Do not perform additional searches.",
            "input": [{"role": "user", "content": [{"type": "input_text", "text":
                "Search python.org for the latest stable Python release and summarize its release date and main changes with a source link."}]}],
            "tools": [{"type": "web_search"}], "tool_choice": {"type": "web_search"},
            "store": False, "stream": True, "reasoning": {"effort": "low"}}
    request = urllib.request.Request("https://chatgpt.com/backend-api/codex/responses",
        data=json.dumps(body).encode(), headers={"Authorization": "Bearer " + tokens["access_token"],
        "ChatGPT-Account-Id": tokens["account_id"], "Content-Type": "application/json",
        "Accept": "text/event-stream"}, method="POST")
    try:
        deadline = time.monotonic() + 45
        size = 0
        searched = False
        with urllib.request.build_opener(accounts.NoRedirect()).open(request, timeout=15) as response:
            for line in response:
                size += len(line)
                if size > 1024 * 1024 or time.monotonic() > deadline:
                    break
                if not line.startswith(b"data: "):
                    continue
                event = json.loads(line[6:])
                item = event.get("item") or {}
                if item.get("type") == "web_search_call" and item.get("status") == "completed":
                    searched = True
                if event.get("type") == "response.completed":
                    response_data = event.get("response") or {}
                    searched = searched or any(item.get("type") == "web_search_call" and item.get("status") == "completed"
                        for item in response_data.get("output", []) if isinstance(item, dict))
                    usage = response_data.get("usage") or {}
                    return {"web_search": searched, "output_tokens": usage.get("output_tokens") if type(usage.get("output_tokens")) is int else None}
                if event.get("type") in ("response.failed", "response.incomplete", "error"):
                    raise DashboardError("سرویس وارم‌آپ را کامل نکرد؛ قبل از تلاش بعدی سهمیه را بررسی کن.")
    except urllib.error.HTTPError as error:
        error.close()
        if error.code == 401:
            raise DashboardError("ورود ذخیره‌شده رد شد (401). نسخهٔ تازهٔ ورود این حساب را ذخیره کن.") from None
        if error.code == 429:
            raise DashboardError("سرویس درخواست را محدود کرد (429). سهمیه و زمان بازنشانی را بررسی کن.") from None
        raise DashboardError(f"سرویس وارم‌آپ را نپذیرفت (HTTP {error.code}).") from None
    except DashboardError:
        raise
    except (OSError, ValueError):
        raise DashboardError("نتیجهٔ وارم‌آپ مشخص نشد؛ ممکن است سهمیه مصرف شده باشد. تکرار خودکار انجام نشد.") from None
    raise DashboardError("پایان موفق وارم‌آپ تأیید نشد؛ قبل از تلاش بعدی سهمیه را بررسی کن.")


def reset_options(name):
    tokens = accounts.usage_tokens(name, profile_fingerprint(name), active_credentials())
    result = accounts.fetch_usage("rate-limit-reset-credits", tokens)
    if not isinstance(result, dict) or not isinstance(result.get("credits"), list):
        raise DashboardError("فهرست اعتبارهای ریست از کدکس دریافت نشد.")
    credits = []
    for credit in result["credits"]:
        if not isinstance(credit, dict) or credit.get("status") != "available":
            continue
        credit_id = credit.get("id")
        if not isinstance(credit_id, str) or not credit_id.strip() or len(credit_id) > 256:
            continue
        credits.append({"id": credit_id, **{
            key: credit[key][:160] if isinstance(credit.get(key), str) else None
            for key in ("title", "expires_at")
        }})
    return {"credits": credits}


def consume_reset(name, request_id, credit_id=None):
    try:
        uuid.UUID(request_id)
    except (ValueError, TypeError, AttributeError):
        raise DashboardError("شناسهٔ درخواست ریست معتبر نیست.") from None
    tokens = accounts.usage_tokens(name, profile_fingerprint(name), active_credentials())
    payload = {"redeem_request_id": request_id}
    if credit_id is not None:
        if not isinstance(credit_id, str) or not credit_id.strip() or len(credit_id) > 256:
            raise DashboardError("اعتبار ریست معتبر نیست.")
        payload["credit_id"] = credit_id
    try:
        result = accounts.fetch_usage("rate-limit-reset-credits/consume", tokens, payload=payload)
    except urllib.error.HTTPError as error:
        if error.code == 401:
            raise DashboardError("برای ریست، دوباره وارد این حساب شو.") from None
        raise DashboardError("سرویس درخواست ریست را نپذیرفت. سهمیه را تازه‌سازی کن.") from None
    except (OSError, ValueError):
        raise DashboardError("نتیجهٔ ریست مشخص نشد. دوباره تأیید کن تا همان درخواست بدون مصرف تکراری بررسی شود.") from None
    messages = {
        "reset": "ریست انجام شد؛ سهمیه‌ها دوباره بررسی می‌شوند.",
        "already_redeemed": "این درخواست قبلاً انجام شده؛ سهمیه‌ها دوباره بررسی می‌شوند.",
        "no_credit": "اعتبار ریست قابل استفاده موجود نیست.",
        "nothing_to_reset": "در حال حاضر سهمیه‌ای برای ریست واجد شرایط نیست.",
    }
    code = result.get("code") if isinstance(result, dict) else None
    if code not in messages:
        raise DashboardError("پاسخ ریست شناخته نشد. قبل از درخواست تازه، سهمیه را بررسی کن.")
    return {"message": messages[code], "code": code}


def open_terminal():
    script = Path(__file__).with_name("codex_accounts.py").resolve()
    command = [sys.executable, str(script)]
    if sys.platform == "win32":
        cmd = str(Path(os.environ["SystemRoot"]) / "System32" / "cmd.exe")
        environment = {**os.environ, "CODEX_TERMINAL_PYTHON": command[0], "CODEX_TERMINAL_SCRIPT": command[1]}
        # cmd.exe parses its own command string. The paths expand inside double quotes.
        arguments = f'{subprocess.list2cmdline([cmd])} /d /v:off /s /k ""%CODEX_TERMINAL_PYTHON%" "%CODEX_TERMINAL_SCRIPT%""'
        subprocess.Popen(arguments, executable=cmd, cwd=script.parent, env=environment,
                         creationflags=subprocess.CREATE_NEW_CONSOLE)
    elif sys.platform == "darwin":
        directory = Path(tempfile.mkdtemp(prefix="codex-terminal-"))
        launcher = directory / "Codex Accounts.command"
        lines = ["#!/bin/sh", f"/bin/rm -f {shlex.quote(str(launcher))}",
                 f"/bin/rmdir {shlex.quote(str(directory))}", f"cd {shlex.quote(str(script.parent))} || exit 1"]
        if "CODEX_HOME" in os.environ:
            lines.append(f"export CODEX_HOME={shlex.quote(os.environ['CODEX_HOME'])}")
        lines.append("exec " + shlex.join(command))
        try:
            accounts.write_private(launcher, ("\n".join(lines) + "\n").encode())
            launcher.chmod(0o700)
            subprocess.run(["/usr/bin/open", "-a", "Terminal", str(launcher)], check=True, timeout=5)
        except (OSError, subprocess.SubprocessError):
            shutil.rmtree(directory, ignore_errors=True)
            raise
    elif sys.platform.startswith("linux"):
        for name, options in (
            ("x-terminal-emulator", ["-e"]), ("gnome-terminal", ["--"]),
            ("konsole", ["-e"]), ("xfce4-terminal", ["-x"]),
            ("mate-terminal", ["-x"]), ("alacritty", ["-e"]),
            ("kitty", []), ("foot", []), ("xterm", ["-e"]),
        ):
            executable = shutil.which(name)
            if executable:
                subprocess.Popen([executable, *options, *command], cwd=script.parent, start_new_session=True)
                return
        raise DashboardError("برنامهٔ ترمینال پیدا نشد. یک ترمینال نصب کن یا دستور python3 codex_accounts.py رو اجرا کن.")
    else:
        raise DashboardError("باز کردن مستقیم ترمینال در این سیستم‌عامل پشتیبانی نمی‌شه.")


class DashboardServer(ThreadingHTTPServer):
    def __init__(self, port):
        super().__init__(("127.0.0.1", port), DashboardHandler)
        self.host = f"127.0.0.1:{self.server_port}"
        self.origin = f"http://{self.host}"
        self.token = secrets.token_urlsafe(32)
        self.actions = Lock()
        self.restart_requested = False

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
                         "connect-src 'self'; img-src 'self' data:; font-src 'self'; "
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
            self.send_json({"error": "داشبورد رو از نشانی محلی که در ترمینال نمایش داده شده باز کن."},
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
                self.send_json({"error": localized_error(error, self.path)}, HTTPStatus.BAD_REQUEST)
        else:
            self.send_json({"error": "صفحه پیدا نشد."}, HTTPStatus.NOT_FOUND)

    def request_body(self, content_type, limit):
        if self.headers.get_content_type() != content_type:
            raise DashboardError("فرمت فایل یا دادهٔ ارسالی معتبر نیست.")
        size = int(self.headers.get("Content-Length", 0))
        if not 0 < size <= limit:
            raise DashboardError("حجم دادهٔ ارسالی خارج از محدودهٔ مجازه.")
        data = self.rfile.read(size)
        if len(data) != size:
            raise DashboardError("درخواست ناقص دریافت شد. دوباره تلاش کن.")
        return data

    def do_POST(self):
        if not self.authorized(post=True, api=True):
            return
        restart = False
        try:
            if self.path in ("/api/import", "/api/import-preview"):
                contents = self.request_body("application/zip", MAX_UPLOAD)
                name = self.headers.get("X-Profile-Name", "")
                if self.path == "/api/import-preview":
                    result = self.preview_package(contents)
                else:
                    with self.server.actions:
                        result = self.import_package(contents, name)
            else:
                body = json.loads(self.request_body("application/json", 4096))
                if not isinstance(body, dict) or not isinstance(body.get("name", ""), str):
                    raise DashboardError("نام معتبر برای پروفایل وارد کن.")
                name = body.get("name", "")
                if self.path == "/api/update/check":
                    result = app_updater.check(Path(accounts.__file__).resolve().parent)
                elif self.path == "/api/update/apply":
                    with self.server.actions:
                        if self.server.restart_requested:
                            raise DashboardError("نسخهٔ جدید نصب شده و برنامه در حال راه‌اندازی دوباره است.")
                        result = app_updater.apply(Path(accounts.__file__).resolve().parent, body.get("commit"))
                        restart = self.server.restart_requested = result["updated"]
                elif self.path == "/api/quota":
                    result = quota_for(name)
                elif self.path == "/api/reset-options":
                    result = reset_options(name)
                elif self.path == "/api/reset":
                    with self.server.actions:
                        result = consume_reset(name, body.get("request_id"), body.get("credit"))
                elif self.path == "/api/warmup":
                    with self.server.actions:
                        now = time.monotonic()
                        recent = getattr(self.server, "warmup_times", {})
                        if now - recent.get(name, -1000) < 60:
                            raise DashboardError("بین دو وارم‌آپ این حساب حداقل یک دقیقه صبر کن.")
                        recent[name] = now
                        self.server.warmup_times = recent
                        result = warmup_for(name)
                elif self.path == "/api/refresh-auth":
                    with self.server.actions:
                        result = refresh_auth_for(name)
                else:
                    with self.server.actions:
                        if self.path == "/api/export":
                            self.download_package(name)
                            return
                        auto_reopen = body.get("auto_reopen", True)
                        if type(auto_reopen) is not bool:
                            raise DashboardError("گزینهٔ بازکردن خودکار معتبر نیست.")
                        result = self.apply_action(name, auto_reopen=auto_reopen)
            self.send_json(result)
        except (BrokenPipeError, ConnectionResetError):
            return
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            self.send_json({"error": localized_error(error, self.path)}, HTTPStatus.BAD_REQUEST)
        finally:
            if restart:
                Thread(target=self.server.shutdown, daemon=True).start()

    def apply_action(self, name, *, auto_reopen=True):
        if self.path == "/api/save":
            label = accounts.save_profile(name, accounts.read_active()[1])
            return {"message": f"پروفایل «{label}» ذخیره شد."}
        if self.path == "/api/switch":
            result = accounts.change_account(name, print, confirm=False) if auto_reopen else accounts.change_account(name, print, confirm=False, auto_reopen=False)
            message = f"پروفایل «{name}» فعاله."
            if result.reopened:
                message += "\nبرای باز کردن دوبارهٔ این برنامه‌ها درخواست فرستاده شد: " + "، ".join(result.reopened)
            if result.restart_failed:
                message += "\nاین برنامه‌ها رو دستی باز کن: " + "، ".join(result.restart_failed)
            return {"message": message}
        if self.path == "/api/remove":
            accounts.remove_profile(name, confirm=False)
            return {"message": f"پروفایل «{name}» حذف شد. نسخهٔ بازیابی در پوشهٔ removed-profiles ذخیره شد."}
        if self.path == "/api/sign-out":
            accounts.change_account(None, print, confirm=False)
            return {"message": "حساب روی این دستگاه غیرفعال شد. برای فعال‌سازی دوباره، پروفایل را از فهرست انتخاب کن."}
        if self.path == "/api/terminal":
            open_terminal()
            return {"message": "ترمینال کدکس باز شد."}
        raise DashboardError("درخواست معتبر نیست.")

    def preview_package(self, contents):
        with tempfile.TemporaryDirectory(prefix="codex-preview-") as directory:
            path = Path(directory) / "accounts.zip"
            accounts.write_private(path, contents)
            try:
                with zipfile.ZipFile(path) as archive:
                    grouped = "profiles.json" in archive.namelist()
            except zipfile.BadZipFile:
                raise DashboardError("فایل ZIP معتبر نیست.") from None
            records = accounts.read_group(path) if grouped else {"": accounts.read_package(path)}
            existing = accounts.profile_ids()
            profiles = []
            for name, data in records.items():
                email, plan = accounts.credential_labels(data)
                fingerprint = accounts.identity(data)
                saved = next((label for label, value in existing.items() if value == fingerprint), None)
                profiles.append({"name": name, "email": email, "plan": plan, "existing": saved})
        return {"kind": "group" if grouped else "single", "profiles": profiles}

    def import_package(self, contents, name):
        with tempfile.TemporaryDirectory(prefix="codex-import-") as directory:
            path = Path(directory) / "accounts.zip"
            accounts.write_private(path, contents)
            try:
                with zipfile.ZipFile(path) as archive:
                    grouped = "profiles.json" in archive.namelist()
            except zipfile.BadZipFile:
                raise DashboardError("فایل انتخاب‌شده یک ZIP معتبر نیست.") from None
            if grouped:
                saved = accounts.import_all(path)
            else:
                if not name:
                    raise DashboardError("فایل تک‌پروفایل شناسایی شد. نام پروفایل را وارد کن.")
                saved = [accounts.save_profile(name, accounts.read_package(path))]
        return {"imported": len(saved), "kind": "group" if grouped else "single"}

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
        restart = server.restart_requested
        listening_port = server.server_port
    if restart:
        os.execv(sys.executable, [sys.executable, str(Path(accounts.__file__).resolve()),
                                 "--web", "--port", str(listening_port), "--no-browser"])
