# -*- coding: utf-8 -*-
"""酷狗音乐平台模块（自研接口，纯函数，无 GUI 依赖，可离线测试）。

接口与签名算法逆向自 KuGouMusicApi（酷狗概念版 lite，platform=lite）。
- 扫码登录：login-user.kugou.com/v2/qrcode + /v2/get_userinfo_qrcode（web 签名）
- 歌曲直链：tracker.kugou.com/v6/priv_url（POST，带 x-router 头，android 签名）
  → 免费账号取 climax_info.url（完整未加密 128k mp3）；320k 为 VIP(pay_type=3) 跳过
- 元数据：gateway /v2/get_res_privilege/lite（歌名/歌手/专辑/封面 + 免费/VIP 判断）
- 歌词：lyrics.kugou.com/v1/search（拿 id+accesskey）→ lyrics.kugou.com/download（fmt=lrc）
- 歌单：gateway.kugou.com/pubsongs/v2/get_other_list_file_nofilt（android 签名）

⚠ 老接口 wwwapi.kugou.com/.../getdata 已失效（err 30020），已弃用。
⚠ 旧 v5/url 在云服务器 IP 会触发 SSA 验证码（errcode 20028），已改用 v6/priv_url。
"""

import os
import re
import json
import time
import base64
import uuid
import hashlib
import random
import urllib.request
import urllib.parse

PLATFORM_KEY = "kugou"
PLATFORM_NAME = "酷狗音乐"
LOGIN_NOTE = "⚠ 需用「酷狗概念版」App 扫码（普通酷狗 App 扫不了）"

# ---- 酷狗概念版（lite）固定常量 ----
APPID = 3116
CLIENTVER = 11440
SRCAPPID = 2919
UA = "Android15-1070-11083-46-0-DiscoveryDRADProtocol-wifi"
SALT_ANDROID = "LnT6xpN3khm36zse0QzvmgTZ3waWdRSA"
SALT_WEB = "NVPh5oo715z5DIWAeQlhMDsWXXQV4hwt"
SALT_KEY = "185672dd44712f60bb1736df5a377e82"
GATEWAY = "https://gateway.kugou.com"
LOGIN_BASE = "https://login-user.kugou.com"

_HASH_RE = re.compile(r"[#&]hash=([0-9A-Fa-f]{16,40})")
_SPECIAL_RE = re.compile(r"special/(?:single/)?(\d+)")
_GLOBAL_ID_RE = re.compile(r"global_collection_id[=:]\s*\"?(\d+)")
# 分享页 HTML 里 dataFromSmarty 的 hash 字段：{"hash":"18E9FC6C...","song_name":"..."}
_SHARE_HASH_RE = re.compile(r'"hash"\s*:\s*"([0-9A-Fa-f]{16,40})"')


# ---------------------------------------------------------------------------
# 工具
# ---------------------------------------------------------------------------
def _md5(s):
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def _random_str(n=24):
    chars = "1234567890ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return "".join(random.choice(chars) for _ in range(n))


def _calculate_mid(s):
    """设备 MID：int(md5(s).hex, 16) 的十进制字符串（约 39 位）。"""
    return str(int(hashlib.md5(s.encode("utf-8")).hexdigest(), 16))


# 模块级稳定设备标识：mid 在服务启动时生成一次、所有请求复用（对齐 server.js）
_GUID = hashlib.md5(str(uuid.uuid4()).encode("utf-8")).hexdigest()
_MID = _calculate_mid(_GUID)


