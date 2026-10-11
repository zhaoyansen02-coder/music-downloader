# -*- coding: utf-8 -*-
"""汽水音乐（SodaMusic / qishui）平台模块（自研接口，纯函数，无 GUI 依赖）。

接口逆向自汽水 PC 客户端（luna_pc 3.5.1）：
- 扫码登录：passport/web/get_qrcode + check_qrconnect（抖音护照 JSSDK web 流程，二维码即 PNG，sessionid 存 Set-Cookie）
- 单曲：luna/pc/track_v2（sessionid 鉴权）
- 音频解密：AES-128-CTR，MP4 box 遍历（spade_a → 密钥）
- 歌词/歌单：分享页 HTML 内嵌 _ROUTER_DATA

⚠ 字段名据逆向整理，真机验证时以真实响应校准。
"""

import os
import re
import json
import base64
import urllib.request
import urllib.parse

PLATFORM_KEY = "soda"
PLATFORM_NAME = "汽水音乐"
# 扫码登录回调域名 bff-pc.qishui.com 已被汽水服务端下线（404），抖音 App 扫码会显示
# 「无法访问页面」；故首选「一键登录」读本机汽水 PC 客户端的 sessionid。
LOGIN_NOTE = "汽水扫码登录已失效（服务端调整）；请用「一键登录」读取本机已登录的汽水 PC 客户端"

BASE = "https://api.qishui.com"
UA_PC = "LunaPC/3.5.1"
UA_WEB = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120 Safari/537.36")
UA_AUDIO = "libcurl-agent/1.0"

# 扫码登录（抖音护照 JSSDK web 流程）—— 老的 luna_pc 客户端参数已被服务器判过期（error 4031）
QR_QUERY = {
    "passport_jssdk_version": "2.4.13",
    "passport_jssdk_type": "normal",
    "is_from_ttaccountsdk": "1",
    "aid": "386088",
    "next": "https://api.qishui.com",
    "need_logo": "false",
    "need_short_url": "false",
    "is_new_login": "1",
}
POLL_QUERY = {
    "passport_jssdk_version": "2.4.13",
    "passport_jssdk_type": "normal",
    "is_from_ttaccountsdk": "1",
    "aid": "386088",
    "iid": "27960026095955",
}

# track_v2 固定 query（PC 客户端，与登录无关）
QUERY = ("aid=386088&app_name=luna_pc&region=cn&iid=27960026095955"
         "&version_name=3.5.1&version_code=30050100&channel=official"
         "&device_platform=windows&device_type=Windows")

_TRACK_ID_RE = re.compile(r"(?:track_id[=/]|share/track/)(\d+)")
_PLAYLIST_ID_RE = re.compile(r"(?:playlist_id[=/]|share/playlist/)(\d+)")
_SHORT_RE = re.compile(r"qishui[^/]*/[sS]/([\w\-]+)")


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _http(url, method="GET", body=None, headers=None, timeout=30):
    """返回 (body_bytes, resp_headers_dict)。body 为 dict 时按 JSON 编码。"""
    data = body
    if isinstance(body, dict):
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    elif isinstance(body, str):
        data = body.encode("utf-8")
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read(), dict(resp.headers)


def _http_json(url, method="GET", body=None, headers=None, timeout=30):
    data, _ = _http(url, method=method, body=body, headers=headers, timeout=timeout)
    if not data:
        return None
    return json.loads(data.decode("utf-8", "replace"))


