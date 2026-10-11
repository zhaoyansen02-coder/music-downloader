# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Project

Single-file desktop GUI music downloader (Python + Tkinter, **no yt-dlp**), shipped as onefile exe via PyInstaller. Three self-implemented Chinese music platforms (pure `urllib.request` HTTP, no third-party HTTP client):

- **`music_downloader.py`** (~1300 lines) — GUI shell + orchestrator + shared UI utilities (THEMES/ACCENTS/parse_color/sanitize_name/LogForwarder/find_ffmpeg). Copies constants/helpers from `D:\Code\First Project\copy_capture.py` (cross-project copy, NOT import).
- **`platform_kugou.py`** — 酷狗音乐 (`privilege_lite` + `v5/url` + MD5 signature). **Needs to run on user's local machine** — cloud server IPs trigger CAPTCHA on Kugou.
- **`platform_netease.py`** — 网易云音乐 (old `/api/*` GET endpoints; weapi/eapi endpoints return 200 empty body due to risk control). **QR login is blocked by code 8821 security risk control** (permanent as of 2026-10), must use manual Cookie paste; free songs download anonymously.
- **`platform_qqmusic.py`** — QQ音乐 (Android-style `musicu.fcg` with new `music.vkey.GetVkey/UrlGetVkey` + `music.audioCdnDispatch.cdnDispatch` CDN; ptlogin QR login). **QR login works** via mobile QQ app (not QQ Music app). Note: filename format is `{prefix}{mid}{mid}.mp3` (mid appears twice when no media_mid).

汽水音乐 (`platform_soda.py`) was removed in commit `80f7152` — `/luna/pc/track_v2` endpoint is locked behind bdticket device fingerprint, cannot be obtained via pure HTTP (only 30s preview returned). Don't re-add.

This is an **independent project** at `D:\Code\音乐下载工具` — no shared git, no imports with `D:\Code\First Project`. **No GitHub remote**, do NOT auto-push.

## Commands

`python` is not reliably on PATH (broken WindowsApps stub). Use the real interpreter:

```powershell
$py = "C:\Users\Administrator\AppData\Local\Programs\Python\Python312\python.exe"
```

- Run from source (opens GUI): `& $py music_downloader.py`
- Syntax check: `& $py -m py_compile music_downloader.py platform_kugou.py platform_netease.py platform_qqmusic.py`
- Kill running exe before rebuilding (WinError 5 file lock):
  ```powershell
  Get-Process -Name "音乐下载工具" -ErrorAction SilentlyContinue | Stop-Process -Force
  & $py -m PyInstaller --noconfirm --clean "音乐下载工具.spec"
  ```
