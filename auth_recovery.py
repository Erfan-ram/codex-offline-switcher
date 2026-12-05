"""Direct OAuth refresh of saved credentials, with no CLI or login flow."""
import base64
from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
import time
import urllib.error
import urllib.request
import codex_accounts as accounts

TOKEN_URL = 'https://auth.openai.com/oauth/token'
CLIENT_ID = 'app_EMoamEEZ73f0CkXaXp7hrann'
LOGIN_REQUIRED = 'نیاز به لاگین مجدد اکانت'
PERMANENT_CODES = {'invalid_grant', 'refresh_token_expired', 'refresh_token_reused',
                   'refresh_token_invalidated', 'invalid_refresh_token', 'refresh_token_revoked'}

class RecoveryError(ValueError):
    def __init__(self, message, *, login_required=False):
        super().__init__(message)
        self.login_required = login_required

@contextmanager
def refresh_lock():
    """Serialize token exchange and persistence across switcher processes."""
    root = accounts.store_path()
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = root / '.auth-refresh.lock'
    if path.is_symlink():
        raise RecoveryError('قفل تازه‌سازی معتبر نیست؛ پروفایل تغییر نکرد.')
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
                    raise RecoveryError('تازه‌سازی دیگری در جریان است؛ کمی بعد دوباره بررسی کن.') from None
                time.sleep(.1)
        try:
            yield
        finally:
            if os.name == 'nt':
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)

def _claims(token):
    try:
        payload = token.split('.')[1]
        result = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
        return result if isinstance(result, dict) else {}
    except (ValueError, IndexError, AttributeError):
        return {}

def refreshed_copy(data):
    """Return (credential, safe error or None); never log tokens or server bodies."""
    obj = json.loads(data)
    accounts.identity(data)
    tokens = obj['tokens']
    refresh = tokens.get('refresh_token')
    if not isinstance(refresh, str) or not refresh.strip():
        return data, RecoveryError(LOGIN_REQUIRED + '؛ مجوز تازه‌سازی در پروفایل موجود نیست.', login_required=True)
    provenance = tokens.get('oauth_provenance') or {}
    if not isinstance(provenance, dict) or provenance.get('issuer', 'https://auth.openai.com') != 'https://auth.openai.com':
        return data, RecoveryError('مرجع ورود این پروفایل پشتیبانی نمی‌شود؛ اطلاعات ورود ارسال نشد.')
    client_id = provenance.get('client_id') or CLIENT_ID
    if not isinstance(client_id, str) or not client_id.strip():
        return data, RecoveryError('شناسهٔ برنامهٔ ورود معتبر نیست؛ پروفایل حفظ شد.')
    request = urllib.request.Request(TOKEN_URL, data=json.dumps({'client_id': client_id,
        'grant_type': 'refresh_token', 'refresh_token': refresh, 'refresh_reason': 'forced'}).encode(),
        headers={'Content-Type': 'application/json', 'Accept': 'application/json'}, method='POST')
    try:
        with urllib.request.build_opener(accounts.NoRedirect()).open(request, timeout=15) as response:
            payload = json.loads(response.read(65537))
    except urllib.error.HTTPError as error:
        try:
            rejection = json.loads(error.read(65536))
            detail = rejection.get('error') if isinstance(rejection, dict) else None
            code = (detail.get('code') or detail.get('type')) if isinstance(detail, dict) else detail
        except (ValueError, OSError):
            code = None
        finally:
            error.close()
        if error.code in (400, 401) and isinstance(code, str) and code.lower() in PERMANENT_CODES:
            return data, RecoveryError(LOGIN_REQUIRED + '؛ سرویس مجوز تازه‌سازی ذخیره‌شده را رد کرد.', login_required=True)
        return data, RecoveryError(f'تازه‌سازی فعلاً انجام نشد (HTTP {error.code})؛ نیاز به ورود مجدد تأیید نشده است.')
    except (OSError, ValueError):
        return data, RecoveryError('نتیجهٔ تازه‌سازی به‌علت ارتباط یا پاسخ نامعتبر مشخص نیست؛ نیاز به ورود مجدد تأیید نشده است.')
    if not isinstance(payload, dict) or not isinstance(payload.get('access_token'), str) or not payload['access_token'].strip():
        return data, RecoveryError('پاسخ تازه‌سازی معتبر نبود؛ پروفایل اصلی حفظ شد.')
    for key in ('access_token', 'id_token'):
        claim = _claims(payload.get(key, '')).get('https://api.openai.com/auth') or {}
        account = claim.get('chatgpt_account_id') if isinstance(claim, dict) else None
        if account and account != tokens['account_id']:
            return data, RecoveryError('هویت پاسخ تازه‌سازی با حساب انتخاب‌شده مطابق نبود؛ پروفایل اصلی حفظ شد.')
    for key in ('access_token', 'refresh_token', 'id_token'):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            tokens[key] = value
    obj['last_refresh'] = datetime.now(timezone.utc).isoformat().replace('+00:00', 'Z')
    updated = json.dumps(obj, ensure_ascii=False).encode()
    return updated, None
