"""Codex profile manager and portable credential package utility."""

import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass
import csv
from datetime import datetime, timezone
from functools import lru_cache
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
import urllib.error
import urllib.request
import uuid
import zipfile


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").expanduser().resolve()


def store_path():
    if sys.platform == "win32":
        return Path(os.environ["LOCALAPPDATA"]) / "CodexAccountSwitcher"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "CodexAccountSwitcher"
    return Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / "CodexAccountSwitcher"


def identity(data):
    try:
        tokens = json.loads(data)["tokens"]
        account = tokens["account_id"]
        access = tokens["access_token"]
        if not isinstance(account, str) or not account.strip() or not isinstance(access, str) or not access.strip():
            raise ValueError
        return hashlib.sha256(account.encode()).hexdigest().upper()
    except (KeyError, TypeError, ValueError):
        raise ValueError("No usable ChatGPT account credential in auth.json.") from None


def assert_file_storage(location):
    try:
        with (location / "config.toml").open("rb") as config:
            configured = tomllib.load(config).get("cli_auth_credentials_store", "file")
    except FileNotFoundError:
        configured = "file"
    except (ValueError, UnicodeError):
        raise ValueError("Cannot determine credential storage from config.toml.") from None
    if configured != "file":
        raise ValueError("The configured credential store is not 'file'. A file-backed active session could not be verified.")


def read_active():
    location = codex_home()
    assert_file_storage(location)
    try:
        data = (location / "auth.json").read_bytes()
    except FileNotFoundError:
        raise ValueError("No active auth.json. Keyring-only credentials cannot be exported.") from None
    identity(data)
    return location, data


def write_private(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as output:
        output.write(data)


def write_files(directory, data):
    digest = hashlib.sha256(data).hexdigest()
    write_private(directory / "auth.json", data)
    write_private(directory / "SHA256.txt", f"{digest}  auth.json\n".encode("ascii"))


def detected_version():
    executable = shutil.which("codex")
    if sys.platform == "win32":
        installed = Path(os.environ["LOCALAPPDATA"]) / "OpenAI" / "Codex" / "bin"
        desktop_binaries = list(installed.glob("*/codex.exe"))
        if desktop_binaries:
            executable = max(desktop_binaries, key=lambda path: path.stat().st_mtime)
    if executable:
        try:
            output = subprocess.check_output([str(executable), "--version"], stderr=subprocess.DEVNULL,
                                             text=True, timeout=5)
            match = re.search(r"\b\d+\.\d+\.\d+(?:[-+][\w.-]+)?\b", output)
            if match:
                return match[0]
        except (OSError, subprocess.SubprocessError):
            pass
    return "unavailable"


def publish(parent, name, write):
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix=".pending-", dir=parent) as temporary:
        stage = Path(temporary) / "ready"
        stage.mkdir(mode=0o700)
        write(stage)
        destination = parent / name
        if destination.exists():
            raise ValueError("That name already exists.")
        stage.rename(destination)
    return destination


def export_active(destination=None, profile=None):
    if profile is None:
        location, data = read_active()
    else:
        location = codex_home()
        data = read_saved(profile)
        try:
            _, active = read_active()
            if identity(active) == identity(data):
                data = active
        except (OSError, ValueError):
            pass
    parent = (destination if destination is not None else store_path() / "exports").resolve()
    if parent.is_relative_to(location):
        raise ValueError("The export destination must be outside CODEX_HOME.")
    now = datetime.now(timezone.utc)
    name = f"codex-auth-export-{now:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
    manifest = (
        f"Codex version: {detected_version()}\n"
        f"Source OS: {platform.system()}\n"
        f"Active CODEX_HOME: {location}\n"
        "Auth storage mode: file\n"
        f"File size: {len(data)} bytes\n"
        f"Creation date: {now.isoformat(timespec='seconds')}\n"
    )

    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if profile:
        name = name.replace("codex-auth-export-", f"codex-auth-{profile}-", 1)
    destination = parent / f"{name}.zip"
    with tempfile.TemporaryDirectory(prefix=".export-", dir=parent) as temporary:
        archive = Path(temporary) / "package.zip"
        write_private(archive, b"")
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as output:
            output.writestr("auth.json", data)
            output.writestr("SHA256.txt", f"{hashlib.sha256(data).hexdigest()}  auth.json\n")
            output.writestr("manifest.txt", manifest)
        if read_package(archive) != data:
            raise ValueError("Export verification failed.")
        archive.rename(destination)
    return destination


def read_package(directory, prefix=None):
    if directory.is_file():
        try:
            with zipfile.ZipFile(directory) as archive:
                entries = archive.infolist()
                auth_entries = [entry for entry in entries if
                                (entry.filename == prefix + "auth.json" if prefix is not None else
                                 entry.filename == "auth.json" or entry.filename.endswith("/auth.json"))]
                if len(auth_entries) != 1:
                    raise ValueError("ZIP must contain exactly one auth.json.")
                auth_entry = auth_entries[0]
                prefix = auth_entry.filename.removesuffix("auth.json")
                hashes = [entry for entry in entries if entry.filename == prefix + "SHA256.txt"]
                if len(hashes) != 1 or auth_entry.file_size > 1024 * 1024 or hashes[0].file_size > 8192:
                    raise ValueError("Invalid authentication package size or checksum file.")
                # Read only the required files in memory, without extracting archive paths.
                data = archive.read(auth_entry)
                checksum = archive.read(hashes[0]).decode("utf-8-sig").strip()
        except (zipfile.BadZipFile, RuntimeError, UnicodeError):
            raise ValueError("Could not read the ZIP authentication package.") from None
    else:
        data = (directory / "auth.json").read_bytes()
        checksum = (directory / "SHA256.txt").read_text(encoding="utf-8-sig").strip()
    match = re.fullmatch(r"(?:SHA256\s*\(auth\.json\)\s*=\s*)?([0-9a-f]{64})(?:[ \t]+\*?auth\.json)?",
                         checksum, re.IGNORECASE)
    if not match or match[1].lower() != hashlib.sha256(data).hexdigest():
        raise ValueError("Package SHA-256 does not match auth.json.")
    identity(data)
    return data


