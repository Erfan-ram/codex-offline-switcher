"""Pinned GitHub updates for application files only. Never copy user data."""
from contextlib import contextmanager
from datetime import datetime, timezone
from io import BytesIO
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.request
import urllib.error
from urllib.parse import urlparse
import uuid
from zipfile import ZipFile, BadZipFile

REPO = "Erfan-ram/codex-offline-switcher"
VERSION_FILE = ".installed-version.json"
REQUIRED = {"codex_accounts.py", "accounts_web.py", "auth_recovery.py", "app_updater.py",
            "web/index.html", "web/dashboard.js", "web/dashboard.css", "web/fonts/Vazirmatn-Variable.woff2"}


class UpdateError(ValueError):
    pass


class GithubRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        parsed = urlparse(newurl)
        if parsed.scheme != "https" or parsed.hostname not in {"api.github.com", "github.com", "codeload.github.com"}:
            raise UpdateError("مسیر دانلود گیت‌هاب معتبر نیست؛ تغییری اعمال نشد.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def fetch(url, limit):
    request = urllib.request.Request(url, headers={"User-Agent": "Codex-Offline-Switcher-Updater",
                                                  "Accept": "application/vnd.github+json",
                                                  "Cache-Control": "no-cache"})
    try:
        with urllib.request.build_opener(GithubRedirect()).open(request, timeout=20) as response:
            data = response.read(limit + 1)
        if len(data) > limit:
            raise UpdateError("حجم فایل به‌روزرسانی بیش از حد مجاز است.")
        return data
    except urllib.error.HTTPError as error:
        status = error.code
        limited = error.headers.get("X-RateLimit-Remaining") == "0"
        error.close()
        if status == 429 or limited:
            raise UpdateError("محدودیت موقت درخواست‌های گیت‌هاب؛ کمی بعد دوباره بررسی کن.") from None
        if status == 404:
            raise UpdateError("مخزن یا نسخه در گیت‌هاب پیدا نشد (404)؛ آدرس یا دسترسی مخزن را بررسی کن.") from None
        raise UpdateError(f"گیت‌هاب دانلود را نپذیرفت (HTTP {status})؛ دوباره تلاش کن.") from None
    except OSError:
        raise UpdateError("دریافت نسخه از گیت‌هاب ممکن نشد؛ اتصال اینترنت یا محدودیت گیت‌هاب را بررسی کن.") from None


def current_version(root):
    try:
        value = json.loads((Path(root) / VERSION_FILE).read_bytes()).get("commit", "")
        return value if isinstance(value, str) and re.fullmatch(r"[0-9a-f]{40}", value) else None
    except (OSError, ValueError, AttributeError):
        return None


def check(root):
    if (Path(root) / ".git").exists():
        return {"available": False, "installable": False}
    # The commit-detail endpoint includes patches and can exceed the response limit.
    # The list endpoint contains metadata only, including the exact main SHA.
    contents = fetch(f"https://api.github.com/repos/{REPO}/commits?sha=main&per_page=1", 1024 * 1024)
    try:
        commits = json.loads(contents)
        if not isinstance(commits, list) or not commits:
            raise ValueError
        metadata = commits[0]
        sha = metadata["sha"]
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            raise ValueError
        text = metadata["commit"]["message"]
        if not isinstance(text, str):
            raise ValueError
        message = (text.splitlines() or [""])[0][:160]
    except (ValueError, KeyError, TypeError, IndexError):
        raise UpdateError("اطلاعات نسخهٔ گیت‌هاب معتبر نیست.") from None
    current = current_version(root)
    return {"current": current, "latest": sha, "available": current != sha, "installable": True, "summary": message,
            "repository": f"https://github.com/{REPO}", "branch": "main"}


def _runtime_file(name):
    path = PurePosixPath(name)
    if not path.parts:
        return False
    if len(path.parts) == 1:
        return (path.suffix == ".py" and not path.name.startswith("test_")) or path.name in {
            "README.md", "LICENSE", "Close-CodexAndVSCode.ps1"
        }
    return path.parts[0] == "web" and path.suffix.lower() in {".html", ".css", ".js", ".svg", ".png", ".ico", ".webp", ".woff2", ".txt"}


def read_archive(contents):
    files = {}
    total = 0
    try:
        with ZipFile(BytesIO(contents)) as archive:
            if len(archive.infolist()) > 5000:
                raise UpdateError("تعداد فایل‌های بستهٔ به‌روزرسانی بیش از حد مجاز است.")
            prefix = None
            for entry in archive.infolist():
                path = PurePosixPath(entry.filename)
                if path.is_absolute() or ".." in path.parts or "\\" in entry.filename or ":" in entry.filename:
                    raise UpdateError("مسیر نامعتبر داخل بستهٔ به‌روزرسانی است.")
                if stat.S_ISLNK(entry.external_attr >> 16):
                    raise UpdateError("پیوند نمادین در بستهٔ به‌روزرسانی پذیرفته نیست.")
                if not path.parts:
                    continue
                prefix = prefix or path.parts[0]
                if path.parts[0] != prefix:
                    raise UpdateError("ساختار بستهٔ به‌روزرسانی معتبر نیست.")
                name = str(PurePosixPath(*path.parts[1:]))
                if entry.is_dir() or not _runtime_file(name):
                    continue
                total += entry.file_size
                if entry.file_size > 4 * 1024 * 1024 or total > 64 * 1024 * 1024 or name in files:
                    raise UpdateError("اندازه یا تکرار فایل‌های بستهٔ به‌روزرسانی معتبر نیست.")
                data = archive.read(entry)
                if name.endswith(".py"):
                    compile(data, name, "exec")
                files[name] = data
    except (BadZipFile, OSError, SyntaxError, UnicodeError, RuntimeError):
        raise UpdateError("بستهٔ به‌روزرسانی خراب یا ناسازگار است؛ تغییری اعمال نشد.") from None
    if not REQUIRED.issubset(files):
        raise UpdateError("فایل‌های لازم در نسخهٔ جدید کامل نیست؛ تغییری اعمال نشد.")
    return files


def _target(root, name):
    target = root / name
    if not target.resolve().is_relative_to(root) or any(part.is_symlink() for part in [target, *target.parents] if part != root):
        raise UpdateError("مسیر نصب یا فایل برنامه پیوند نامعتبر دارد؛ به‌روزرسانی متوقف شد.")
    return target


@contextmanager
def _update_lock(root):
    path = _target(root, ".app-update.lock")
    with path.open("a+b") as handle:
        handle.seek(0, 2)
        if not handle.tell():
            handle.write(b"0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise UpdateError("به‌روزرسانی دیگری در حال اجراست.") from None
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def apply(root, commit):
    root = Path(root).resolve()
    if not isinstance(commit, str) or not re.fullmatch(r"[0-9a-f]{40}", commit):
        raise UpdateError("شناسهٔ نسخهٔ انتخاب‌شده معتبر نیست.")
    if (root / ".git").exists():
        raise UpdateError("این پوشه نسخهٔ توسعه با Git است؛ برای آن از git pull استفاده کن.")
    # Confirm that this is the current main commit; download that exact revision.
    latest = check(root)
    if latest["latest"] != commit:
        raise UpdateError("نسخهٔ جدیدتری منتشر شده؛ دوباره بررسی به‌روزرسانی را بزن.")
    with _update_lock(root):
        if current_version(root) == commit:
            return {"updated": False, "commit": commit, "message": "برنامه همین حالا آخرین نسخه است."}
        files = read_archive(fetch(f"https://api.github.com/repos/{REPO}/zipball/{commit}", 32 * 1024 * 1024))
        files[VERSION_FILE] = json.dumps({"commit": commit, "repository": REPO,
            "updated_at": datetime.now(timezone.utc).isoformat()}).encode()
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid.uuid4().hex[:8]
        backup = _target(root, "app-update-backups/" + stamp)
        backup.mkdir(parents=True, mode=0o700)
        changed = []
        existed = {}
        with tempfile.TemporaryDirectory(prefix=".app-update-", dir=root) as directory:
            stage = Path(directory).resolve()
            if not stage.is_relative_to(root):
                raise UpdateError("پوشهٔ موقت به‌روزرسانی معتبر نیست.")
            for name, data in files.items():
                target = _target(root, name)
                existed[name] = target.exists()
                if existed[name]:
                    saved = backup / name
                    saved.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copy2(target, saved)
                staged = stage / name
                staged.parent.mkdir(parents=True, exist_ok=True)
                staged.write_bytes(data)
            try:
                # Catch missing imports or unsupported Python before changing installed files.
                environment = os.environ.copy()
                environment["CODEX_HOME"] = str(stage / "isolated-home")
                validation = subprocess.run([sys.executable, "-B", "-c",
                    "import sys;sys.path.insert(0,sys.argv[1]);import codex_accounts,accounts_web", str(stage)],
                    cwd=stage, env=environment, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
                if validation.returncode:
                    raise UpdateError("نسخهٔ جدید با پایتون این دستگاه سازگار نیست؛ تغییری اعمال نشد.")
            except subprocess.TimeoutExpired:
                raise UpdateError("بررسی نسخهٔ جدید تمام نشد؛ تغییری اعمال نشد.") from None
            try:
                for name in files:
                    target = _target(root, name)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(stage / name, target)
                    changed.append(name)
            except (OSError, UpdateError):
                for name in reversed(changed):
                    target = _target(root, name)
                    if existed[name]:
                        restored = stage / name
                        shutil.copy2(backup / name, restored)
                        os.replace(restored, target)
                    else:
                        target.unlink(missing_ok=True)
                raise UpdateError("نصب کامل نشد؛ فایل‌های نسخهٔ قبل بازگردانده شدند.") from None
        return {"updated": True, "commit": commit, "backup": str(backup),
                "message": "نسخهٔ جدید نصب شد؛ داشبورد دوباره راه‌اندازی می‌شود. حساب‌ها و داده‌های محلی حفظ شدند."}