def _resolve(url):
    """跟随短链重定向，返回最终 URL（失败返回原 URL）。"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.geturl()
    except Exception:
        return url


def _share_page(track_id):
    """构造单曲分享页 URL（真机校准域名格式）。"""
    return f"https://www.qishui.com/share/track/{track_id}"


# ---------------------------------------------------------------------------
# 链接解析
# ---------------------------------------------------------------------------
def parse_url(url):
    if not url:
        return None
    if "qishui" not in url and "douyin.com/qishui" not in url:
        return None
    m = _SHORT_RE.search(url)
    if m:
        url = _resolve(url)
    m = _TRACK_ID_RE.search(url)
    if m:
        return {"kind": "song", "id": m.group(1)}
    m = _PLAYLIST_ID_RE.search(url)
    if m:
        return {"kind": "playlist", "id": m.group(1)}
    return None


# ---------------------------------------------------------------------------
# 登录
# ---------------------------------------------------------------------------
def login_qr():
    """发起扫码登录，返回 (二维码PNG字节, session)。session 供 login_poll 轮询。

    服务端直接返回 base64 PNG（data.qrcode），无需本地生成；token 用于轮询。
    """
    url = BASE + "/passport/web/get_qrcode/?" + urllib.parse.urlencode(QR_QUERY)
    req = urllib.request.Request(url, headers={"User-Agent": UA_WEB})
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
        cookie = _cookie_header_from_set_cookie(resp.headers.get_all("Set-Cookie"))
    data = (json.loads(raw.decode("utf-8", "replace")) or {}).get("data") or {}
    token = data.get("token")
    if not token:
        raise RuntimeError(f"汽水登录：未获取到二维码 token：{data}")
    qr_bytes = _png_from_data_uri(data.get("qrcode") or "")
    if not qr_bytes:
        raise RuntimeError(f"汽水登录：响应缺少二维码图片：{data}")
    return qr_bytes, {"token": token, "cookie": cookie,
                      "note": _parse_copywriting(data.get("copywriting") or "")}


def login_poll(session, stop_event):
    """轮询扫码状态。成功返回 auth dict（sessionid），否则 None。"""
    token = session["token"]
    cookie = session.get("cookie", "")
    url = BASE + "/passport/web/check_qrconnect/?" + urllib.parse.urlencode(POLL_QUERY)
    headers = {"User-Agent": UA_WEB, "Content-Type": "application/x-www-form-urlencoded"}
    if cookie:
        headers["Cookie"] = cookie
    body = urllib.parse.urlencode({
        "need_logo": "false",
        "need_short_url": "false",
        "is_frontier": "true",
        "token": token,
        "is_new_login": "1",
        "next": "https://api.qishui.com",
    }).encode("utf-8")
    while not stop_event.is_set():
        try:
            req = urllib.request.Request(url, data=body, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                sid = _cookie_value_from_set_cookie(resp.headers.get_all("Set-Cookie"), "sessionid")
            result = json.loads(raw.decode("utf-8", "replace")) if raw else {}
            rdata = result.get("data") or {}
            status = rdata.get("status") or result.get("status")
            if not sid:
                # 兜底：有些版本把 sessionid 放进 body
                sid = rdata.get("sessionid") or rdata.get("session_id")
            if sid:
                return {"sessionid": sid}
            if status in ("expired", "timeout", "invalid", "failed", "cancelled"):
                return None
        except Exception:
            pass
        time_sleep(2, stop_event)
    return None


def _cookie_value_from_set_cookie(set_cookies, name):
    """从 Set-Cookie 头（字符串或列表）里取 name 的值。"""
    if not set_cookies:
        return None
    if isinstance(set_cookies, str):
        set_cookies = [set_cookies]
    for sc in set_cookies:
        for part in sc.split(","):
            part = part.strip()
            if part.startswith(name + "=") or " " + name + "=" in part:
                seg = [s for s in part.split(";") if s.strip().startswith(name + "=")]
                if seg:
                    return seg[0].split("=", 1)[1].strip()
    return None


def _cookie_header_from_set_cookie(set_cookies):
    """把 Set-Cookie 头列表转成可回传的 Cookie 头（只保留 key=value）。"""
    if not set_cookies:
        return ""
    if isinstance(set_cookies, str):
        set_cookies = [set_cookies]
    parts = []
    for sc in set_cookies:
        for part in sc.split(","):
            part = part.strip()
            if "=" in part:
                parts.append(part.split(";", 1)[0].strip())
    return "; ".join(parts)


def _png_from_data_uri(uri):
    """'data:image/png;base64,...' → PNG 字节。"""
    if not uri:
        return b""
    if "," in uri:
        uri = uri.split(",", 1)[1]
    return base64.b64decode(uri)


def _parse_copywriting(copywriting):
    """服务端 copywriting 是 JSON 字符串，取 desc 文案并去掉富文本标签。

    例：'{"desc":"请使用[color=red]「抖音 APP」[/]扫码验证，…"}'
    返回纯文本提示，用于扫码弹窗展示（告诉用户该用哪个 App 扫）。
    """
    if not copywriting:
        return ""
    text = copywriting
    try:
        obj = json.loads(copywriting)
        if isinstance(obj, dict):
            text = obj.get("desc") or obj.get("title") or copywriting
    except (ValueError, TypeError):
        pass
    text = re.sub(r"\[/?color[^\]]*\]", "", text)
    text = re.sub(r"\[/\]", "", text)
    return text.strip()


def time_sleep(seconds, stop_event):
    import time
    end = time.time() + seconds
    while time.time() < end:
        if stop_event.is_set():
            return
        time.sleep(0.2)


def login_one_click():
    """一键登录：读本机汽水 PC 客户端的 Cookie 数据库（SQLite）里的 sessionid。

    汽水没有网页登录，唯一可靠的登录态来源是已登录的汽水 PC 客户端（Chromium 内核，
    Cookie 存于 %APPDATA%/SodaMusic/Network/Cookies）。扫码登录回调域名
    bff-pc.qishui.com 已下线（404），故此方式作为扫码登录的替代。

    返回 {"sessionid": ...}（成功）或 {"error": 原因}（失败）；绝不把 sessionid 打印到日志。
    """
    import sqlite3
    import shutil
    import tempfile
    appdata = os.environ.get("APPDATA", "")
    db_path = os.path.join(appdata, "SodaMusic", "Network", "Cookies")
    if not appdata or not os.path.isfile(db_path):
        return {"error": "未检测到汽水 PC 客户端（未安装或未运行过）"}
    tmp = None
    try:
        # 客户端可能正在运行并独占数据库，先拷贝快照再读，避免锁冲突
        fd, tmp = tempfile.mkstemp(suffix=".sqlite")
        os.close(fd)
        shutil.copy(db_path, tmp)
        conn = sqlite3.connect(tmp)
        try:
            cur = conn.cursor()
            cur.execute(
                "SELECT value FROM cookies "
                "WHERE host_key IN ('.qishui.com','qishui.com') AND name='sessionid' "
                "LIMIT 1")
            row = cur.fetchone()
        finally:
            conn.close()
        if row and row[0]:
            sid = str(row[0]).strip()
            if sid:
                return {"sessionid": sid}
        return {"error": "未检测到登录态（请先在汽水 PC 客户端里登录）"}
    except PermissionError:
        return {"error": "汽水 PC 客户端正在运行，请先退出客户端后再一键登录"}
    except Exception as e:
        return {"error": f"读取登录态失败：{e}"}
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def is_logged_in(auth):
    return bool(auth and auth.get("sessionid"))


def is_logged_in(auth):
    return bool(auth and auth.get("sessionid"))


# ---------------------------------------------------------------------------
# 单曲
# ---------------------------------------------------------------------------
def _track_v2(track_id, auth):
    url = BASE + "/luna/pc/track_v2?" + QUERY
    headers = {
        "User-Agent": UA_PC,
        "Content-Type": "application/json",
        "Cookie": "sessionid=" + (auth.get("sessionid") if auth else ""),
    }
    body = {"media_type": "track", "queue_type": "search_one_track",
            "scene_name": "search", "track_id": str(track_id)}
    resp = _http_json(url, method="POST", body=body, headers=headers) or {}
    return resp.get("data") or {}


def fetch_song(song_id, auth):
    data = _track_v2(song_id, auth)
    track = data.get("track") or {}
    artists = track.get("artists") or []
    artist = artists[0].get("name") if artists else ""
    album = track.get("album") or {}
    return {
        "title": track.get("name") or str(song_id),
        "artist": artist or "未知歌手",
        "album": album.get("name") or "",
        "cover_url": album.get("url_cover") or album.get("cover_url") or "",
    }


def fetch_audio(song_id, auth):
    """从 track_v2 拿音频直链 + 解密素材。返回 (url, extra)。"""
    data = _track_v2(song_id, auth)
    track = data.get("track") or {}
    player = track.get("track_player") or {}
    video_model = player.get("video_model")
    if isinstance(video_model, str):
        try:
            video_model = json.loads(video_model)
        except Exception:
            video_model = None
    video_list = (video_model or {}).get("video_list") or []

    main_url = None
    spade_a = None
    for v in video_list:
        encrypt = v.get("encrypt_info") or {}
        url = v.get("main_url") or v.get("play_url") or v.get("url")
        if url:
            main_url = url
            spade_a = encrypt.get("spade_a") or encrypt.get("spade")
            break
    if not main_url:
        return None, {}

    extra = {"ext": ".m4a", "headers": {"User-Agent": UA_AUDIO}}
    if spade_a:
        extra["decrypt"] = {"spade_a": spade_a}
    return main_url, extra


# ---------------------------------------------------------------------------
# 歌词（分享页 _ROUTER_DATA → krc → lrc）
# ---------------------------------------------------------------------------
def _router_data(html):
    m = re.search(r"_ROUTER_DATA\s*=\s*(\{.*?\})\s*</script>", html, re.S)
    if not m:
        return None
    try:
        return json.loads(m.group(1))
    except Exception:
        return None


def _krc_to_lrc(krc):
    sentences = krc.get("sentences") or []
    lines = []
    for s in sentences:
        text = (s.get("text") or "").strip()
        if not text:
            continue
        ms = s.get("startMs") or 0
        mm = ms // 60000
        ss = (ms % 60000) // 1000
        xx = (ms % 1000) // 10
        lines.append(f"[{mm:02d}:{ss:02d}.{xx:02d}]{text}")
    return "\n".join(lines)


def fetch_lyrics(song_id, auth):
    try:
        req = urllib.request.Request(_share_page(song_id),
                                     headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=20) as resp:
            html = resp.read().decode("utf-8", "replace")
    except Exception:
        return None
    rd = _router_data(html)
    if not rd:
        return None
    loader = rd.get("loaderData") or {}
    track_page = loader.get("track_page") or {}
    krc = track_page.get("audioWithLyricsOption") or {}
    if isinstance(krc, dict) and krc.get("lyrics"):
        krc = krc["lyrics"]
    if not krc:
        return None
    lrc = _krc_to_lrc(krc)
    return lrc or None


# ---------------------------------------------------------------------------
# 歌单（分享页 _ROUTER_DATA）
# ---------------------------------------------------------------------------
def fetch_playlist(playlist_id, auth):
    """返回 (标题, [track_id, ...])。"""
    url = f"https://www.qishui.com/share/playlist/{playlist_id}"
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        html = resp.read().decode("utf-8", "replace")
    rd = _router_data(html) or {}
    loader = rd.get("loaderData") or {}
    page = loader.get("playlist_page") or {}
    info = page.get("playlistInfo") or {}
    title = info.get("name") or info.get("title") or "汽水歌单"
    medias = page.get("medias") or []
    ids = []
    for m in medias:
        entity = m.get("entity") or {}
        track = entity.get("track") or {}
        tid = track.get("id") or track.get("track_id")
        if tid:
            # 受限试听曲目标记（VIP 未授权）——仍返回，下载环节检测
            ids.append(str(tid))
    return title, ids


# ---------------------------------------------------------------------------
# 音频解密（AES-128-CTR，MP4 box 遍历）
# ---------------------------------------------------------------------------
def _popcount(n):
    return bin(n).count("1")


def _b36(v):
    if 48 <= v <= 57:
        return v - 48
    if 97 <= v <= 122:
        return v - 97 + 10
    return 0xFF


def _decrypt_spade_inner(x):
    buff = bytearray([0xFA, 0x55]) + bytearray(x)
    out = bytearray()
    for i in range(len(x)):
        raw = (x[i] ^ buff[i]) - _popcount(i) - 21
        out.append(raw if raw >= 0 else ((raw % 255) + 255) % 255)
    return bytes(out)


def _spade_key(spade_a):
    B = base64.b64decode(spade_a)
    padding_length = (B[0] ^ B[1] ^ B[2]) - 48
    tmp = _decrypt_spade_inner(B[1:len(B) - padding_length])
    end_index = 1 + (len(B) - padding_length - 2) - _b36(tmp[0])
    hex_str = tmp[1:end_index].decode("utf-8", "replace")
    return bytes.fromhex(hex_str)


def _box_header(data, offset):
    size = int.from_bytes(data[offset:offset + 4], "big")
    box_type = data[offset + 4:offset + 8].decode("ascii", "replace")
    header = 8
    if size == 1:
        size = int.from_bytes(data[offset + 8:offset + 16], "big")
        header = 16
    elif size == 0:
        size = len(data) - offset
    return size, box_type, header


def _find_child(data, start, end, target):
    """在 [start, end) 内找 type==target 的 box，返回 (offset, size)。"""
    off = start
    while off + 8 <= end:
        size, box_type, header = _box_header(data, off)
        if off + size > end or size < header:
            break
        if box_type == target:
            return off, size
        off += size
    return None


def decrypt_file(src, extra, dst):
    """解密汽水音频（加密 MP4 box），写到 dst。"""
    from Crypto.Cipher import AES
    from Crypto.Util import Counter

    key = _spade_key(extra["spade_a"])
    with open(src, "rb") as f:
        data = bytearray(f.read())

    # 定位 moov / mdat
    moov = None
    mdat = None
    off = 0
    while off + 8 <= len(data):
        size, box_type, header = _box_header(data, off)
        if box_type == "moov":
            moov = (off, size)
        elif box_type == "mdat":
            mdat = (off, size)
        off += size

    if not moov or not mdat:
        # 未加密（非 MP4 加密容器），直接拷贝
        with open(dst, "wb") as f:
            f.write(data)
        return dst

    moov_off, moov_size = moov
    # moov → trak → mdia → minf → stbl
    trak = _find_child(data, moov_off + 8, moov_off + moov_size, "trak")
    if not trak:
        with open(dst, "wb") as f:
            f.write(data)
        return dst
    mdia = _find_child(data, trak[0] + 8, trak[0] + trak[1], "mdia")
    minf = _find_child(data, mdia[0] + 8, mdia[0] + mdia[1], "minf") if mdia else None
    stbl = _find_child(data, minf[0] + 8, minf[0] + minf[1], "stbl") if minf else None
    if not stbl:
        with open(dst, "wb") as f:
            f.write(data)
        return dst
    stbl_off, stbl_size = stbl

    # 读 stsd / stsz / senc
    sample_sizes = []
    ivs = []
    stsd_entry_off = None

    off = stbl_off + 8
    end = stbl_off + stbl_size
    while off + 8 <= end:
        size, box_type, header = _box_header(data, off)
        payload = off + header
        if box_type == "stsz":
            sample_size = int.from_bytes(data[payload + 4:payload + 8], "big")
            count = int.from_bytes(data[payload + 8:payload + 12], "big")
            if sample_size == 0:
                for i in range(count):
                    p = payload + 12 + i * 4
                    sample_sizes.append(int.from_bytes(data[p:p + 4], "big"))
            else:
                sample_sizes = [sample_size] * count
        elif box_type == "senc":
            flags = int.from_bytes(data[payload:payload + 4], "big") & 0xFFFFFF
            count = int.from_bytes(data[payload + 4:payload + 8], "big")
            p = payload + 8
            for _ in range(count):
                ivs.append(bytes(data[p:p + 8]))
                p += 8
                if flags & 0x02:
                    sub_count = int.from_bytes(data[p:p + 2], "big")
                    p += 2 + sub_count * 6
        elif box_type == "stsd":
            # 第一个 entry（encrypted audio，enca）位置，解密后改 mp4a
            entry = payload + 8
            stsd_entry_off = entry
        off += size

    # 解密 mdat 各 sample
    mdat_off = mdat[0]
    cursor = mdat_off + 8
    for i, sz in enumerate(sample_sizes):
        if i < len(ivs) and ivs[i]:
            iv = ivs[i]
            cipher = AES.new(key, AES.MODE_CTR,
                             counter=Counter.new(128, initial_value=int.from_bytes(iv, "big")))
            data[cursor:cursor + sz] = cipher.decrypt(bytes(data[cursor:cursor + sz]))
        cursor += sz

    # stsd entry：enca → mp4a
    if stsd_entry_off is not None and stsd_entry_off + 4 <= len(data):
        if data[stsd_entry_off:stsd_entry_off + 4] == b"enca":
            data[stsd_entry_off:stsd_entry_off + 4] = b"mp4a"

    with open(dst, "wb") as f:
        f.write(data)
    return dst