def export_all(destination=None):
    names = sorted(profile_ids())
    if not names:
        raise ValueError("No profiles to export.")
    parent = (destination if destination is not None else store_path() / "exports").resolve()
    if parent.is_relative_to(codex_home()):
        raise ValueError("Choose an export destination outside CODEX_HOME.")
    records = {name: read_saved(name) for name in names}
    try:
        _, active = read_active()
        for name, data in records.items():
            if identity(data) == identity(active):
                records[name] = active
    except (OSError, ValueError):
        pass
    parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    now = datetime.now(timezone.utc)
    destination = parent / f"codex-auth-all-{now:%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}.zip"
    with tempfile.TemporaryDirectory(prefix=".export-", dir=parent) as temporary:
        staged = Path(temporary) / "accounts.zip"
        write_private(staged, b"")
        with zipfile.ZipFile(staged, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("profiles.json", json.dumps({"format": "codex-accounts-v1", "profiles": names}))
            for name, data in records.items():
                archive.writestr(f"profiles/{name}/auth.json", data)
                archive.writestr(f"profiles/{name}/SHA256.txt", hashlib.sha256(data).hexdigest())
            archive.writestr("manifest.txt", f"Source OS: {platform.system()}\nCreation date: {now.isoformat()}\nProfiles: {len(names)}\n")
        if read_group(staged) != records:
            raise ValueError("Group export verification failed.")
        staged.rename(destination)
    return destination


def read_group(path):
    try:
        with zipfile.ZipFile(path) as archive:
            index = archive.getinfo("profiles.json")
            if index.file_size > 65536 or archive.namelist().count("profiles.json") != 1:
                raise ValueError("Invalid group profile index.")
            metadata = json.loads(archive.read(index))
            if not isinstance(metadata, dict) or metadata.get("format") != "codex-accounts-v1":
                raise ValueError("Unsupported group package format.")
            names = metadata.get("profiles")
            if (not isinstance(names, list) or not 1 <= len(names) <= 1000 or
                    any(not isinstance(name, str) or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", name) for name in names) or
                    len(set(names)) != len(names)):
                raise ValueError("Invalid profile names in group package.")
        return {name: read_package(path, prefix=f"profiles/{name}/") for name in names}
    except (zipfile.BadZipFile, KeyError, RuntimeError, UnicodeError):
        raise ValueError("Could not read the group ZIP package.") from None


def import_all(path):
    records = read_group(path)
    saved = []
    with account_database(write=True) as db:
        existing = dict(db.execute("SELECT name, fingerprint FROM profiles"))
        for name, data in records.items():
            fingerprint = identity(data)
            label = next((label for label, value in existing.items() if value == fingerprint), None)
            if label is None:
                label = name
                suffix = 1
                while label in existing or not valid_profile_name(label):
                    label = f"{name[:30]}-{suffix}"
                    suffix += 1
            save_profile_record(db, label, data)
            existing[label] = fingerprint
            saved.append(label)
    return saved


@contextmanager
def account_database(*, write=False):
    root = store_path()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / "accounts.sqlite3"
    try:
        write_private(path, b"")
    except FileExistsError:
        if path.is_symlink() or not path.is_file():
            raise ValueError("The accounts database must be a regular file.") from None
    if os.name != "nt":
        path.chmod(0o600)

    db = None
    try:
        db = sqlite3.connect(path, timeout=10)
        db.execute("PRAGMA foreign_keys = ON")
        db.execute("PRAGMA secure_delete = ON")
        version = db.execute("PRAGMA user_version").fetchone()[0]
        if write or version == 0:
            db.execute("BEGIN IMMEDIATE")
            version = db.execute("PRAGMA user_version").fetchone()[0]
        with db:
            if version == 0:
                migrate_profiles(db, root / "profiles")
            elif version != 1:
                raise ValueError("This version of Codex Accounts cannot open the accounts database.")
            yield db
    except sqlite3.Error as error:
        raise ValueError(f"Accounts database error: {error}") from None
    finally:
        if db is not None:
            db.close()


def migrate_profiles(db, root):
    db.execute("""
        CREATE TABLE profiles (
            name TEXT PRIMARY KEY NOT NULL,
            fingerprint TEXT NOT NULL UNIQUE
        )
    """)
    db.execute("""
        CREATE TABLE snapshots (
            id INTEGER PRIMARY KEY,
            profile TEXT NOT NULL REFERENCES profiles(name) ON DELETE CASCADE,
            stamp TEXT NOT NULL,
            auth BLOB NOT NULL,
            checksum TEXT NOT NULL,
            UNIQUE (profile, stamp)
        )
    """)
    db.execute("CREATE INDEX snapshots_latest ON snapshots(profile, id DESC)")
    for path in sorted(root.glob("*/identity.sha256")):
        name = path.parent.name
        folder = path.parent / "snapshots"
        if name.startswith(".") or not folder.is_dir():
            continue
        try:
            fingerprint = path.read_text(encoding="ascii").strip().upper()
            db.execute("INSERT INTO profiles VALUES (?, ?)", (name, fingerprint))
            for snapshot in sorted(folder.iterdir()):
                if snapshot.is_dir() and re.fullmatch(r"\d{8}T\d{9}Z-[a-f0-9]{32}", snapshot.name):
                    data = read_package(snapshot)
                    if identity(data) != fingerprint:
                        raise ValueError("Saved authentication belongs to a different account.")
                    insert_snapshot(db, name, snapshot.name, data)
        except (OSError, ValueError, sqlite3.IntegrityError) as error:
            raise ValueError(f"Could not migrate profile '{name}' from {root}: {error}") from None
    db.execute("PRAGMA user_version = 1")


def profile_ids():
    with account_database() as db:
        return dict(db.execute("SELECT name, fingerprint FROM profiles"))


def valid_profile_name(name):
    reserved = {"logout", "quota", "con", "prn", "aux", "nul"}
    return (re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,39}", name) is not None
            and name not in reserved and re.fullmatch(r"(?:com|lpt)[0-9]", name) is None)


def insert_snapshot(db, name, stamp, data):
    db.execute("INSERT INTO snapshots (profile, stamp, auth, checksum) VALUES (?, ?, ?, ?)",
               (name, stamp, data, hashlib.sha256(data).hexdigest()))


def save_profile_record(db, name, data):
    if not valid_profile_name(name):
        raise ValueError("Use 1–40 ASCII letters, digits, underscores or hyphens, starting with a letter or digit.")
    fingerprint = identity(data)
    existing = dict(db.execute("SELECT name, fingerprint FROM profiles WHERE name = ? OR fingerprint = ?",
                               (name, fingerprint)))
    if name in existing and existing[name] != fingerprint:
        raise ValueError("That profile name belongs to a different account.")
    duplicate = next((label for label, value in existing.items() if value == fingerprint and label != name), None)
    if duplicate:
        raise ValueError(f"This account is already saved as {duplicate}. Use that name to update it.")

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%f")[:-3] + "Z-" + uuid.uuid4().hex
    if name not in existing:
        db.execute("INSERT INTO profiles VALUES (?, ?)", (name, fingerprint))
    insert_snapshot(db, name, stamp, data)


def save_profile(name, data):
    name = name.strip().lower()
    with account_database(write=True) as db:
        save_profile_record(db, name, data)
    return name


def read_saved(name):
    with account_database() as db:
        result = db.execute("""
            SELECT profiles.fingerprint, snapshots.auth, snapshots.checksum
            FROM profiles LEFT JOIN snapshots ON snapshots.profile = profiles.name
            WHERE profiles.name = ?
            ORDER BY snapshots.id DESC LIMIT 1
        """, (name,)).fetchone()
    if result is None:
        raise ValueError("Unknown profile.")
    fingerprint, data, checksum = result
    if data is None:
        raise ValueError("No saved authentication.")
    if hashlib.sha256(data).hexdigest() != checksum:
        raise ValueError("Saved SHA-256 does not match the account credentials.")
    if identity(data) != fingerprint:
        raise ValueError("Saved authentication belongs to a different account.")
    return data


def matching_processes():
    if os.name == "nt":
        output = subprocess.check_output(["tasklist", "/FO", "CSV", "/NH"], text=True, errors="replace", timeout=10)
        rows = [(int(row[1]), Path(row[0]).stem, row[0]) for row in csv.reader(output.splitlines())
                if len(row) > 1 and row[1].isdigit()]
    else:
        output = subprocess.check_output(["ps", "-ax", "-o", "pid=", "-o", "comm="],
                                         text=True, errors="replace", timeout=10)
        rows = []
        for line in output.splitlines():
            parts = line.strip().split(maxsplit=1)
            if len(parts) == 2 and parts[0].isdigit():
                pid, command = parts
                app = next((part[:-4] for part in Path(command).parts if part.endswith(".app")), None)
                rows.append((int(pid), app or Path(command).name, command))
    pattern = re.compile(r"^(?:ChatGPT|(?:OpenAI[- ]?)?Codex|Code|VSCode|Visual Studio Code)(?:$|[- .])",
                         re.IGNORECASE)
    return [(pid, name, command) for pid, name, command in rows if pattern.match(name)
            and name.lower() != "codex-windows-sandbox-service"]


def windows_restart_targets(runtime, running):
    if not running:
        return {}
    pids = ",".join(str(pid) for pid, _, _ in running)
    process_names = {name.casefold() for _, name, _ in running}
    script = (
        f"Get-Process -Id {pids} -ErrorAction SilentlyContinue | "
        "Where-Object { $_.SessionId -eq (Get-Process -Id $PID).SessionId "
        "-and $_.MainWindowHandle -ne 0 -and $_.Path } | "
        "ForEach-Object { "
        "$exe = $_.Path; $aumid = $null; "
        "if ($exe -like '*\\WindowsApps\\*') { "
        "$package = Get-AppxPackage | Where-Object { $_.InstallLocation -and "
        "$exe.StartsWith($_.InstallLocation + '\\', [System.StringComparison]::OrdinalIgnoreCase) } | Select-Object -First 1; "
        "if ($package) { $manifest = Get-AppxPackageManifest -Package $package.PackageFullName; "
        "foreach ($entry in $manifest.Package.Applications.Application) { "
        "if ($entry.Executable -and [System.IO.Path]::GetFullPath((Join-Path $package.InstallLocation $entry.Executable)) -eq $exe) { "
        "$aumid = $package.PackageFamilyName + '!' + $entry.Id; break } } } }; "
        "[PSCustomObject]@{ Path = $exe; AppId = $aumid } } | ConvertTo-Json -Compress"
    )
    # The Windows Appx module cannot load in some PowerShell 7 installations.
    windows_powershell = Path(os.environ.get("SystemRoot", "C:/Windows")) / "System32/WindowsPowerShell/v1.0/powershell.exe"
    query_runtime = windows_powershell if windows_powershell.is_file() else runtime
    output = subprocess.check_output([str(query_runtime), "-NoProfile", "-Command",
        "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; " + script],
        text=True, encoding="utf-8", timeout=10)
    records = json.loads(output) if output.strip() else []
    if isinstance(records, dict):
        records = [records]
    targets = {}
    for record in records:
        path = Path(record["Path"])
        if path.stem.casefold() not in process_names or not path.is_file():
            continue
        app_id = record.get("AppId")
        if app_id and re.fullmatch(r"[A-Za-z0-9_.-]+![A-Za-z0-9_.-]+", app_id):
            explorer = Path(os.environ.get("SystemRoot", "C:/Windows")) / "explorer.exe"
            targets[path.stem] = [str(explorer), "shell:AppsFolder\\" + app_id]
        elif "windowsapps" not in {part.casefold() for part in path.parts}:
            targets[path.stem] = [str(path)]
    return targets


def mac_desktop_bundle(name, command):
    executable = Path(command)
    if executable.parent.name == "MacOS" and executable.parent.parent.name == "Contents":
        bundle = executable.parents[2]
        if bundle.suffix == ".app" and bundle.stem == name and bundle.is_dir():
            return bundle
    return None


def mac_bundle_identifier(bundle):
    try:
        with (bundle / "Contents" / "Info.plist").open("rb") as info:
            return plistlib.load(info).get("CFBundleIdentifier")
    except (OSError, ValueError, AttributeError, plistlib.InvalidFileException):
        return None


def desktop_restart_targets(running):
    targets = {}
    for pid, name, command in running:
        if sys.platform == "darwin":
            bundle = mac_desktop_bundle(name, command)
            if bundle is None:
                continue
            command = ["/usr/bin/open", "-a", str(bundle)]
            identifier = mac_bundle_identifier(bundle)
            if "AppTranslocation" in bundle.parts and identifier:
                command = ["/usr/bin/open", "-b", identifier]
            if identifier == "com.openai.codex":
                # The shared ChatGPT bundle can start without showing its Codex window.
                command.append("codex://launch")
                name = "Codex"
            targets[name] = command
        elif sys.platform.startswith("linux") and name.lower() in {"code", "code-insiders", "chatgpt"}:
            try:
                executable = Path(f"/proc/{pid}/exe").resolve(strict=True)
            except OSError:
                continue
            if executable.name.lower() in {"code", "code-insiders", "chatgpt"}:
                targets[name] = [str(executable)]
    return targets


def mac_vscode_process(row):
    return re.match(r"^(?:Visual Studio Code|VSCode|Code)(?:$|[- .])", row[1], re.IGNORECASE) is not None


def quit_mac_vscode(running, own_pids):
    editors = [row for row in running if mac_vscode_process(row)]
    if not editors:
        return running
    pids = [str(pid) for pid, name, command in editors if pid in own_pids and mac_desktop_bundle(name, command)]
    if pids:
        # Ask only the main GUI process to quit. Its renderers and extension hosts
        # must be left alive until it finishes saving window and editor state.
        script = """
ObjC.import("AppKit");
function run(pids) {
    for (const pid of pids) {
        const app = $.NSRunningApplication.runningApplicationWithProcessIdentifier(Number(pid));
        if (!app.isNil()) app.terminate;
    }
}
"""
        subprocess.run(["/usr/bin/osascript", "-l", "JavaScript", "-e", script, *pids],
                       check=True, timeout=5, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    deadline = time.monotonic() + 15
    while True:
        remaining = matching_processes()
        if not any(map(mac_vscode_process, remaining)):
            return remaining
        if time.monotonic() >= deadline:
            raise ValueError("VS Code did not quit normally. Finish saving or close VS Code, then retry.")
        time.sleep(0.25)


def close_clients(*, restart=False):
    if os.environ.get("TERM_PROGRAM") == "vscode":
        raise ValueError("Use a standalone terminal outside VS Code.")
    running = matching_processes()
    if not running:
        return {}
    targets = {}
    if sys.platform == "win32":
        helper = Path(__file__).with_name("Close-CodexAndVSCode.ps1")
        bundled = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/native/powershell/pwsh.exe"
        runtime = shutil.which("pwsh") or (bundled if bundled.is_file() else shutil.which("powershell.exe"))
        if helper.is_file() and runtime:
            if restart:
                targets = windows_restart_targets(runtime, running)
            result = subprocess.run([str(runtime), "-NoProfile", "-File", str(helper)], capture_output=True)
            if result.returncode:
                assert_clients_closed()
                raise ValueError("The Windows client shutdown check failed. Close the clients and retry.")
        else:
            # Portable installations can close clients manually before retrying.
            raise ValueError("Close Codex, ChatGPT Desktop and VS Code, then retry.")
    else:
        own_output = subprocess.check_output(["ps", "-x", "-o", "pid="], text=True, timeout=10)
        own_pids = {int(pid) for pid in own_output.split() if pid.isdigit()}
        if restart:
            targets = desktop_restart_targets([row for row in running if row[0] in own_pids])
        if sys.platform == "darwin":
            running = quit_mac_vscode(running, own_pids)
        for pid, _, _ in running:
            if pid in own_pids:
                try:
                    os.kill(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        for _ in range(20):
            if not matching_processes():
                break
            time.sleep(0.5)
    assert_clients_closed()
    return targets


def assert_clients_closed():
    running = matching_processes()
    if running:
        names = ", ".join(sorted({name for _, name, _ in running}))
        raise ValueError(f"Close remaining clients and retry: {names}.")


class AuthStateLockError(ValueError):
    """The shared authentication lock could not be acquired."""


@contextmanager
def auth_state_lock():
    """Serialize local account changes and credential refreshes across processes."""
    root = store_path()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / '.auth-refresh.lock'
    if path.is_symlink():
        raise AuthStateLockError("قفل اطلاعات ورود معتبر نیست؛ پروفایل تغییر نکرد.")
    fd = os.open(path, os.O_CREAT | os.O_RDWR | getattr(os, 'O_NOFOLLOW', 0), 0o600)
    with os.fdopen(fd, 'r+b') as handle:
        if not os.fstat(handle.fileno()).st_size:
            handle.write(b'0')
            handle.flush()
        deadline = time.monotonic() + 25
        while True:
            try:
                handle.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise AuthStateLockError("عملیات دیگری روی اطلاعات ورود در جریانه؛ کمی بعد دوباره تلاش کن.") from None
                time.sleep(.1)
        try:
            yield
        finally:
            if os.name == 'nt':
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


@dataclass(frozen=True)
class AccountChange:
    message: str
    reopened: tuple[str, ...] = ()
    restart_failed: tuple[str, ...] = ()


def reopen_clients(targets):
    reopened, failed = [], []
    items = list(targets.items())
    if sys.platform == "win32":
        # Start the account client before heavy editors/extension hosts compete for IO.
        items.sort(key=lambda item: 0 if item[0].casefold() in {"chatgpt", "codex", "openai codex"} else 1)
    for name, command in items:
        try:
            if sys.platform == "darwin":
                subprocess.run(command, check=True, timeout=8, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                options = {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP} if os.name == "nt" else {"start_new_session": True}
                subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, **options)
            reopened.append(name)
        except (OSError, subprocess.SubprocessError):
            failed.append(name)
    return tuple(reopened), tuple(failed)


def switch_restart_targets(targets):
    if sys.platform != "darwin":
        return targets

    targets = dict(targets)
    codex = targets.pop("Codex", None)
    # Open the Codex window after restoring the other applications.
    if codex is not None:
        targets["Codex"] = codex
    return targets


def change_account(name, notify, *, confirm=True, auto_reopen=True):
    location = codex_home()
    path = location / "auth.json"
    assert_file_storage(location)
    if path.is_symlink():
        raise ValueError("The active auth.json is a filesystem link.")
    expected_active = None
    if name is None:
        try:
            expected_active = identity(path.read_bytes())
        except FileNotFoundError:
            return AccountChange("No account is active on this device.")
    else:
        read_saved(name)
    if confirm and input("Save your work. Codex clients and VS Code may close. Continue [y/N]? ").strip().lower() != "y":
        return AccountChange("Cancelled.")
    with auth_state_lock():
        notify("Closing Codex clients and checking for running processes...")
        targets = {}
        if name is None or not auto_reopen:
            close_clients()
        else:
            targets = close_clients(restart=True)
        message = update_local_auth(name, path, expected_active, notify)
        if name is not None:
            targets = switch_restart_targets(targets)
        if targets:
            notify("Reopening desktop clients...")
        reopened, failed = reopen_clients(targets) if targets else ((), ())
    if reopened:
        message += "\nReopened: " + ", ".join(reopened)
    if failed:
        message += "\nOpen manually: " + ", ".join(failed)
    return AccountChange(message, reopened, failed)


def remember_active_account(data, fingerprint, *, keep_unsaved):
    with account_database(write=True) as db:
        profiles = dict(db.execute("SELECT name, fingerprint FROM profiles"))
        name = next((label for label, saved in profiles.items() if saved == fingerprint), None)
        if name is None and keep_unsaved:
            name = "account"
            suffix = 2
            while name in profiles:
                name = f"account-{suffix}"
                suffix += 1
        if name is not None:
            save_profile_record(db, name, data)
        return name


def update_local_auth(name, path, expected_active, notify):
    location = path.parent
    assert_file_storage(location)
    if path.is_symlink():
        raise ValueError("The active auth.json is a filesystem link.")
    target = read_saved(name) if name is not None else None
    before = path.read_bytes() if path.exists() else None
    fingerprint = identity(before) if before is not None else None
    if expected_active is not None and fingerprint != expected_active:
        raise ValueError("Active authentication changed during the operation. Retry.")
    if before is not None:
        backup = f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
        notify("Saving a backup of the current account...")
        saved = publish(store_path() / "backups", backup, lambda stage: write_files(stage, before))
        current = remember_active_account(before, fingerprint, keep_unsaved=name is None)
        if name is not None and name == current:
            return f"{current} is already active."
    # Use a private staging directory on the destination volume for atomic replacement.
    notify("Updating the local sign-in file...")
    with tempfile.TemporaryDirectory(prefix=".account-switch-", dir=location) as temporary:
        staged = Path(temporary) / "auth.json"
        if target is not None:
            write_private(staged, target)
        assert_clients_closed()
        if path.is_symlink() or (path.read_bytes() if path.exists() else None) != before:
            raise ValueError("Active authentication changed during the operation. Retry.")
        if target is None:
            path.unlink(missing_ok=True)
        else:
            staged.replace(path)
    message = (f"Active account: {name}." if name else
               f"Account deactivated on this device. Select '{current}' to reactivate it.")
    return f"{message}\nBackup: {saved}" if before is not None else message


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def fetch_usage(endpoint, tokens, *, payload=None):
    url = "https://chatgpt.com/backend-api/wham/" + endpoint
    headers = {
        "Authorization": "Bearer " + tokens["access_token"],
        "ChatGPT-Account-Id": tokens["account_id"],
        "Accept": "application/json",
    }
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode()
    request = urllib.request.Request(url, data=body, headers=headers)
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=8) as response:
        return json.load(response)


@lru_cache(maxsize=1)
def windows_terminal_colors():
    """Enable ANSI rendering in the classic Windows console as well."""
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.GetStdHandle.argtypes = (wintypes.DWORD,)
    kernel.GetStdHandle.restype = wintypes.HANDLE
    kernel.GetConsoleMode.argtypes = (wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD))
    kernel.SetConsoleMode.argtypes = (wintypes.HANDLE, wintypes.DWORD)
    handle = kernel.GetStdHandle(wintypes.DWORD(-11))
    mode = wintypes.DWORD()
    if kernel.GetConsoleMode(handle, ctypes.byref(mode)):
        return bool(kernel.SetConsoleMode(handle, mode.value | 0x0004))
    return bool(os.environ.get("WT_SESSION"))


def can_redraw():
    return (sys.stdout.isatty() and os.environ.get("TERM") != "dumb"
            and (os.name != "nt" or windows_terminal_colors()))


def style(text, code):
    encoding = sys.stdout.encoding or "utf-8"
    try:
        text.encode(encoding)
    except UnicodeEncodeError:
        text = text.translate(str.maketrans({"█": "#", "░": ".", "─": "-", "›": ">"}))
    if "NO_COLOR" not in os.environ and can_redraw():
        return f"\033[{code}m{text}\033[0m"
    return text


def quota_window_lines(label, window):
    if not window or not isinstance(window.get("used_percent"), (float, int)):
        return [f"  {label:7}  Unavailable"]
    remaining = min(100, max(0, 100 - window["used_percent"]))
    filled = round(remaining / 5)
    if 0 < remaining < 100:
        filled = min(19, max(1, filled))
    color = 91 if remaining <= 10 else 93 if remaining <= 30 else 92
    bar = style("█" * filled, color) + style("░" * (20 - filled), 90)
    reset_text = "time unavailable"
    if isinstance(window.get("reset_at"), int) and 0 < window["reset_at"] < 253402300799:
        reset = datetime.fromtimestamp(window["reset_at"], timezone.utc)
        minutes = max(0, -int((datetime.now(timezone.utc) - reset).total_seconds() // 60))
        days, remainder = divmod(minutes, 1440)
        hours, mins = divmod(remainder, 60)
        countdown = f"{days}d {hours}h {mins}m" if label == "Weekly" else f"{days * 24 + hours}h {mins}m"
        reset_text = f"{reset.astimezone():%Y-%m-%d %H:%M %z} ({countdown + ' left' if minutes else 'due now'})"
    return [f"  {label:7}  {bar}  {remaining:6.3g}% left",
            f"           {style('Resets ' + reset_text, 90)}"]


def quota_profiles():
    try:
        _, active = read_active()
    except (ValueError, OSError):
        active = None
    for name, fingerprint in sorted(profile_ids().items()):
        yield name, fingerprint, active


def usage_tokens(name, fingerprint, active):
    data = active if active and identity(active) == fingerprint else read_saved(name)
    if identity(data) != fingerprint:
        raise ValueError("Saved authentication belongs to a different account.")
    return json.loads(data)["tokens"]


def account_quota(name, fingerprint, active):
    try:
        tokens = usage_tokens(name, fingerprint, active)
        usage = fetch_usage("usage", tokens)
        if usage.get("account_id") not in (None, tokens["account_id"]):
            return {"error": "Service returned a different account."}
        limits = usage.get("rate_limit") or {}
        windows = {row.get("limit_window_seconds"): row for row in
                   (limits.get("primary_window"), limits.get("secondary_window")) if isinstance(row, dict)}
        count = (usage.get("rate_limit_reset_credits") or {}).get("available_count")
        if type(count) is not int or count < 0:
            try:
                count = fetch_usage("rate-limit-reset-credits", tokens).get("available_count")
            except (OSError, ValueError, AttributeError):
                count = None
        return {"five_hour": windows.get(18000), "weekly": windows.get(604800),
                "credits": count if type(count) is int and count >= 0 else None}
    except urllib.error.HTTPError as error:
        return {"error": "Sign in again to check quota." if error.code == 401 else f"Quota unavailable (HTTP {error.code})."}
    except (OSError, ValueError, AttributeError):
        return {"error": "Could not read account quota."}


def quota_lines(name, fingerprint, active):
    lines = [style(name, "1;97")]
    quota = account_quota(name, fingerprint, active)
    if "error" in quota:
        return lines + ["  " + quota["error"]]
    lines.extend(quota_window_lines("5-hour", quota["five_hour"]))
    lines.extend(quota_window_lines("Weekly", quota["weekly"]))
    count = quota["credits"]
    availability = f"{count} available" if count is not None else "Availability unknown"
    lines.append(f"  Reset credits  {style(availability, 96 if count else 90)}")
    return lines


def show_quotas(redraw, inline, notify, inline_results):
    title = style("Account quota", "1;96")
    profiles = list(quota_profiles())
    if not profiles:
        return "No saved profiles to check."
    if inline:
        inline_results.clear()
        inline_results.update({profile[0]: ["  Waiting for quota..."] for profile in profiles})
        for index, profile in enumerate(profiles, 1):
            inline_results[profile[0]] = ["  Checking quota..."]
            notify(f"Checking {profile[0]} ({index}/{len(profiles)})...")
            inline_results[profile[0]] = quota_lines(*profile)[1:]
        return "Quota check complete."
    per_page = max(1, (shutil.get_terminal_size().lines - 6) // 8)
    pages = []
    headings = []
    for index, profile in enumerate(profiles, 1):
        if (index - 1) % per_page == 0:
            pages.append([])
        notify(f"Checking {profile[0]} ({index}/{len(profiles)})...")
        heading, *details = quota_lines(*profile)
        headings.append((heading, details))
        pages[-1].extend([f"  {index}  {heading}", *details, ""])
    page = 0
    selected = 0
    if redraw and sys.stdin.isatty():
        def render_selection(index):
            first = index // per_page * per_page
            lines = [title, "", "Left / Right: select   S or Enter: switch   Q or Esc: return", ""]
            for number in range(first, min(first + per_page, len(profiles))):
                heading, details = headings[number]
                marker = "> " if number == index else "  "
                lines.extend([style(f"{marker}{heading}", 96), *details, ""])
            draw_screen(lines, True)
        while True:
            choice, selected = navigation_input(render_selection, selected, len(profiles), "s", shortcuts=True)
            name = profiles[selected][0]
            if choice == "q":
                return "Quota check complete."
            if choice in ("s", f"s{selected + 1}"):
                return change_account(name, notify).message
            if choice == "d":
                result = remove_profile(name)
                if name not in profile_ids():
                    inline_results.pop(name, None)
                return result
            if choice == "e":
                folder = choose_folder(f"Save ZIP for {name} to")
                return f"Exported {name}:\n{export_active(folder, profile=name)}" if folder else "Export cancelled."
            if choice == "c":
                heading, *details = quota_lines(*profiles[selected])
                headings[selected] = (heading, details)
    while True:
        draw_screen([title, "", *pages[page], f"Page {page + 1}/{len(pages)}"], redraw)
        prompt = "Profile number to switch / Enter to return"
        if len(pages) > 1:
            prompt = "N next / P previous / " + prompt
        choice = input(style(f"{prompt} > ", 0)).strip().lower()
        if not choice or choice == "0":
            return "Quota check complete."
        if choice == "n":
            page = (page + 1) % len(pages)
        elif choice == "p":
            page = (page - 1) % len(pages)
        else:
            name = profile_at(choice, [profile[0] for profile in profiles])
            if name:
                return change_account(name, notify).message


def ask_profile(data):
    existing = next((name for name, value in profile_ids().items() if value == identity(data)), None)
    prompt = f"Profile name [{existing}]: " if existing else "Profile name (empty to cancel): "
    name = input(prompt).strip() or existing
    if name:
        return f"Saved profile: {save_profile(name, data)}"
    return "Cancelled."


def folder_picker_commands(title, package=False):
    if sys.platform == "win32":
        # Keep the title separate from the script and run the native picker in an STA.
        bundled = Path.home() / ".cache/codex-runtimes/codex-primary-runtime/dependencies/native/powershell/pwsh.exe"
        runtimes = (shutil.which("pwsh.exe") or (str(bundled) if bundled.is_file() else None),
                    shutil.which("powershell.exe"))
        script = """
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
[System.Windows.Forms.Application]::EnableVisualStyles()
[Console]::OutputEncoding = [System.Text.UTF8Encoding]::new($false)
$dialog = [System.Windows.Forms.FolderBrowserDialog]::new()
try {
    $dialog.Description = [Console]::In.ReadLine()
    if ($dialog.PSObject.Properties['UseDescriptionForTitle']) {
        $dialog.UseDescriptionForTitle = $true
    }
    $dialog.SelectedPath = [Environment]::GetFolderPath('UserProfile')
    if ($dialog.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) {
        [Console]::Write($dialog.SelectedPath)
    }
} finally {
    $dialog.Dispose()
}
"""
        if package:
            script = script.replace("FolderBrowserDialog", "OpenFileDialog")
            first = script.index("    $dialog.Description")
            last = script.index("    if ($dialog.ShowDialog()", first)
            script = (script[:first] + """
    $dialog.Title = [Console]::In.ReadLine()
    $dialog.Filter = 'Codex package (*.zip)|*.zip'
    $dialog.InitialDirectory = [Environment]::GetFolderPath('UserProfile')
""" + script[last:]).replace("$dialog.SelectedPath", "$dialog.FileName")
        encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
        for powershell in filter(None, runtimes):
            yield [powershell, "-NoProfile", "-STA", "-EncodedCommand", encoded], (title + "\n").encode(), False
    elif sys.platform == "darwin":
        script = """
on run argv
    try
        return POSIX path of (choose folder with prompt (item 1 of argv))
    on error number -128
        return ""
    end try
end run
"""
        if package:
            script = script.replace("choose folder", 'choose file of type {"zip"}')
        yield ["/usr/bin/osascript", "-e", script, title], b"", False
    elif sys.platform.startswith("linux") and (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        desktop = os.environ.get("XDG_CURRENT_DESKTOP", "").lower()
        tools = ("kdialog", "zenity") if "kde" in desktop else ("zenity", "kdialog")
        for tool in tools:
            path = shutil.which(tool)
            if path is not None:
                args = ([path, "--title", title, "--getexistingdirectory", str(Path.home())] if tool == "kdialog"
                        else [path, "--file-selection", "--directory", f"--title={title}",
                              f"--filename={Path.home()}/"])
                if package:
                    args = ([path, "--title", title, "--getopenfilename", str(Path.home()), "*.zip"]
                            if tool == "kdialog" else [path, "--file-selection", f"--title={title}", "--file-filter=*.zip"])
                yield args, b"", True


def choose_folder(title, package=False):
    for command, input_data, cancel_is_one in folder_picker_commands(title, package=package):
        try:
            result = subprocess.run(command, input=input_data, capture_output=True)
        except OSError:
            continue
        if result.returncode == 0:
            folder = os.fsdecode(result.stdout) if sys.platform.startswith("linux") else result.stdout.decode("utf-8")
            folder = folder.removesuffix("\r\n") if folder.endswith("\r\n") else folder.removesuffix("\n")
            if not folder:
                return None
            path = Path(folder)
            if path.is_dir() or package and path.is_file():
                return path
            raise ValueError("The selected location is not an accessible folder.")
        if cancel_is_one and result.returncode == 1 and not re.search(
            rb"(cannot open display|failed to open display|could not connect to display|could not load the Qt platform plugin)",
            result.stderr, re.IGNORECASE
        ):
            return None
    folder = input(f"{title} (paste folder path, or Enter to cancel): ").strip()
    if not folder:
        return None
    if len(folder) >= 2 and folder[0] in "'\"" and folder[-1] == folder[0]:
        folder = folder[1:-1]
    path = Path(folder).expanduser()
    if not path.is_dir() and not (package and path.is_file()):
        raise ValueError("Choose an existing folder.")
    return path


def credential_labels(data):
    try:
        token = json.loads(data)["tokens"].get("id_token", "")
        payload = token.split(".")[1]
        claims = json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))
        account = claims.get("https://api.openai.com/auth") or {}
        labels = (claims.get("email"), account.get("chatgpt_plan_type"))
        return tuple("".join(char for char in label if char.isprintable())[:100]
                     if isinstance(label, str) else "" for label in labels)
    except (ValueError, KeyError, IndexError, TypeError, AttributeError):
        return "", ""


def account_description(name):
    try:
        data = read_saved(name)
        try:
            _, active = read_active()
            if identity(active) == identity(data):
                data = active
        except (OSError, ValueError):
            pass
        return "  |  ".join(filter(None, credential_labels(data)))[:100]
    except (OSError, ValueError):
        return ""


def draw_screen(lines, redraw):
    prefix = "\033[2J\033[H" if redraw else "\n"
    print(prefix + "\n".join(lines), flush=True)


def read_key():
    if os.name == "nt":
        import msvcrt
        key = msvcrt.getwch()
        if key in ("\x00", "\xe0"):
            return {"K": "left", "M": "right"}.get(msvcrt.getwch(), "")
        return key
    import select
    import termios
    import tty
    descriptor = sys.stdin.fileno()
    previous = termios.tcgetattr(descriptor)
    try:
        tty.setcbreak(descriptor)
        key = os.read(descriptor, 1).decode("utf-8", errors="ignore")
        if key == "\x1b":
            sequence = ""
            for _ in range(2):
                if not select.select([descriptor], [], [], 0.06)[0]:
                    break
                sequence += os.read(descriptor, 1).decode("ascii", errors="ignore")
            return {"[D": "left", "[C": "right", "OD": "left", "OC": "right"}.get(sequence, key)
        return key
    finally:
        termios.tcsetattr(descriptor, termios.TCSADRAIN, previous)


def navigation_input(render, selected, count, switch_prefix, shortcuts=False):
    buffer = ""
    render(selected)
    print("Command > ", end="", flush=True)
    while True:
        key = read_key()
        if key in ("left", "right"):
            selected = (selected + (1 if key == "right" else -1)) % count
            buffer = ""
            render(selected)
            print("Command > ", end="", flush=True)
        elif key in ("\r", "\n"):
            print()
            return buffer.strip().lower() or f"{switch_prefix}{selected + 1}", selected
        elif key == "\x1b":
            print()
            return "q", selected
        elif key == "\x03":
            raise KeyboardInterrupt
        elif key == "\x04":
            raise EOFError
        elif key in ("\b", "\x7f"):
            if buffer:
                buffer = buffer[:-1]
                print("\b \b", end="", flush=True)
        elif key.isascii() and key.isprintable():
            if shortcuts and key.lower() in "saiercdtoqbg":
                print(key)
                return key.lower(), selected
            buffer += key
            print(key, end="", flush=True)


def profile_at(choice, profiles):
    if re.fullmatch(r"[0-9]{1,9}", choice):
        number = int(choice)
        if 1 <= number <= len(profiles):
            return profiles[number - 1]
    return None


def select_profile(action, redraw):
    profiles = sorted(profile_ids())
    if not profiles:
        raise ValueError("No saved profiles.")
    lines = [style(f"{action} profile", "1;96"), ""]
    lines.extend(f"  {number}  {name}" for number, name in enumerate(profiles, 1))
    draw_screen(lines, redraw)
    while True:
        choice = input("Profile number (Enter to cancel) > ").strip()
        if not choice or choice == "0":
            return None
        name = profile_at(choice, profiles)
        if name:
            return name
        draw_screen([*lines, "", "Choose one of the listed numbers."], redraw)


def remove_profile(name, *, confirm=True):
    if confirm and input(f"Remove '{name}' from the saved profiles? [y/N] ").strip().lower() != "y":
        return "Removal cancelled."
    with account_database(write=True) as db:
        row = db.execute("SELECT fingerprint FROM profiles WHERE name = ?", (name,)).fetchone()
        if row is None:
            raise ValueError("That profile is no longer saved.")
        fingerprint, = row

        def write_archive(stage):
            write_private(stage / "identity.sha256", fingerprint.encode("ascii"))
            snapshots = stage / "snapshots"
            snapshots.mkdir(mode=0o700)
            for stamp, data, checksum in db.execute(
                "SELECT stamp, auth, checksum FROM snapshots WHERE profile = ? ORDER BY id", (name,)
            ):
                if hashlib.sha256(data).hexdigest() != checksum or identity(data) != fingerprint:
                    raise ValueError("Cannot archive a profile with invalid saved authentication.")
                snapshot = snapshots / stamp
                snapshot.mkdir(mode=0o700)
                write_files(snapshot, data)

        archive = publish(store_path() / "removed-profiles", f"{name}-{uuid.uuid4().hex[:12]}", write_archive)
        db.execute("DELETE FROM profiles WHERE name = ?", (name,))
    return f"Removed profile: {name}. Recoverable in {archive}"


def quota_layout():
    try:
        settings = json.loads((store_path() / "settings.json").read_text(encoding="utf-8"))
        return "separate" if settings.get("quota_layout") == "separate" else "inline"
    except (OSError, ValueError, AttributeError):
        return "inline"


def change_quota_layout(current, redraw):
    draw_screen([
        style("Settings", "1;96"),
        f"Quota display: {current}",
        "",
        "  I  Inline, below the main menu",
        "  P  Separate quota screen",
    ], redraw)
    choice = input("Choose a layout (Enter to keep current) > ").strip().lower()
    if choice not in ("i", "p"):
        return current, "Settings unchanged."
    selected = "inline" if choice == "i" else "separate"
    store = store_path()
    store.mkdir(parents=True, exist_ok=True, mode=0o700)
    with tempfile.TemporaryDirectory(prefix=".settings-", dir=store) as temporary:
        path = Path(temporary) / "settings.json"
        write_private(path, json.dumps({"quota_layout": selected}).encode())
        path.replace(store / "settings.json")
    return selected, f"Quota display set to {selected}."


def menu_lines(inline_results, selected=0):
    profiles = profile_ids()
    try:
        _, current = read_active()
        fingerprint = identity(current)
        active = next((name for name, value in profiles.items() if value == fingerprint), "Unsaved account")
    except (ValueError, OSError):
        active = "No usable local sign-in"
    width = min(78, max(40, shutil.get_terminal_size().columns - 2))
    actions = [
        "  Selected:  S Switch   E Export   C Check quota   D Remove",
        "  General:   A Save active   I Import   R Refresh all",
        "  Transfer:  B Export all    G Import all",
        "             T Settings     O Sign out active   Q Exit",
    ]
    if width < 60:
        actions = ["  S Switch  E Export  C Check  D Remove",
                   "  A Save active  I Import  R Refresh",
                   "  B Export all  G Import all",
                   "  T Settings  O Sign out active  Q Exit"]
    lines = [
        style("CODEX ACCOUNTS", "1;96") + f"   Active: {active}",
        style("─" * width, 90),
        *actions,
        style("─" * width, 90),
    ]
    if not inline_results:
        lines.extend([
            style("Saved profiles", "1;97"),
            *[f"     {name}" + ("  " + style("active", 92) if name == active else "")
              for index, name in enumerate(sorted(profiles), 1)],
            "",
        style("A: save active account   R: load quotas", 90),
        ])
        if not profiles:
            lines.insert(7, "  No profiles saved. Press A to save the current account.")
        return lines

    names = list(inline_results)
    selected = min(selected, len(names) - 1)
    compact = width < 74
    header = ("   ACCOUNT       5H LEFT  WEEK LEFT  RESET"
              if compact else "   ACCOUNT               5-HOUR LEFT          WEEKLY LEFT        RESETS")
    lines.append(style(header, "1;97"))
    # Reserve space for controls, selected-account details, status and input.
    visible = max(1, shutil.get_terminal_size().lines - 19)
    first = min(max(0, selected - visible + 1), max(0, len(names) - visible))
    for index in range(first, min(first + visible, len(names))):
        name = names[index]
        details = inline_results[name]
        plain = [re.sub(r"\x1b\[[0-9;]*m", "", line) for line in details]

        def remaining(label):
            line = next((line for line in plain if line.strip().startswith(label)), "")
            match = re.search(r"([\d.]+)% left", line)
            if not match:
                return "--" if compact else "  unavailable"
            value = float(match[1])
            if compact:
                return f"{value:g}%"
            filled = min(8, max(0, round(value * 8 / 100)))
            color = 91 if value <= 10 else 93 if value <= 30 else 92
            bar = style("█" * filled, color) + style("░" * (8 - filled), 90)
            return f"{bar} {value:>3g}%"

        credits = next((line.split("Reset credits", 1)[1].strip() for line in plain if "Reset credits" in line), "--")
        credits = credits.removesuffix(" available").replace("Availability unknown", "--")
        marker = " >" if index == selected else "  "
        label = name[:10 if compact else 18] + (" *" if name == active else "")
        # Apply highlight only to the name so capacity colors stay meaningful.
        lead = f"{marker} {label:<14}" if compact else f"{marker} {label:<22}"
        if index == selected:
            lead = style(lead, "1;96")
        row = (f"{lead} {remaining('5-hour'):<8} {remaining('Weekly'):<10} {credits}"
               if compact else f"{lead} {remaining('5-hour')}      {remaining('Weekly')}      {credits}")
        lines.append(row)
    if len(names) > visible:
        lines.append(style(f"  Profiles {first + 1}-{min(first + visible, len(names))} of {len(names)}", 90))
    lines.extend([
        style("─" * width, 90),
        style(f"{names[selected]}   " + ("ACTIVE ACCOUNT" if names[selected] == active else "SELECTED FOR SWITCH"), "1;97"),
        style((account_description(names[selected]) or "Account details unavailable in saved credentials.")[:width], 90),
        *inline_results[names[selected]],
        "",
        style("Left/Right select | Enter switch | Q or Esc exit", 90),
    ])
    return lines



def terminal_menu():
    inline_results = {name: ["  Press C to check quota."] for name in sorted(profile_ids())}
    redraw = can_redraw()
    if redraw:
        print("\033[?1049h", end="", flush=True)
    status = ""
    layout = quota_layout()
    selected = 0

    def notify(message):
        if redraw:
            draw_screen([*menu_lines(inline_results, selected), style(message, 96)], True)
        else:
            print(message, flush=True)

    try:
        if redraw and sys.stdin.isatty():
            try:
                status = show_quotas(redraw, True, notify, inline_results)
            except (OSError, ValueError) as error:
                status = style(f"Quota check stopped: {error}", 91)
        while True:
            def render_selection(index):
                lines = menu_lines(inline_results, index)
                if status:
                    lines.append(status)
                draw_screen(lines, redraw)

            if inline_results and redraw and sys.stdin.isatty():
                selected = min(selected, len(inline_results) - 1)
                choice, selected = navigation_input(render_selection, selected, len(inline_results), "s", shortcuts=True)
            else:
                render_selection(selected)
                choice = input(style("Select an option › ", 0)).strip().lower()
            try:
                names = list(inline_results)
                selected = min(selected, max(0, len(names) - 1))
                name = names[selected] if names else None
                if choice in ("q", "0"):
                    return
                if choice.startswith("s") and choice != "s":
                    choice = "s" if choice == f"s{selected + 1}" else choice
                if choice in ("s", "e", "c", "d") and name is None:
                    raise ValueError("Save or import a profile first.")
                if choice == "s":
                    status = change_account(name, notify).message
                elif choice == "a":
                    status = ask_profile(read_active()[1])
                    for label in sorted(profile_ids()):
                        inline_results.setdefault(label, ["  Press C to check quota."])
                elif choice == "i":
                    notify("Choose the exported ZIP package...")
                    folder = choose_folder("Import a Codex ZIP package", package=True)
                    status = ask_profile(read_package(folder)) if folder is not None else "Import cancelled."
                    for label in sorted(profile_ids()):
                        inline_results.setdefault(label, ["  Press C to check quota."])
                elif choice == "e":
                    notify(f"Choose an export destination for {name}...")
                    folder = choose_folder(f"Save ZIP for {name} to")
                    if folder is None:
                        status = "Export cancelled."
                    else:
                        notify(f"Exporting {name}...")
                        status = f"Exported {name}:\n{export_active(folder, profile=name)}"
                elif choice == "b":
                    folder = choose_folder("Save all accounts as a ZIP")
                    if folder is None:
                        status = "Group export cancelled."
                    else:
                        notify("Verifying and exporting all profiles...")
                        status = f"Exported all profiles:\n{export_all(folder)}"
                elif choice == "g":
                    package = choose_folder("Import all accounts from a group ZIP", package=True)
                    if package is None:
                        status = "Group import cancelled."
                    else:
                        notify("Verifying all accounts in the group ZIP...")
                        saved = import_all(package)
                        status = f"Imported {len(saved)} profiles: " + ", ".join(saved)
                        for label in sorted(profile_ids()):
                            inline_results.setdefault(label, ["  Press C to check quota."])
                elif choice == "c":
                    notify(f"Checking {name}...")
                    fingerprint = profile_ids()[name]
                    try:
                        _, active = read_active()
                    except (OSError, ValueError):
                        active = None
                    inline_results[name] = quota_lines(name, fingerprint, active)[1:]
                    status = f"Updated quota for {name}."
                elif choice == "r":
                    status = show_quotas(redraw, layout == "inline", notify, inline_results)
                elif choice == "o":
                    status = change_account(None, notify).message
                    for label in sorted(profile_ids()):
                        inline_results.setdefault(label, ["  Press C to check quota."])
                elif choice == "d":
                    status = remove_profile(name)
                    if name not in profile_ids():
                        inline_results.pop(name, None)
                        selected = min(selected, max(0, len(inline_results) - 1))
                elif choice == "t":
                    layout, status = change_quota_layout(layout, redraw)
                else:
                    status = style("Press one of the displayed shortcut letters.", 93)
            except (OSError, ValueError, subprocess.SubprocessError) as error:
                status = style(f"Operation stopped: {error}", 91)
    finally:
        if redraw:
            print("\033[?1049l", end="", flush=True)


def main():
    parser = argparse.ArgumentParser()
    actions = parser.add_mutually_exclusive_group()
    actions.add_argument("--export-active", action="store_true")
    actions.add_argument("--add-active", metavar="NAME")
    actions.add_argument("--import-package", nargs=2, metavar=("FOLDER", "NAME"))
    actions.add_argument("--export-all", action="store_true")
    actions.add_argument("--import-all", metavar="ZIP")
    actions.add_argument("--web", action="store_true", help="Open the local web dashboard")
    parser.add_argument("--port", type=int, default=0, help="Local web port (default: automatic)")
    parser.add_argument("--no-browser", action="store_true", help="Print the dashboard URL without opening it")
    arguments = parser.parse_args()
    try:
        if arguments.web:
            from accounts_web import run_web
            run_web(arguments.port, open_browser=not arguments.no_browser)
        elif arguments.export_active:
            print(export_active())
        elif arguments.add_active:
            print(save_profile(arguments.add_active, read_active()[1]))
        elif arguments.import_package:
            folder, name = arguments.import_package
            print(save_profile(name, read_package(Path(folder))))
        elif arguments.export_all:
            print(export_all())
        elif arguments.import_all:
            print("Imported profiles: " + ", ".join(import_all(Path(arguments.import_all))))
        else:
            terminal_menu()
    except (EOFError, KeyboardInterrupt):
        print()
    except (OSError, ValueError) as error:
        parser.exit(1, f"{error}\n")


if __name__ == "__main__":
    main()
