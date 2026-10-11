# -*- coding: utf-8 -*-
"""酷狗音乐平台模块（自研接口，纯函数，无 GUI 依赖，可离线测试）。

接口与签名算法逆向自 KuGouMusicApi（酷狗概念版 lite，platform=lite）。
- 扫码登录：login-user.kugou.com/v2/qrcode + /v2/get_userinfo_qrcode（web 签名）
- 歌曲直链：gateway.kugou.com/v5/url（tracker，encryptKey=signKey + android 签名）
- 元数据：gateway /v2/get_res_privilege/lite（歌名/歌手/专辑/封面 + 免费/VIP 判断）
- 歌词：lyrics.kugou.com/v1/search（拿 id+accesskey）→ lyrics.kugou.com/download（fmt=lrc）
- 歌单：gateway.kugou.com/pubsongs/v2/get_other_list_file_nofilt（android 签名）

⚠ 老接口 wwwapi.kugou.com/.../getdata 已失效（err 30020），已弃用。
⚠ v5/url 在部分云服务器 IP 会触发验证码（errcode 20028），本机运行正常。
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
def parse_url(url):
    if not url:
        return None
    # 歌曲：hash
    m = _HASH_RE.search(url)
    if m and "kugou.com" in url:
        return {"kind": "song", "id": m.group(1).lower()}
    # 歌单：special id 或 global_collection_id
    if "special" in url or "global_collection_id" in url:
        m = _GLOBAL_ID_RE.search(url) or _SPECIAL_RE.search(url)
        if m:
            return {"kind": "playlist", "id": m.group(1)}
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


def fetch_audio(song_id, auth):
    """v5/url 拿播放直链（优先 flac(1000)，回退 320/128）。返回 (url, extra)。"""
    cookie = {"token": auth.get("token"), "userid": auth.get("userid")} if auth else {}
    for quality in (1000, 320, 128):
        params = {
            "album_id": 0,
            "area_code": 1,
            "hash": str(song_id).lower(),
            "ssa_flag": "is_fromtrack",
            "version": 11430,
            "page_id": 967177915,
            "quality": quality,
            "album_audio_id": 0,
            "behavior": "play",
            "pid": 411,
            "cmd": 26,
            "pidversion": 3001,
            "IsFreePart": 0,
            "ppage_id": "356753938,823673182,967485191",
            "cdnBackup": 1,
            "module": "",
            "clientver": 11430,
        }
        resp = _api("/v5/url", params, encrypt="android", not_sign=False,
                    encrypt_key=True, x_router="trackercdn.kugou.com", cookie=cookie) or {}
        data = resp.get("data") or {}
        urls = data.get("url") or data.get("play_url") or data.get("backup_url")
        if isinstance(urls, list) and urls:
            return urls[0], {"ext": ".mp3"}
        if isinstance(urls, str) and urls:
            return urls, {"ext": ".mp3"}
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