- No test framework. Verify with inline `& $py -c "..."` scripts that import the module, build a hidden `tk.Tk()` + app, and assert widget state; or test pure platform functions offline without GUI (parse_url, fetch_song, etc. are network-only but don't need Tk).

## Architecture

**Threading model (same as First Project):** network/downloads/ffmpeg run in background `threading.Thread`s. Threads must never touch Tk widgets; push tuples into `self.msg_q` (`queue.Queue`), drained by `_poll_queue` on `root.after(100, ...)`.

### Platform module unified interface (pure functions, no GUI)

Each `platform_*.py` exposes:

- `PLATFORM_KEY`, `PLATFORM_NAME`, `REQUIRES_LOGIN` (bool; False for 网易云/QQ since free songs work anonymously), `LOGIN_NOTE` (string shown in login dialog tip)
- `parse_url(url) -> {"kind":"song"|"playlist", "id":..., "id_type":...} | None`
  - QQ: short links (`c6.y.qq.com/.../u?__=...`) must be HTTP-resolved BEFORE regex matching; pure numeric `songDetail/xxx` or `?songid=xxx` are **songid** (not songmid), must be converted via `_songid_to_mid()` before use
- `login_qr() -> (qr_png_bytes, session)`; `login_poll(session, stop_event) -> auth | {"__error__":"risk",...} | None`; `is_logged_in(auth) -> bool`; `login_cookie(cookie_str) -> auth | None`
- `fetch_song(song_id, auth) -> {title,artist,album,cover_url}`, `fetch_audio(song_id, auth) -> (url, {ext,headers})`, `fetch_lyrics(song_id, auth) -> lrc_str|None`, `fetch_playlist(playlist_id, auth) -> (title, [ids])`
- For QQ, fetch_* entry points call `_ensure_songmid()` which auto-converts numeric songid to songmid, so the orchestrator doesn't need to know about id_type.

### Cookie handling critical points

- **NetEase/QQ `_clean_cookie()`**: when user copies Cookie from Chrome DevTools, the next HTTP header line (e.g. `priority\nu=0,i`) is accidentally included. Truncate at the first `\r`/`\n` (HTTP header values cannot contain bare newlines — anything after is contamination), then split on `;` and only keep valid `key=value` pairs (no spaces in key, key doesn't start with `:`).
- **QQ `_set_cookies()`**: ptlogin's `check_sig` returns multiple Set-Cookie headers with the same name (e.g. `p_skey=<real>` for graph.qq.com domain then `p_skey=<empty>; Expires=1970` to clear other domains). When iterating, if a non-empty value exists for a key and a new value is empty (cookie deletion), skip — do NOT overwrite.

### Orchestrator (`music_downloader.py`)

- `PLATFORMS = [platform_kugou, platform_netease, platform_qqmusic]`
- `download_song`/`download_playlist`: check `getattr(platform, "REQUIRES_LOGIN", True) and not platform.is_logged_in(auth)` to skip forced login for platforms where anonymous download works
- `_refresh_login_state` shows three states: "✓ 已登录" / "免费可下" / "未登录"
- `_do_manual_cookie` creates Toplevel dialog with Text input, calls `platform.login_cookie(cookie_str)`, saves auth on success
- Config: `music_config.json` next to exe/source; `platform_auth[platform_key]` stores per-platform auth dicts
- ffmpeg is invoked with list args + `subprocess.CREATE_NO_WINDOW` to embed ID3/cover and convert to 320k MP3.

### QQ music specifics (current working endpoints, do not revert to old ones)

- **musicu.fcg comm template**: `ct=11, cv=20090008` Android client style with `QIMEI36/OpenUDID/traceid/qq/authst/tmeLoginType=2/format=json/inCharset=utf8/outCharset=utf-8`. The old `ct=19/cv=1859 + MD5 "zzc"+sign` was obsolete and CDN returned 404.
- **vkey endpoint**: `music.vkey.GetVkey` / `UrlGetVkey` param `{uin, filename:[M{prefix}{mid}{mid}.mp3], guid, songmid:[mid], songtype:[0], ctx:0}` (no loginflag/platform/fromtag).
- **CDN**: call `music.audioCdnDispatch.cdnDispatch/GetCdnDispatch` first for current sip list; iterate hosts with both http/https and a `Range: bytes=0-1023` probe before returning.
- **ptlogin flow**: ptqrshow → qrsig → hash33 → ptqrlogin (u1 must be `https://graph.qq.com/oauth2.0/login_jump`, js_ver=20102616, action=float_ms) → ptuiCB code 0 → check_sig (follow=False, extract p_skey) → graph.qq.com/oauth2.0/authorize POST (g_tk=hash33(p_skey,5381)) → code from 302 Location → QQConnectLogin.LoginServer/QQLogin for musicid+musickey.
- `hash33(s, h=0)`: `h=(h<<5)+h+ord(c); return 2147483647 & h`; default `h=0` for ptqrtoken, `h=5381` for g_tk.

## Environment notes

- Cloud server with VPN (Pioneer 加速器 TUN mode) is for First Project's YouTube traffic — this music tool targets domestic Chinese services that connect direct; do NOT route through proxy.
- ffmpeg.exe + ffprobe.exe must be manually placed in `bin/` (gitignored), copied from `D:\Code\First Project\bin\` on a fresh clone.
- Language: always reply to user in Chinese.
- No VIP/DRM bypass: detect empty URL/purl (paid tracks) and skip with message; never patch code to force free downloads of premium tracks.
- Commit locally only (no remote); commit messages end with `Co-Authored-By: Claude Code <noreply@anthropic.com>`.
