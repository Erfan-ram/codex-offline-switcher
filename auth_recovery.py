"""Refresh a saved credential through the installed Codex, in an isolated home."""
import json
import os
from pathlib import Path
from queue import Queue, Empty
import shutil
import subprocess
import tempfile
from threading import Thread
import time

import codex_accounts as accounts


class RecoveryError(ValueError):
    pass


def codex_executable():
    if os.name == "nt":
        root = Path(os.environ["LOCALAPPDATA"])
        candidates = [root / "Programs/OpenAI/Codex/bin/codex.exe"]
        candidates.extend((root / "OpenAI/Codex/bin").glob("*/codex.exe"))
        for candidate in candidates:
            if candidate.is_file():
                return str(candidate)
    found = shutil.which("codex")
    if found:
        return found
    raise RecoveryError("برای تازه‌سازی، Codex CLI باید روی این دستگاه نصب باشد.")


def refreshed_copy(data):
    """Return (credential, safe error or None); never start login or inference."""
    fingerprint = accounts.identity(data)
    executable = codex_executable()
    with tempfile.TemporaryDirectory(prefix="codex-auth-refresh-") as directory:
        root = Path(directory)
        home = root / "home"
        home.mkdir(mode=0o700)
        workspace = root / "empty"
        workspace.mkdir(mode=0o700)
        accounts.write_private(home / "auth.json", data)
        accounts.write_private(home / "config.toml", b'cli_auth_credentials_store = "file"\n')
        env = os.environ.copy()
        # These overrides apply to this child process only.
        for key in list(env):
            if key.startswith("CODEX_") or key in ("OPENAI_API_KEY", "OPENAI_BASE_URL"):
                env.pop(key, None)
        env["CODEX_HOME"] = str(home)
        process = subprocess.Popen([executable, "app-server", "--listen", "stdio://"],
            cwd=workspace, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, text=True, encoding="utf-8",
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
        messages = Queue()

        def read_messages():
            try:
                for line in process.stdout:
                    if len(line) > 1024 * 1024:
                        break
                    try:
                        message = json.loads(line)
                        if isinstance(message, dict) and message.get("id") in (1, 2):
                            messages.put(message)
                    except ValueError:
                        pass
            finally:
                messages.put(None)

        reader = Thread(target=read_messages, daemon=True)
        reader.start()
        deadline = time.monotonic() + 35

        def send(message):
            process.stdin.write(json.dumps(message) + "\n")
            process.stdin.flush()

        def receive(identifier):
            while True:
                message = messages.get(timeout=max(0.01, deadline - time.monotonic()))
                if message is None:
                    raise RecoveryError("ارتباط با Codex هنگام تازه‌سازی قطع شد؛ دوباره وضعیت را بررسی کن.")
                if message.get("id") == identifier:
                    return message

        error = None
        try:
            send({"id": 1, "method": "initialize", "params": {
                "clientInfo": {"name": "codex_account_switcher", "version": "1.0"}}})
            if "error" in receive(1):
                raise RecoveryError("نسخهٔ Codex از این روش تازه‌سازی پشتیبانی نکرد.")
            send({"method": "initialized", "params": {}})
            send({"id": 2, "method": "account/read", "params": {"refreshToken": True}})
            reply = receive(2)
            if "error" in reply:
                # Only classify the upstream message; never expose it or log it.
                reason = json.dumps(reply["error"]).lower()
                if any(word in reason for word in ("reused", "revoked", "invalidated", "expired")):
                    error = "مجوز تازه‌سازی رد شده؛ یک نسخهٔ تازه از ورود همین حساب لازم است. حساب را حذف نکن."
                else:
                    error = "Codex نتوانست ورود را تازه کند؛ ممکن است مشکل شبکه یا مجوز ورود باشد. حساب حذف نشده است."
            elif not (reply.get("result") or {}).get("account"):
                error = "Codex ورود قابل استفاده‌ای برنگرداند؛ ممکن است مجوز تازه‌سازی منقضی یا لغو شده باشد. یک نسخهٔ تازه از ورود همین حساب لازم است؛ پروفایل را حذف نکن."
        except Empty:
            error = "مهلت تازه‌سازی تمام شد؛ نتیجه نامشخص است. حساب حذف نشده است."
        except (OSError, RecoveryError) as exception:
            error = str(exception) if isinstance(exception, RecoveryError) else "اجرای تازه‌سازی ممکن نشد. حساب حذف نشده است."
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            reader.join(timeout=2)
            process.stdin.close()
            process.stdout.close()
        # Keep rotated tokens even when the subsequent account read failed.
        updated = (home / "auth.json").read_bytes() if (home / "auth.json").is_file() else data
        if accounts.identity(updated) != fingerprint:
            raise RecoveryError("هویت حساب پس از تازه‌سازی مطابق نبود؛ پروفایل اصلی حفظ شد.")
        return updated, error