def _http_json(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        data = resp.read()
    if not data:
        return None
    return json.loads(data.decode("utf-8", "replace"))


def _http_text(url, headers=None, timeout=30):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


# ---------------------------------------------------------------------------
# 签名
# ---------------------------------------------------------------------------
def _sign_web(params):
    s = "".join(f"{k}={params[k]}" for k in sorted(params))
    return _md5(SALT_WEB + s + SALT_WEB)


def _sign_android(params):
    s = "".join(f"{k}={params[k]}" for k in sorted(params))
    return _md5(SALT_ANDROID + s + SALT_ANDROID)


def _sign_key(hash_, mid, userid):
    return _md5(f"{hash_}{SALT_KEY}{APPID}{mid}{userid or 0}")


def _sign_params_key(data):
    """signParamsKey：MD5(appid + salt + clientver + data)，data 为毫秒时间戳。"""
    return _md5(f"{APPID}{SALT_ANDROID}{CLIENTVER}{data}")


def _default_params(cookie=None):
    cookie = cookie or {}
    return {
        "dfid": cookie.get("dfid") or _random_str(24),
        "mid": cookie.get("mid") or _MID,
        "uuid": "-",
        "appid": APPID,
        "clientver": CLIENTVER,
        "clienttime": int(time.time()),
    }


def _device_headers(p, x_router=None, content_type=None):
    headers = {
        "User-Agent": UA,
        "dfid": str(p.get("dfid", "-")),
        "clienttime": str(p.get("clienttime", "")),
        "mid": str(p.get("mid", "")),
        "kg-rc": "1",
        "kg-thash": "5d816a0",
        "kg-rec": "1",
        "kg-rf": "B9EDA08A64250DEFFBCADDEE00F8F25F",
    }
    if x_router:
        headers["x-router"] = x_router
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def _api(path, params, encrypt="android", not_sign=False, encrypt_key=False,
         base=GATEWAY, x_router=None, cookie=None):
    """发酷狗网关 GET 请求：注入默认参数 + 签名 + 设备头。"""
    p = _default_params(cookie)
    p.update(params)
    if cookie:
        if cookie.get("token"):
            p["token"] = cookie["token"]
        if cookie.get("userid"):
            p["userid"] = cookie["userid"]
    if encrypt_key:
        p["key"] = _sign_key(p.get("hash", ""), p.get("mid", ""), p.get("userid", 0))
    if not not_sign:
        p["signature"] = _sign_web(p) if encrypt == "web" else _sign_android(p)
    url = base + path + "?" + urllib.parse.urlencode(p)
    return _http_json(url, headers=_device_headers(p, x_router=x_router))


def _api_post(path, body, encrypt="android", base=GATEWAY, x_router=None, cookie=None):
    """发酷狗网关 POST JSON 请求：签名时把 body 的 JSON 串拼进 signature。"""
    p = _default_params(cookie)
    if cookie:
        if cookie.get("token"):
            p["token"] = cookie["token"]
        if cookie.get("userid"):
            p["userid"] = cookie["userid"]
    data_str = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    s = "".join(f"{k}={p[k]}" for k in sorted(p))
    if encrypt == "web":
        p["signature"] = _md5(SALT_WEB + s + data_str + SALT_WEB)
    else:
        p["signature"] = _md5(SALT_ANDROID + s + data_str + SALT_ANDROID)
    url = base + path + "?" + urllib.parse.urlencode(p)
    headers = _device_headers(p, x_router=x_router, content_type="application/json")
    req = urllib.request.Request(url, data=data_str.encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
    if not raw:
        return None
    return json.loads(raw.decode("utf-8", "replace"))


# ---------------------------------------------------------------------------
# 链接解析
# ---------------------------------------------------------------------------
def _resolve_redirect(url, timeout=15):
    """跟随短链接重定向，返回最终 URL（失败返回原 URL）。"""
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.geturl()
    except Exception:
        return url


def _resolve_song_hash(url, timeout=15):
    """解析歌曲 hash：直接提取 → 跟随短链重定向 → 分享页 HTML。失败返回 None。"""
    m = _HASH_RE.search(url)
    if m:
        return m.group(1).lower()
    final = _resolve_redirect(url, timeout)
    m = _HASH_RE.search(final)
    if m:
        return m.group(1).lower()
    # 分享页（如 www.kugou.com/share/xxxx.html）：hash 藏在 dataFromSmarty JS 变量里
    try:
        html = _http_text(final, headers={"User-Agent": "Mozilla/5.0"}, timeout=timeout)
        m = _SHARE_HASH_RE.search(html) or _HASH_RE.search(html)
        if m:
            return m.group(1).lower()
    except Exception:
        pass
    return None


def parse_url(url):
    if not url:
        return None
    if "kugou.com" not in url and not _HASH_RE.search(url):
        return None
    # 歌单：special id 或 global_collection_id
    if "special" in url or "global_collection_id" in url:
        m = _GLOBAL_ID_RE.search(url) or _SPECIAL_RE.search(url)
        if m:
            return {"kind": "playlist", "id": m.group(1)}
    # 歌曲：直接 hash / 短链（t1.kugou.com）/ 分享页（m.kugou.com/share/...?chain=）
    h = _resolve_song_hash(url)
    if h:
        return {"kind": "song", "id": h}
    return None


# ---------------------------------------------------------------------------
# 登录
# ---------------------------------------------------------------------------
def login_qr():
    """发起扫码登录，返回 (二维码PNG字节, session)。session 供 login_poll 轮询。"""
    import qrcode  # 惰性导入

    params = {
        "appid": 1001,
        "type": 1,
        "plat": 4,
        "qrcode_txt": f"https://h5.kugou.com/apps/loginQRCode/html/index.html?appid={APPID}&",
        "srcappid": SRCAPPID,
    }
    resp = _api("/v2/qrcode", params, encrypt="web", base=LOGIN_BASE) or {}
    data = resp.get("data") or {}
    key = data.get("key") or data.get("qrcode") or data.get("qrcode_key")
    if not key:
        raise RuntimeError(f"酷狗登录：未获取到二维码 key：{resp}")

    content = f"https://h5.kugou.com/apps/loginQRCode/html/index.html?qrcode={key}"
    img = qrcode.make(content)
    import io
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue(), {"key": key}


def login_poll(session, stop_event):
    """轮询扫码状态。成功返回 auth dict（token/userid），否则 None。"""
    key = session["key"]
    params = {"plat": 4, "appid": APPID, "srcappid": SRCAPPID, "qrcode": key}
    while not stop_event.is_set():
        resp = _api("/v2/get_userinfo_qrcode", params, encrypt="web", base=LOGIN_BASE) or {}
        data = resp.get("data") or {}
        status = data.get("status")
        if status == 4:
            token = data.get("token")
            userid = data.get("userid")
            if token:
                return {"token": str(token), "userid": str(userid)}
            return None
        if status == 0:
            return None  # 二维码过期
        time.sleep(2)
    return None


def is_logged_in(auth):
    return bool(auth and auth.get("token"))


# ---------------------------------------------------------------------------
# 歌曲信息 / 歌词（新接口，替换失效的老 getdata）
#   privilege_lite  → 歌名/歌手/专辑/封面 + 免费/VIP 判断
#   search_lyric    → 歌词 id + accesskey；lyric download（fmt=lrc）→ base64 LRC
# ---------------------------------------------------------------------------
def _privilege(hash_, cookie=None):
    """privilege_lite.js：返回单曲元数据（name/singername/albumname/info.image）。"""
    body = {
        "appid": APPID,
        "area_code": 1,
        "behavior": "play",
        "clientver": CLIENTVER,
        "need_hash_offset": 1,
        "relate": 1,
        "support_verify": 1,
        "resource": [{"type": "audio", "page_id": 0, "hash": str(hash_).lower(), "album_id": 0}],
        "qualities": ["128", "320", "flac", "high", "viper_atmos", "viper_tape",
                      "viper_clear", "super", "multitrack"],
    }
    resp = _api_post("/v2/get_res_privilege/lite", body, cookie=cookie,
                     x_router="media.store.kugou.com") or {}
    data = resp.get("data") or []
    return data[0] if data else {}


def _search_lyric(hash_, cookie=None):
    """search_lyric.js：返回歌词候选（id + accesskey）。"""
    params = {
        "album_audio_id": 0,
        "appid": APPID,
        "clientver": CLIENTVER,
        "duration": 0,
        "hash": str(hash_).lower(),
        "keyword": "",
        "lrctxt": 1,
        "man": "no",
    }
    s = "".join(f"{k}={params[k]}" for k in sorted(params))
    params["signature"] = _md5(SALT_ANDROID + s + SALT_ANDROID)
    url = "https://lyrics.kugou.com/v1/search?" + urllib.parse.urlencode(params)
    hp = {"dfid": "-", "mid": "", "clienttime": int(time.time())}
    resp = _http_json(url, headers=_device_headers(hp)) or {}
    cands = resp.get("candidates") or []
    return cands[0] if cands else {}


def _lyric_download(id_, accesskey):
    """lyric.js：fmt=lrc 拿 base64 LRC，解码返回纯文本。"""
    params = {
        "ver": 1, "client": "android", "id": id_, "accesskey": accesskey,
        "fmt": "lrc", "charset": "utf8",
    }
    p = _default_params({})
    p.update(params)
    s = "".join(f"{k}={p[k]}" for k in sorted(p))
    p["signature"] = _md5(SALT_ANDROID + s + SALT_ANDROID)
    url = "https://lyrics.kugou.com/download?" + urllib.parse.urlencode(p)
    resp = _http_json(url, headers=_device_headers(p)) or {}
    content = resp.get("content")
    if not content:
        return None
    try:
        return base64.b64decode(content).decode("utf-8", "replace").lstrip("﻿")
    except Exception:
        return None


def _split_title(name, singer):
    """酷狗 name 形如「歌手 - 歌名」，拆出歌名；拆不出则原样返回。"""
    title = name
    if singer and " - " in title:
        prefix = singer + " - "
        if title.startswith(prefix):
            title = title[len(prefix):]
    elif " - " in (name or ""):
        title = name.split(" - ", 1)[1]
    return title


def fetch_song(song_id, auth):
    cookie = {"token": auth.get("token"), "userid": auth.get("userid")} if auth else {}
    pv = _privilege(str(song_id).lower(), cookie)
    name = pv.get("name") or ""
    singer = pv.get("singername") or ""
    album = pv.get("albumname") or ""
    cover = (pv.get("info") or {}).get("image") or ""
    if cover:
        cover = cover.replace("{size}", "480")
    return {
        "title": _split_title(name, singer) or name or str(song_id),
        "artist": singer,
        "album": album,
        "cover_url": cover,
        "album_audio_id": str(pv.get("album_audio_id") or ""),
    }


def fetch_lyrics(song_id, auth):
    cookie = {"token": auth.get("token"), "userid": auth.get("userid")} if auth else {}
    cand = _search_lyric(str(song_id).lower(), cookie)
    id_ = cand.get("id") or cand.get("download_id")
    accesskey = cand.get("accesskey")
    if not id_ or not accesskey:
        return None
    return _lyric_download(id_, accesskey)


def _priv_url(hash_, album_audio_id, auth):
    """POST tracker.kugou.com/v6/priv_url：返回 data 列表（各音质直链信息）。

    v5/url 在云服务器 IP 会触发 SSA 验证码（errcode 20028），此接口带 x-router 头
    可直接拿到直链，无需验证码。
    ⚠ 两个硬性要求，否则 20010 "unmarshal failed"：
       dfid 必须为 '-'；resource.album_audio_id 必须为字符串（非数字）。
    """
    token = auth.get("token") if auth else ""
    userid = int(auth.get("userid") or 0) if auth else 0
    mid = _MID
    body = {
        "area_code": "1",
        "behavior": "play",
        "qualities": ["128", "320", "flac", "high", "multitrack",
                      "viper_atmos", "viper_tape", "viper_clear", "super"],
        "resource": {
            "album_audio_id": str(album_audio_id or 0),
            "collect_list_id": "3",
            "collect_time": int(time.time() * 1000),
            "hash": hash_,
            "id": 0,
            "page_id": 1,
            "type": "audio",
        },
        "token": token,
        "tracker_param": {
            "all_m": 1,
            "auth": "",
            "is_free_part": 0,
            "key": _sign_key(hash_, mid, userid),
            "module_id": 0,
            "need_climax": 1,
            "need_xcdn": 1,
            "open_time": "",
            "pid": "411",
            "pidversion": "3001",
            "priv_vip_type": "6",
            "viptoken": "",
        },
        "userid": str(userid),
        "vip": 0,
    }
    body_str = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    p = {"dfid": "-", "mid": mid, "uuid": "-",
         "appid": APPID, "clientver": CLIENTVER, "clienttime": int(time.time())}
    s = "".join(f"{k}={p[k]}" for k in sorted(p))
    p["signature"] = _md5(SALT_ANDROID + s + body_str + SALT_ANDROID)
    url = "http://tracker.kugou.com/v6/priv_url?" + urllib.parse.urlencode(p)
    hd = _device_headers(p, content_type="application/json", x_router="tracker.kugou.com")
    req = urllib.request.Request(url, data=body_str.encode("utf-8"), headers=hd, method="POST")
    with urllib.request.urlopen(req, timeout=30) as resp:
        raw = resp.read()
    if not raw:
        return []
    return (json.loads(raw.decode("utf-8", "replace")) or {}).get("data") or []


def fetch_audio(song_id, auth):
    """拿免费播放直链。返回 (url, extra)。

    免费账号权益为 128k：climax_info.url 是完整未加密 mp3（首选）；320k/flac 等
    pay_type=3 为 VIP/付费，检测到则跳过（不绕过）。
    """
    cookie = {"token": auth.get("token"), "userid": auth.get("userid")} if auth else {}
    hash_ = str(song_id).lower()
    pv = _privilege(hash_, cookie)
    album_audio_id = pv.get("album_audio_id") or 0

    data = _priv_url(hash_, album_audio_id, auth)
    if not data:
        return None, {}
    item = data[0] if isinstance(data, list) and data else (data if isinstance(data, dict) else {})
    info = item.get("info") or {}
    headers = {"User-Agent": UA}

    # 1) 免费的高码率 mp3 直链（relate_goods 里 pay_type=0 且 tracker_url 非空的 mp3）
    for g in item.get("relate_goods") or []:
        if not isinstance(g, dict):
            continue
        if g.get("pay_type") != 0 or g.get("status") != 1:
            continue
        if g.get("quality") not in ("320", "flac", "high", "super"):
            continue
        urls = (g.get("info") or {}).get("tracker_url") or []
        if urls:
            return urls[0], {"ext": ".mp3", "headers": headers}

    # 2) 完整免费 mp3（climax_info.url，未加密 128k，主路径）
    climax = info.get("climax_info") or {}
    curls = climax.get("url") or []
    if curls:
        return curls[0], {"ext": ".mp3", "headers": headers}

    # 3) 兜底：任何免费音质的 tracker_url（含 multitrack mkv 分轨）
    for g in item.get("relate_goods") or []:
        if not isinstance(g, dict):
            continue
        if g.get("pay_type") != 0 or g.get("status") != 1:
            continue
        urls = (g.get("info") or {}).get("tracker_url") or []
        if urls:
            return urls[0], {"ext": ".mp3", "headers": headers}

    # 4) 只剩加密 mgg（en_tracker_url）或 VIP：不支持/跳过
    return None, {}


# ---------------------------------------------------------------------------
# 歌单
# ---------------------------------------------------------------------------
def fetch_playlist(playlist_id, auth):
    """返回 (标题, [hash, ...])。playlist_id 为 global_collection_id。"""
    cookie = {"token": auth.get("token"), "userid": auth.get("userid")} if auth else {}
    params = {
        "area_code": 1,
        "begin_idx": 0,
        "plat": 1,
        "type": 1,
        "mode": 1,
        "personal_switch": 1,
        "extend_fields": "abtags,hot_cmt,popularization",
        "pagesize": 500,
        "global_collection_id": playlist_id,
    }
    resp = _api("/pubsongs/v2/get_other_list_file_nofilt", params, encrypt="android",
                x_router="pubsongscdn.kugou.com", cookie=cookie) or {}
    data = resp.get("data") or {}
    info = data.get("info") or {}
    title = info.get("name") or info.get("special_name") or "酷狗歌单"
    songs = data.get("info") or []
    if isinstance(songs, dict):
        songs = songs.get("list") or []
    hashes = []
    for s in songs:
        h = s.get("hash") or s.get("Hash") or s.get("filename", "").split("-")[-1]
        if h and len(str(h)) >= 16:
            hashes.append(str(h).lower())
    return title, hashes
