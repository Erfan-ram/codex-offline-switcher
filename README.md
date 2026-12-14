# Codex Offline Switcher

A terminal tool for managing saved Codex accounts. It copies the file-backed authentication from `CODEX_HOME` (default `~/.codex`) into named profiles. Switching preserves the existing Codex configuration, skills, history and sessions.

![Terminal menu and quota output with sample profiles](docs/terminal-preview.png)

## Run

Requires Python 3.11 or newer. Keep the files from the repository together. Installations that store credentials in the OS keyring are outside the supported workflow.

### Web dashboard

```sh
python3 codex_accounts.py --web
```

On Windows, use `py -3 codex_accounts.py --web`. The dashboard opens in your browser and uses the same local SQLite accounts as the terminal. Use it to switch accounts, check limits, and transfer single profiles or group ZIPs. The server listens on `127.0.0.1` on your own computer. Each user runs their own copy. Press Ctrl+C in the terminal to stop it. Add `--no-browser` to print the URL, or `--port 8765` to choose a port.

The Persian dashboard bundles the [Vazirmatn](https://github.com/rastikerdar/vazirmatn) font under the [SIL Open Font License](web/fonts/OFL.txt). Its **حالت ترمینال** button opens the account menu in Command Prompt on Windows, Terminal on macOS, or an available graphical terminal emulator on Linux.

Use **به‌روزرسانی برنامه** in the sidebar to check the current installed commit against the latest commit on this repository's `main` branch. Review the commit summary, then choose **نصب نسخهٔ جدید**. No Git installation is needed. The updater downloads that exact revision from GitHub, validates the ZIP and Python imports, backs up the current application files under `app-update-backups/`, and replaces application code and web assets only. Accounts, SQLite databases, saved credentials, config, history, exports, backups and desktop launchers are preserved. A failed file replacement restores the previous files. After installation the local dashboard restarts on the same port and the page reconnects automatically; if reconnection fails, reopen the desktop shortcut. Installed revision metadata lives in `.installed-version.json`. Updates require Internet access and write access to the installation directory. A development Git checkout is protected from this updater; use Git to update that checkout instead.

The profile table shows quota progress bars and distinguishes pending checks from errors. Use **خروجی همه** above the table for a group ZIP, or **خروجی ZIP** in profile details for a single account. **ورود ZIP** detects single and group packages automatically. A single-account package requires a profile name, while a group package retains its saved names.

Each account row has a **وارم‌آپ** button, with confirmation for that specific account. After warm-up finishes, its quota is fetched again, even if automatic refresh is off. The switch beside **به‌روزرسانی سهمیه‌ها** enables or disables automatic quota polling every minute. Your choice is remembered in this browser. Manual refresh and the initial dashboard quota check remain available while automatic polling is off; a request already in progress is allowed to finish.

Use **ذخیرهٔ ورود فعلی** on the home page to save the account already signed into Codex, including an account that has no saved profile yet. The active-account card also offers a save button for an unsaved account. This copies the existing file-backed credentials without starting a login or changing the active account.

Select a profile and choose **وارم‌آپ** to send exactly one `gpt-6.2-sol` request with the hosted `web_search` tool explicitly selected. It asks for one search of public official sources about the latest Python release, with a short summary and no saved conversation. No account details or local files are included in the search. The result confirms whether a completed web search was observed and reports the five-hour quota before and after. This consumes real quota; a one-percent decrease or a quota-window start, extension or reset is not guaranteed. No extra requests are sent to force a percentage change. Requests are not retried automatically, and each account has a one-minute cooldown. A failed or interrupted request may still consume quota. Warm-up uses the existing credential without switching accounts, refreshing tokens, logging in or logging out. Unmeasurable or exhausted five-hour quota prevents the request. A rejected sign-in (401) can be checked with **تازه‌سازی ورود**. This requires network access and model/web-search availability for the selected account.

Authentication refresh needs **no installed Codex CLI**. The Python program sends the existing refresh grant directly to `https://auth.openai.com/oauth/token`, using the saved OAuth client ID where available. It makes no model request and starts no login, browser or logout flow. Only the trusted OpenAI issuer is supported; redirects are refused. Refreshed credentials are saved as a new SQLite snapshot, preserving previous snapshots and unknown credential metadata. A private recovery package in `auth-refresh-backups/` also retains rotated credentials before the database update. The active desktop authentication is never overwritten: refreshing its profile only copies its latest live credential into the saved profile, leaving the running Codex responsible for its own rotation. Close this account's Codex on other computers before refreshing to avoid competing token rotations.

Every dashboard quota check, whether manual or automatic, attempts one direct refresh when the saved access token is rejected with 401, then checks quota again. Healthy accounts and non-authentication errors do not trigger rotation. A process lock serializes refresh and persistence between local switcher instances. Temporary failures have a 60-second retry cooldown. Only an explicit refresh rejection such as `invalid_grant`, an expired/reused/revoked refresh token, or a missing refresh grant produces **نیاز به لاگین مجدد اکانت**. Network errors, timeouts, generic 401 responses, rate limits and server errors do not prove that login is required. Definitive failures are not retried for the same saved credential during that server run; importing or saving a fresh credential enables recovery again. Profiles are never deleted by recovery. **تازه‌سازی ورود** remains available for a manual check. A valid credential exported from another machine may also replace an unusable saved grant without a new login on this computer.

Drop one single-account or group ZIP anywhere on the dashboard, or choose it through **ورود ZIP**. The dashboard verifies the package and previews its profile names, emails and plans when available. Nothing is imported until you choose **تأیید و ذخیره**. Single-account packages let you choose the profile name; group packages keep their names and resolve conflicts using the existing import rules. Cancel to leave saved profiles unchanged.

The account table shows how many banked usage resets remain. Select a profile and choose **ریست سهمیه** to review and redeem one available reset. The dashboard checks that account's limits and reset count again after redemption. [OpenAI's guide to banked resets](https://help.openai.com/en/articles/20001498-how-resets-work-in-codex) explains which limits are eligible.

### Terminal

On Windows, run:

```powershell
py -3 codex_accounts.py
```

On macOS and Linux, run:

```sh
python3 codex_accounts.py
```

The dashboard checks saved accounts on startup and shows remaining five-hour and weekly capacity. Use Left/Right to select an account. The selected account's saved email and plan appear below the table when available. These labels come from saved token claims and may differ from the current subscription.

| Key | Action |
| --- | --- |
| S or Enter | Switch to the selected account |
| E | Export the selected account as a ZIP |
| C | Check the selected account's quota |
| D | Remove the selected saved profile |
| A | Save this computer's active account as a profile |
| I | Import a ZIP package |
| B | Export all saved profiles in one ZIP |
| G | Import all profiles from a group ZIP |
| R | Refresh all account quotas |
| T | Display settings |
| O | Deactivate the active account on this computer |
| Q or Esc | Exit |

Letter shortcuts act immediately in an interactive terminal. Save open work before switching or deactivating an account. After a successful switch, the terminal and web dashboard reopen recognized desktop apps that were running. Only apps detected as running before the switch are reopened; a closed Codex, ChatGPT or VS Code is not started. On Windows, packaged WindowsApps clients are activated through their registered AppUserModelID, while regular desktop executables keep their detected path. Windows PowerShell is used for Appx discovery because that module may be unavailable in PowerShell 7. On macOS, Codex is reopened last only if it was running. **O** and the web dashboard’s **غیرفعال‌کردن حساب** save the latest local sign-in to a profile before clearing the active sign-in file. If the account has no saved profile yet, the switcher creates one. Select that profile to reactivate it with the saved credentials. Deactivation does not send an OpenAI logout request. Removal archives a profile in the local removed-profiles directory for recovery. A profile's removal leaves the active Codex sign-in in place.

## Local account database

Saved accounts and their credential snapshots are stored in `accounts.sqlite3` in the switcher's user data directory. On macOS this is `~/Library/Application Support/CodexAccountSwitcher`. On Windows it is `%LOCALAPPDATA%\CodexAccountSwitcher`, and on Linux it is `$XDG_DATA_HOME/CodexAccountSwitcher` or `~/.local/share/CodexAccountSwitcher`.

The first profile operation copies existing profiles and their verified snapshots into SQLite in one transaction. The old `profiles/` directory is retained for rollback. Use the same switcher version after migration because older versions still use that directory. The database contains sign-in credentials. Keep it private and use the ZIP export when transferring accounts.

## Transfer a profile

The import and export menu options use the Windows folder dialog through PowerShell, the macOS folder dialog through `osascript`, or `kdialog`/`zenity` on a Linux desktop. Import selects a ZIP file. Export creates a new ZIP under the selected destination. Older package directories are also accepted through the command-line import option or the text fallback. If a desktop picker is unavailable, enter the path at the terminal prompt.

**Use each Codex account on only one computer at a time with this tool.** Close Codex on the source computer before using the transferred profile on the destination. The tool copies the sign-in credentials, and concurrent use can cause token refresh conflicts.

Select the source profile and press E. Copy the resulting ZIP privately to the destination and press I to import it. The archive contains auth.json, SHA256.txt and manifest.txt. Treat the ZIP like a password and keep it out of Git.

Profile management is local. **Check quota and reset credits** makes an authenticated read to ChatGPT and reports the five-hour and weekly limits, the reset countdown, and any available reset credits. It uses the existing access token.

The terminal and live quota check have been exercised on Windows. Account changes were tested with dummy credentials on Windows. Native macOS and Linux runs are unverified.

## Transfer all accounts

Press **B — Export all** and choose a destination folder. On the other computer, run this version and press **G — Import all** to select the group ZIP. Every profile checksum is verified before importing starts. Matching accounts update their existing profile. A conflicting name for a different account receives a numeric suffix. Imported profiles do not become active automatically.

Command-line alternatives are --export-all and --import-all /path/to/group.zip. These are available on Windows, macOS and Linux. Group exports contain credentials for every saved account. Keep them private.

The dashboard checks for application updates on startup, every five minutes while visible, and when returning to the tab. A new-version badge beside the sidebar update button and a banner indicate an available update. Installation still requires your confirmation. Background check failures preserve the last known update status and do not interrupt account operations.

On Windows, switching now force-stops ChatGPT/Codex Desktop before replacing authentication; save work first. VS Code retains its normal-close grace period. The home-page switch **بازکردن پس از سوییچ** controls whether previously running applications are reopened after a successful switch. Its choice is saved in this browser. When off, programs stay closed; closing and verification still happen before the account change. This switch does not open applications that were already closed.
