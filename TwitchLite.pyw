# -*- coding: utf-8 -*-
"""
TwitchLite - Reproductor de Twitch ligero para PC (Windows)
-----------------------------------------------------------
Sin navegador, sin Electron y sin anuncios en el modo principal:

  Modo A (preferido): Streamlink + mpv
      Streamlink resuelve el stream de Twitch y *filtra los segmentos
      de anuncios* antes de entregarlos a mpv (log: "Will skip ad segments").
      mpv decodifica con aceleracion por hardware si esta disponible.

  Modo B (reserva, cero dependencias extra): token directo + mpv
      Solo usa la libreria estandar de Python (urllib) para pedir el
      token de reproduccion a la API GQL de Twitch, elegir la variante
      HLS deseada y entregarla a mpv. OJO: en este modo Twitch puede
      insertar anuncios en el servidor en algunos canales partner.

La interfaz es Tkinter (integrada en Python): ~20-30 MB de RAM.
El grueso del consumo es mpv reproduciendo el video (~80-150 MB),
muy por debajo de una pestaña de Twitch en Chrome (600 MB+).

Uso normal: doble clic en Iniciar_TwitchLite.bat
Diagnostico por consola:
    python TwitchLite.pyw --test calco3000
"""

import base64
import hashlib
import json
import os
import queue
import random
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from collections import OrderedDict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from pathlib import Path

# --------------------------------------------------------------------------
# Constantes de la API publica de Twitch (las mismas que usa el reproductor
# web/embed y herramientas como Streamlink). Si Twitch las rota, el modo
# directo puede fallar: actualiza Streamlink con `pip install -U streamlink`.
# --------------------------------------------------------------------------
CLIENT_ID = "kimne78kx3ncx6brgo4mv6wki5h1ko"
PLAYBACK_TOKEN_HASH = "ed230aa1e33e07eebb8928504583da78a5173989fadfb1ac94be06a04f3cdbe9"
USER_AGENT = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
APP_VERSION = "0.6.8"
# Compresor de audio de mpv/ffmpeg con los valores por defecto del DynamicsCompressorNode
# que usa 7TV (umbral -24 dB, ratio 12, ataque 3 ms, release 250 ms) + ganancia de compensación.
AUDIO_COMPRESSOR_AF = "acompressor=threshold=-24dB:ratio=12:attack=3:release=250:makeup=4dB"
TWITCH_SCOPES = "user:read:follows chat:read chat:edit moderator:manage:banned_users"
TWITCH_REDIRECT_URI = "http://localhost:17533"
TWITCH_IRC_HOST = "irc.chat.twitch.tv"
TWITCH_IRC_PORT = 6697
SEVEN_TV_API = "https://7tv.io/v3"
GITHUB_REPO_DEFAULT = "Jefestrefe/Twitch-youtube-no-ads"
# Scope completo: readonly alcanza para Data API, pero InnerTube (sugerencias) exige el scope youtube.
GOOGLE_SCOPE = "https://www.googleapis.com/auth/youtube"
INNERTUBE_KEY = "AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8"
YT_TV_UA = "Mozilla/5.0 (ChromiumStylePlatform) Cobalt/25.lts.30.1034943-gold (unlike Gecko), Unknown_TV_Unknown_0/Unknown (Unknown, Unknown)"
YT_API_BASE = "https://youtube.googleapis.com/youtube/v3"
_GOOGLE_LOCK = threading.Lock()
# Servidor local de actualizaciones (ver twitch-android/2_servir_actualizaciones.bat)
UPDATE_URL_DEFAULT = "http://127.0.0.1:8777/pc/latest.json"

APP_DIR = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
           else Path(__file__).resolve().parent)
CONFIG_PATH = APP_DIR / "twitchlite_config.json"
HEADLESS = bool(os.environ.get("TWITCHLITE_HEADLESS"))  # solo para pruebas

# Etiqueta visible -> (cadena para Streamlink, altura objetivo para modo directo)
QUALITIES = [
    ("Mejor (automatico)", "best", None),
    ("1080p60", "1080p60,1080p,720p60,720p,best", 1080),
    ("720p60", "720p60,720p,480p,best", 720),
    ("480p (ligero)", "480p,360p,worst", 480),
    ("360p (muy ligero)", "360p,160p,worst", 360),
    ("Solo audio", "audio_only", 0),
]


class TwitchLiteError(Exception):
    pass


class ChannelOffline(TwitchLiteError):
    pass


# --------------------------------------------------------------------------
# Utilidades: canal, busqueda de ejecutables
# --------------------------------------------------------------------------
def classify_media_input(raw):
    """Return kind and safe canonical target from one unified playback field."""
    text = (raw or "").strip()
    if not text:
        return "empty", ""
    if len(text) > 4096 or any(ord(ch) < 32 for ch in text):
        return "invalid", ""
    if re.fullmatch(r"@?[a-zA-Z0-9_]{2,25}", text):
        return "twitch", text.lstrip("@").lower()
    if re.fullmatch(r"(?:[A-Za-z0-9_]{2,25}/)?videos/[0-9]+(?:[?#][^\s]*)?", text, re.I):
        text = "https://www.twitch.tv/" + text
    has_scheme = bool(re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", text))
    looks_like_host = bool(re.match(r"^(?:[^\s/.]+\.)+[a-zA-Z]{2,}(?=[:/?#]|$)", text))
    if not (has_scheme or looks_like_host or text.startswith(("/", "\\"))):
        return "query", text
    if re.search(r"\s|\\", text):
        return "invalid", ""
    try:
        u = urllib.parse.urlsplit(text if has_scheme else "https:" + text if text.startswith("//") else "https://" + text)
        if u.scheme.lower() not in ("http", "https") or u.username is not None or u.password is not None or u.port is not None:
            return "invalid", ""
        host = (u.hostname or "").lower()
        query = urllib.parse.parse_qs(u.query, max_num_fields=48)
    except ValueError:
        return "invalid", ""

    path = u.path.rstrip("/")
    pos = parse_yt_timestamp(u.path + ("?" + u.query if u.query else "") + ("#" + u.fragment if u.fragment else ""))
    if host in ("twitch.tv", "www.twitch.tv", "m.twitch.tv"):
        live = re.fullmatch(r"/([a-zA-Z0-9_]{2,25})", path)
        vod = re.fullmatch(r"/(?:([a-zA-Z0-9_]{2,25})/)?videos/([0-9]+)", path)
        if vod:
            hint = (vod[1].lower() + "/") if vod[1] else ""
            return "twitch", f"https://www.twitch.tv/{hint}videos/{vod[2]}" + (f"?t={pos}" if pos else "")
        if live and live[1].lower() not in {"directory", "downloads", "inventory", "settings", "videos", "subscriptions", "drops"}:
            return "twitch", live[1].lower()
        return "unsupported", ""

    if host not in ("youtu.be", "youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"):
        return "invalid", ""
    if host == "youtu.be":
        match = re.fullmatch(r"/([a-zA-Z0-9_-]{11})", path)
        video_id = match[1] if match else ""
    elif path == "/watch":
        video_id = query.get("v", [""])[0]
    else:
        match = re.fullmatch(r"/(?:shorts|live|embed)/([a-zA-Z0-9_-]{11})", path)
        video_id = match[1] if match else ""
    if not re.fullmatch(r"[a-zA-Z0-9_-]{11}", video_id):
        video_id = ""
    playlist = query.get("list", [""])[0]
    if not re.fullmatch(r"[a-zA-Z0-9_-]{2,100}", playlist):
        playlist = ""
    if not video_id and (path != "/playlist" or not playlist or host == "youtu.be"):
        return "unsupported", ""
    params = {"v": video_id} if video_id else {}
    if playlist:
        params["list"] = playlist
        index = query.get("index", [""])[0]
        if re.fullmatch(r"[0-9]{1,5}", index):
            params["index"] = index
    if pos:
        params["t"] = str(pos)
    return "youtube", ("https://www.youtube.com/watch?" if video_id else "https://www.youtube.com/playlist?") + urllib.parse.urlencode(params)


def normalize_channel(text):
    """Acepta 'calco3000', '@calco3000', 'twitch.tv/calco3000', URL completa..."""
    if not text:
        return None
    t = text.strip()
    t = re.sub(r"^https?://", "", t, flags=re.I)
    t = re.sub(r"^(www\.)?(twitch\.tv)/", "", t, flags=re.I)
    t = t.split("/")[0].split("?")[0].split("#")[0].lstrip("@").strip().lower()
    if not re.fullmatch(r"[a-z0-9_]{2,25}", t):
        return None
    return t


_TWITCH_VOD_RE = re.compile(
    r"(?:twitch\.tv/)?(?:([A-Za-z0-9_]{2,25})/videos/(\d+)|videos/(\d+))", re.I)


def parse_twitch_target(text):
    """Interpreta lo escrito en la caja de la seccion Twitch.

    Devuelve (kind, value, start_seconds, channel_hint):
      ("vod", vod_id, segundos|None, canal|None)  para links .../videos/<id>
      ("live", login, None, login)                 para un canal en directo
      (None, None, None, None)                     si no se entiende
    La marca de tiempo (?t=1h30m) se lee con el mismo parser que YouTube
    (parse_yt_timestamp esta definido mas abajo; se resuelve en tiempo de llamada).
    """
    if not text:
        return None, None, None, None
    t = text.strip()
    m = _TWITCH_VOD_RE.search(t)
    if m:
        vod_id = m.group(2) or m.group(3)
        hint = m.group(1).lower() if m.group(1) else None
        return "vod", vod_id, parse_yt_timestamp(t), hint
    channel = normalize_channel(t)
    if channel:
        return "live", channel, None, channel
    return None, None, None, None


def find_player():
    """Devuelve ('mpv'|'vlc', ruta) o (None, None)."""
    bundled = [str(APP_DIR / "mpv" / "mpv.exe"), str(APP_DIR / "mpv.exe")]
    candidates = bundled + [
        shutil.which("mpv"),
        r"C:\Program Files\MPV Player\mpv.exe",
        r"C:\Program Files (x86)\MPV Player\mpv.exe",
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "mpv" / "mpv.exe"),
    ]
    for c in candidates:
        if c and Path(c).is_file():
            return "mpv", c
    vlc = shutil.which("vlc")
    for c in [vlc, r"C:\Program Files\VideoLAN\VLC\vlc.exe",
              r"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe"]:
        if c and Path(c).is_file():
            return "vlc", c
    return None, None


def streamlink_prefix():
    """Devuelve la lista-comando base de streamlink, o None si no esta."""
    if getattr(sys, "frozen", False):
        return [sys.executable, "-m", "streamlink"]
    exe = shutil.which("streamlink")
    if exe:
        return [exe]
    candidate = Path(sys.executable).parent / "Scripts" / "streamlink.exe"
    if candidate.is_file():
        return [str(candidate)]
    try:
        import importlib.util
        if importlib.util.find_spec("streamlink") is not None:
            return [sys.executable, "-m", "streamlink"]
    except Exception:
        pass
    return None


# --------------------------------------------------------------------------
# Modo directo: token GQL + playlist maestra HLS (solo stdlib)
# --------------------------------------------------------------------------
def _gql_playback_token(channel=None, vod_id=None):
    body = json.dumps([{
        "operationName": "PlaybackAccessToken",
        "extensions": {"persistedQuery": {"version": 1, "sha256Hash": PLAYBACK_TOKEN_HASH}},
        "variables": {
            "isLive": vod_id is None,
            "login": channel or "",
            "isVod": vod_id is not None,
            "vodID": vod_id or "",
            "playerType": "embed", "platform": "site",
        },
    }]).encode("utf-8")
    req = urllib.request.Request(
        "https://gql.twitch.tv/gql",
        data=body,
        method="POST",
        headers={
            "Client-ID": CLIENT_ID,
            "Content-Type": "application/json",
            "User-Agent": USER_AGENT,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        raise TwitchLiteError(
            f"Twitch respondio HTTP {e.code} al pedir el token. "
            "Puede que haya caducado el Client-ID/hash (actualiza Streamlink)."
        ) from e
    except urllib.error.URLError as e:
        raise TwitchLiteError(f"Sin conexion con Twitch: {e.reason}") from e
    try:
        _data = data[0]["data"]
        tok = _data.get("streamPlaybackAccessToken") or _data.get("videoPlaybackAccessToken")
    except Exception:
        tok = None
    if not tok:
        if vod_id:
            raise TwitchLiteError(f"El VOD {vod_id} no existe o no esta disponible.")
        raise ChannelOffline(f"«{channel}» no esta en directo ahora (o no existe).")
    return tok["signature"], tok["value"]


def _fetch_master_variants(channel=None, vod_id=None):
    sig, token = _gql_playback_token(channel=channel, vod_id=vod_id)
    params = {
        "platform": "web",
        "p": str(random.randint(0, 999999)),
        "allow_source": "true",
        "allow_audio_only": "true",
        "playlist_include_framerate": "true",
        "multigroup_video": "true",
        "supported_codecs": "h264",
    }
    if vod_id:
        params["nauthsig"] = sig
        params["nauth"] = token
        master_url = (
            f"https://usher.ttvnw.net/vod/v2/{vod_id}.m3u8?"
            + urllib.parse.urlencode(params)
        )
    else:
        params["sig"] = sig
        params["token"] = token
        params["fast_bread"] = "True"
        master_url = (
            f"https://usher.ttvnw.net/api/v2/channel/hls/{channel}.m3u8?"
            + urllib.parse.urlencode(params)
        )
    req = urllib.request.Request(
        master_url,
        headers={
            "User-Agent": USER_AGENT,
            "Referer": "https://player.twitch.tv",
            "Origin": "https://player.twitch.tv",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            text = r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            if vod_id:
                raise TwitchLiteError(
                    f"El VOD {vod_id} no esta disponible (puede ser privado o solo para suscriptores).") from e
            raise ChannelOffline(f"«{channel}» no esta en directo ahora (o no existe).")
        raise TwitchLiteError(f"Twitch respondio HTTP {e.code} al pedir la playlist.") from e
    except urllib.error.URLError as e:
        raise TwitchLiteError(f"Sin conexion con Twitch: {e.reason}") from e

    variants = []
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if not line.startswith("#EXT-X-STREAM-INF") or i + 1 >= len(lines):
            continue
        attrs = {}
        for k, v in re.findall(r'([A-Z-]+)=("[^"]*"|[^,]+)', line):
            attrs[k] = v.strip('"')
        uri = urllib.parse.urljoin(master_url, lines[i + 1].strip())
        res = attrs.get("RESOLUTION", "")
        width, height = (int(x) for x in res.split("x")) if "x" in res else (0, 0)
        try:
            fps = float(attrs.get("FRAME-RATE", "0"))
        except ValueError:
            fps = 0.0
        variants.append({
            "id": attrs.get("STABLE-VARIANT-ID", ""),
            "name": attrs.get("IVS-NAME", attrs.get("STABLE-VARIANT-ID", "")),
            "bandwidth": int(attrs.get("BANDWIDTH", "0") or 0),
            "width": width,
            "height": height,
            "fps": fps,
            "groups": attrs.get("IVS-GROUPS", ""),
            "url": uri,
        })
    if not variants:
        raise ChannelOffline(f"«{channel}» no tiene streams disponibles ahora.")
    return variants


def _choose_variant(variants, target_height):
    """target_height: None=mejor, 0=solo audio, >0=altura deseada."""
    video = [v for v in variants if v["height"] > 0 and "portrait" not in v["id"]]
    if not video:  # canal vertical puro / solo portrait
        video = [v for v in variants if v["height"] > 0]
    if target_height == 0:
        audio = [v for v in variants if v["height"] == 0]
        return audio[0] if audio else max(video, key=lambda v: v["bandwidth"])
    if target_height is None:
        return max(video, key=lambda v: v["bandwidth"])
    exact = [v for v in video if v["height"] == target_height]
    if exact:
        return max(exact, key=lambda v: (v["fps"], v["bandwidth"]))
    below = [v for v in video if v["height"] < target_height]
    if below:
        return max(below, key=lambda v: (v["height"], v["fps"], v["bandwidth"]))
    return max(video, key=lambda v: v["bandwidth"])


# --------------------------------------------------------------------------
# Configuracion local (historial minimo)
# --------------------------------------------------------------------------
def load_config():
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return {}


def save_config(cfg):
    try:
        CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def kill_tree(proc):
    if proc is None or proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True, timeout=10,
            )
            return
        except Exception:
            pass
    try:
        proc.terminate()
    except Exception:
        pass


# --------------------------------------------------------------------------
# Interfaz grafica
# --------------------------------------------------------------------------
class UiEvents:
    """Keep control messages reliable, limit backlog of expendable UI chatter."""
    def __init__(self):
        self.control = queue.SimpleQueue()
        self.logs = deque(maxlen=160)
        self.chat = deque(maxlen=180)
        self.lock = threading.Lock()
        self.next_bulk = 0

    def put(self, event):
        if event[0] not in ("log", "chat_msg"):
            self.control.put(event)
            return
        with self.lock:
            (self.logs if event[0] == "log" else self.chat).append(event)

    def get_nowait(self):
        try:
            return self.control.get_nowait()
        except queue.Empty:
            with self.lock:
                queues = (self.logs, self.chat)
                for offset in range(2):
                    index = (self.next_bulk + offset) % 2
                    if queues[index]:
                        self.next_bulk = 1 - index
                        return queues[index].popleft()
            raise queue.Empty


def thumbnail_png(data):
    """Small static thumbnails; decoding stays off the UI thread."""
    import io
    from PIL import Image
    with Image.open(io.BytesIO(data)) as source:
        if source.width * source.height > 4_000_000:
            raise ValueError("Miniatura demasiado grande")
        im = source.convert("RGB")
    try:
        im.thumbnail((112, 63), Image.Resampling.LANCZOS)
        with io.BytesIO() as out:
            im.save(out, format="PNG")
            return out.getvalue()
    finally:
        im.close()


def build_gui(autoplay=None, smoke_output=None, start_overlay=False):
    import tkinter as tk
    from tkinter import messagebox, ttk

    cfg = load_config()
    cfg.pop("twitch_min_latency", None)
    history = [h for h in cfg.get("history", []) if isinstance(h, str)][:15]
    last_quality = cfg.get("quality", QUALITIES[0][0])
    if last_quality not in [q[0] for q in QUALITIES]:
        last_quality = QUALITIES[0][0]

    player_kind, player_path = find_player()
    sl_prefix = streamlink_prefix()
    if os.environ.get("TWITCHLITE_FORCE_DIRECT"):
        sl_prefix = None  # diagnostico: obliga al modo directo (mpv + token)
    if player_kind and sl_prefix:
        mode_text = "Modo sin anuncios: Streamlink (filtra anuncios) + " + player_kind
    elif player_kind:
        mode_text = "Modo directo: " + player_kind + " (algunos canales pueden mostrar anuncios)"
    else:
        mode_text = "Falta el reproductor: ejecuta instalar.bat"

    root = tk.Tk()
    root.title("Twitch-Lite")
    _saved_geo = cfg.get("window_geometry") or ""
    _saved_w = 0
    try:
        _saved_w = int(_saved_geo.split("x")[0])
    except Exception:
        _saved_w = 0
    try:
        root.geometry(_saved_geo if _saved_w >= 600 else "780x540")
    except Exception:
        root.geometry("780x540")
    root.minsize(620, 440)
    root.configure(bg="#171c2d")

    def use_dark_titlebar():
        if os.name != "nt":
            return
        try:
            import ctypes
            from ctypes import wintypes
            get_ancestor = ctypes.windll.user32.GetAncestor
            get_ancestor.argtypes = (wintypes.HWND, wintypes.UINT)
            get_ancestor.restype = wintypes.HWND
            wrapper = get_ancestor(root.winfo_id(), 2) or root.winfo_id()
            enabled = ctypes.c_int(1)
            ctypes.windll.dwmapi.DwmSetWindowAttribute(
                wintypes.HWND(wrapper), 20, ctypes.byref(enabled), ctypes.sizeof(enabled))
        except (AttributeError, OSError, tk.TclError):
            pass

    root.after_idle(use_dark_titlebar)

    body = tk.Frame(root, bg="#171c2d")
    body.pack(fill="both", expand=True)
    main_frame = tk.Frame(body, bg="#171c2d")
    main_frame.pack(fill="both", expand=True)

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
        style.configure("TButton", background="#222a40", foreground="#f0f1ff",
                        bordercolor="#35405b", darkcolor="#222a40", lightcolor="#222a40",
                        padding=(13, 7), font=("Segoe UI", 10))
        style.map("TButton", background=[("active", "#303952")],
                  foreground=[("disabled", "#64708e")])
        style.configure("Quick.TRadiobutton",background="#171c2d",foreground="#f0f1ff",
                        indicatorbackground="#242d46",indicatorforeground="#bea9f8",padding=2)
        style.map("Quick.TRadiobutton",background=[("active","#171c2d")],
                  foreground=[("disabled","#64708e")])
        style.configure("TCheckbutton", background="#171c2d", foreground="#f0f1ff",
                        indicatorbackground="#242d46", indicatorforeground="#bea9f8")
        style.map("TCheckbutton", background=[("active", "#171c2d")])
        style.configure("Compact.TCombobox", foreground="#f0f1ff", fieldbackground="#121727",
                        background="#222a40", arrowcolor="#bea9f8", bordercolor="#927bc8",
                        lightcolor="#121727", darkcolor="#121727", insertcolor="#f0f1ff",
                        selectbackground="#57477f", selectforeground="#ffffff", padding=(12, 10))
        style.configure("Ghost.Compact.TCombobox", foreground="#a6b0ca")
        style.map("Compact.TCombobox", fieldbackground=[("readonly", "#302749")],
                  foreground=[("readonly", "#d9caff")])
        root.option_add("*TCombobox*Listbox.background", "#20273b")
        root.option_add("*TCombobox*Listbox.foreground", "#f0f1ff")
        root.option_add("*TCombobox*Listbox.selectBackground", "#57477f")
        style.configure("Treeview", background="#20273b", fieldbackground="#20273b",
                        foreground="#a6b0ca", rowheight=72, borderwidth=0)
        style.configure("Treeview.Heading", background="#303a56", foreground="#f0f1ff")
        style.map("Treeview", background=[("selected", "#bea9f8")],
                  foreground=[("selected", "white")])
    except Exception:
        pass

    from chat_fast import Discovery, image as fast_emote_image, merged as merge_emotes, token_spans
    from mpv_speed import PlayerSpeed
    events = UiEvents()
    providers = None
    image_cache = OrderedDict()
    image_pixels = 0
    chat_batch = []
    image_futures = {}
    emote_executor = None
    chat_serial = 0
    draw_performance = None
    thumbnail_lock = threading.Lock()
    thumbnail_state = {"thread": None, "pending": None, "revision": 0}
    state = {"proc": None, "playing": False, "stopping": False, "channel": None,
             "current": None, "refreshing": False, "speed_control": None, "speed_op": 0,
             "starting": False, "switch": None, "switch_next": None,
             "yt_results": [], "yt_gen": 0, "thumb_cache": {}, "yt_iids": {},
             "yt_queue": [], "yt_login_running": False, "updating": False,
             "twitch_login_running": False, "follows": [],
             "chat_on": False, "chat_sock": None, "chat_win": None, "chat_text": None,
             "chat_entry": None, "chat_channel": None, "chat_is_mod": False,
             "chat_broadcaster_id": None, "chat_tags": set(),
             "emote_map": {}, "emote_imgs": {}, "emote_order": [],
             "emote_inflight": set(), "emote_failed": set()}

    # Una superficie para enlaces. mode_var sólo decide controles contextuales.
    mode_var = tk.StringVar(value="twitch")
    header = tk.Frame(main_frame, bg="#191e30", height=48)
    header.pack(fill="x")
    header.pack_propagate(False)
    tk.Label(header, text="▶", fg="#17142a", bg="#bea9f8", padx=6, pady=3,
             font=("Segoe UI Symbol", 9, "bold")).pack(side="left", padx=(20, 10), pady=9)
    tk.Label(header, text="Twitch-Lite", fg="#f0f1ff", bg="#191e30",
             font=("Segoe UI", 12, "bold")).pack(side="left")
    tk.Frame(main_frame, height=1, bg="#303952").pack(fill="x")
    frm = tk.Frame(main_frame, bg="#171c2d")
    frm.pack(fill="x", padx=30, pady=(22, 0))
    from tkinter.font import Font
    badge_font = Font(root=root, family="Segoe UI", size=10, weight="bold")
    source_badge = tk.Canvas(frm, height=29, background="#171c2d", bd=0, highlightthickness=0)
    source_badge.grid(row=0, column=0, columnspan=2, sticky="w", pady=(0, 16))

    def paint_source_badge(value):
        width=badge_font.measure(value)+25
        r=14
        source_badge.configure(width=width)
        source_badge.delete("all")
        source_badge.create_polygon(r,0,width-r,0,width,0,width,14,width,28,width-r,28,
                                    r,28,0,28,0,14,0,0,
                                    smooth=True,splinesteps=16,fill="#302749",outline="")
        source_badge.create_text(13,14,text=value,anchor="w",font=badge_font,fill="#d1bbff")

    paint_source_badge("DETECCIÓN AUTOMÁTICA")
    channel_label = tk.Label(frm, text="¿Qué quieres ver?", fg="#f0f1ff", bg="#171c2d",
                             font=("Segoe UI", 26, "bold"), anchor="w")
    channel_label.grid(row=1, column=0, columnspan=2, sticky="ew")
    hint_label = tk.Label(frm, text="Reproductor de escritorio para Twitch y YouTube",
                          fg="#a6b0ca", bg="#171c2d", font=("Segoe UI", 11), anchor="w")
    hint_label.grid(row=2, column=0, columnspan=2, sticky="ew", pady=(3, 8))
    frm.columnconfigure(0, weight=1)
    placeholder = "Pega un enlace de Twitch o YouTube"
    channel_var = tk.StringVar(value=cfg.get("last_channel", ""))
    channel_box = ttk.Combobox(frm, textvariable=channel_var, values=history, style="Compact.TCombobox",
                               font=("Segoe UI", 11), width=44)
    channel_box.grid(row=3, column=0, sticky="ew")
    if not channel_var.get():
        channel_var.set(placeholder)
    # Un placeholder real para la vista, no un dato enviado a los reproductores.
    def entry_for_playback():
        val = channel_var.get()
        return "" if val == placeholder else val

    def clear_placeholder(_event=None):
        if channel_var.get() == placeholder:
            channel_var.set("")

    def restore_placeholder(_event=None):
        if not channel_var.get().strip():
            channel_var.set(placeholder)

    channel_box.bind("<FocusIn>", clear_placeholder)
    channel_box.bind("<FocusOut>", restore_placeholder)
    channel_box.bind("<Button-1>", clear_placeholder, add="+")
    play_btn = tk.Button(frm, text="Reproducir", fg="#17142a", bg="#bea9f8",
                         activebackground="#d3c1ff", activeforeground="#17142a",
                         disabledforeground="#665d7d", relief="flat", highlightthickness=0,
                         font=("Segoe UI", 11, "bold"), padx=17, pady=7, cursor="hand2")
    play_btn.grid(row=3, column=1, sticky="ns", padx=(12, 0))

    # Tarjeta: estado real, identidad del video y controles del mpv existente.
    playback_card = tk.Frame(main_frame, bg="#1e253a", highlightthickness=1,
                             highlightbackground="#313b59")
    playback_card.pack(fill="x", padx=30, pady=(28, 0))
    play_tile = tk.Label(playback_card, text="▶", fg="#efe8ff", bg="#342e50",
                         font=("Segoe UI Symbol", 16, "bold"), padx=17, pady=12)
    play_tile.pack(side="left", padx=(16, 14), pady=16)
    card_info = tk.Frame(playback_card, bg="#1e253a")
    card_info.pack(side="left", fill="x", expand=True, pady=10)
    playing_badge = tk.Label(card_info, text="●  LISTO", bg="#1e253a", fg="#a6b0ca",
                             font=("Segoe UI", 9, "bold"), anchor="w")
    playing_badge.pack(fill="x")
    playback_title = tk.Label(card_info, text="Todavía no hay video", bg="#1e253a", fg="#f0f1ff",
                               font=("Segoe UI", 13, "bold"), anchor="w", wraplength=335, justify="left")
    playback_title.pack(fill="x")
    mode_label = tk.Label(card_info, text="El video se abre en su propia ventana",
                          fg="#a6b0ca", bg="#1e253a", font=("Segoe UI", 9), anchor="w")
    mode_label.pack(fill="x")
    card_actions = tk.Frame(playback_card, bg="#1e253a")
    card_actions.pack(side="right", padx=(10, 16), pady=10)
    status_var = tk.StringVar(value="Listo.")

    def focus_current_video():
        proc = state.get("proc")
        if not proc or proc.poll() is not None or os.name != "nt":
            return
        try:
            from twitch_overlay import find_video, set_fg
            video = find_video(proc.pid)
            if video and set_fg(video):
                return
        except (ImportError, AttributeError, OSError, tk.TclError):
            pass
        log("No se pudo enfocar la ventana de video; selecciónala en la barra de tareas.")
        mode_label.configure(text="Si el video está minimizado, ábrelo en la barra de tareas.")

    show_video_btn = ttk.Button(card_actions, text="Mostrar video", command=focus_current_video, state="disabled")
    show_video_btn.pack(anchor="e")
    stop_btn = ttk.Button(card_actions, text="Detener", state="disabled")
    stop_btn.pack(anchor="e", pady=(4, 0))

    def redraw_playback_card(*_):
        cur = state.get("current") or {}
        playing = bool(state.get("playing"))
        kind = cur.get("kind") or ""
        health = status_var.get()
        is_error = health == "Error."
        busy = health.startswith(("Conectando", "Reproduciendo", "Actualizando", "Deteniendo"))
        label = "REPRODUCIENDO" if playing else ("ERROR" if is_error else "CARGANDO" if busy else "LISTO")
        playing_badge.configure(text=f"●  {label}", fg="#7de2bd" if playing else "#ffb5bd" if is_error else "#a6b0ca")
        text = (cur.get("channel") or cur.get("id") or "Lista de YouTube") if playing else (
            health if health and health != "Listo." else "Todavía no hay video")
        playback_title.configure(text=str(text)[:85])
        if playing:
            platform = "YouTube" if kind.startswith("yt") else "Twitch"
            detail=f"{platform} · ventana de {player_kind or 'video'}"
            if health.startswith(("Comprobando ","No se pudo abrir ","Video verificado.","Ese enlace no es",
                                  "Pega un enlace válido","El cambio verificado requiere")):
                detail=health
            mode_label.configure(text=detail)
        else:
            mode_label.configure(text="El video se abre en su propia ventana")
        show_video_btn.configure(state="normal" if playing and player_kind == "mpv" else "disabled")

    status_var.trace_add("write", redraw_playback_card)

    # Compacta conserva la calidad y expone una acción rápida de velocidad.
    frm2 = tk.Frame(main_frame, bg="#171c2d")
    frm2.pack(fill="x", padx=30, pady=(18, 0))
    tk.Label(frm2, text="Calidad", fg="#a6b0ca", bg="#171c2d",
             font=("Segoe UI", 10)).pack(side="left")
    quality_var = tk.StringVar(value=last_quality)
    ttk.Combobox(frm2, textvariable=quality_var, state="readonly", style="Compact.TCombobox",
                 values=[q[0] for q in QUALITIES], font=("Segoe UI", 9, "bold"), width=18).pack(side="left", padx=(8, 0))
    shortcuts=tk.Frame(frm2,bg="#171c2d")
    shortcuts.pack(side="right")
    _speed_saved=cfg.get("playback_speed","1x")
    speed_var=tk.StringVar(value=_speed_saved if _speed_saved in ("1x","1.25x","1.5x","2x") else "1x")
    quick_speed=tk.Frame(shortcuts,bg="#171c2d")
    quick_speed.pack(side="left",padx=(0,14))
    tk.Label(quick_speed,text="Velocidad",fg="#a6b0ca",bg="#171c2d",font=("Segoe UI",9)).pack(side="left",padx=(0,6))
    speed_buttons=[]
    for shown,val in (("1×","1x"),("2×","2x")):
        b=ttk.Radiobutton(quick_speed,text=shown,value=val,variable=speed_var,style="Quick.TRadiobutton")
        b.pack(side="left",padx=(0,4))
        if player_kind!="mpv":
            b.state(["disabled"])
        speed_buttons.append(b)
    speed_row=tk.Frame(main_frame,bg="#171c2d")
    tk.Label(speed_row,text="Velocidad fina",fg="#a6b0ca",bg="#171c2d",font=("Segoe UI",10)).pack(side="left")
    ttk.Combobox(speed_row,textvariable=speed_var,state="readonly" if player_kind=="mpv" else "disabled",
                 style="Compact.TCombobox",values=["1x","1.25x","1.5x","2x"],
                 font=("Segoe UI",9),width=7).pack(side="left",padx=(8,0))
    speed_sync={"ignore":False,"seen":None}

    def speed_value():
        return {"1x":1.0,"1.25x":1.25,"1.5x":1.5,"2x":2.0}.get(speed_var.get(),1.0)

    def speed_args():
        v=speed_value()
        return [f"--speed={v:g}"] if v!=1.0 else []

    def speed_suffix():
        v=speed_value()
        return f" · velocidad {v:g}×" if v!=1.0 else ""

    def request_playing_speed():
        control=state.get("speed_control")
        if not control:
            return
        state["speed_op"]+=1
        n=state["speed_op"]
        value=speed_value()
        def attempt(left=4):
            if control is not state.get("speed_control") or n!=state["speed_op"] or control.closed:
                return
            try:
                control.request(value)
            except OSError:
                if left:
                    root.after(65,lambda:attempt(left-1))
                else:
                    log("mpv no aceptó el ajuste de velocidad; vuelve a elegir 1× o 2×.")
        attempt()

    def _on_speed_change(*_a):
        if speed_sync["ignore"]:
            return
        cfg["playback_speed"]=speed_var.get()
        save_config(cfg)
        request_playing_speed()

    speed_var.trace_add("write",_on_speed_change)

    def poll_playing_speed(control):
        proc=state.get("proc")
        if state.get("speed_control") is not control or not proc or proc.poll() is not None:
            return
        data=control.readback()
        if data is not None and data!=speed_sync["seen"]:
            speed_sync["seen"]=data
            _,actual,why=data
            if why=="edge":
                speed_sync["ignore"]=True
                try:
                    speed_var.set("1x")
                finally:
                    speed_sync["ignore"]=False
                log("Alcanzaste el borde del directo; mpv vuelve a 1×.")
        root.after(400,lambda:poll_playing_speed(control))

    # Opciones generales (valen para Twitch y YouTube): siempre visibles.
    frm2b = tk.Frame(main_frame, bg="#171c2d")
    advanced_var = tk.BooleanVar(value=False)
    comp_var = tk.BooleanVar(value=bool(cfg.get("audio_compressor", False)))
    btn_comp_check = tk.Checkbutton(frm2b, text="Compresor de audio",
                                    variable=comp_var,
                                    fg="#f0f1ff", bg="#171c2d", activebackground="#171c2d",
                                    activeforeground="#f0f1ff", selectcolor="#20273b",
                                    font=("Segoe UI", 9, "bold"))
    btn_comp_check.pack(side="left")
    hwdec_var = tk.BooleanVar(value=bool(cfg.get("hardware_decode", True)))
    btn_hwdec_check = tk.Checkbutton(frm2b, text="Aceleración por hardware",
                                     variable=hwdec_var,
                                     fg="#f0f1ff", bg="#171c2d", activebackground="#171c2d",
                                     activeforeground="#f0f1ff", selectcolor="#20273b",
                                     font=("Segoe UI", 9, "bold"))
    btn_hwdec_check.pack(side="left", padx=(12, 0))
    # Barra de progreso en VOD: solo Twitch (se oculta en YouTube via set_mode).
    # Activada, los VOD van en modo directo con el OSC de mpv (se puede adelantar
    # deslizando), a costa de posibles anuncios del servidor.
    vodseek_var = tk.BooleanVar(value=bool(cfg.get("twitch_vod_seekbar", False)))
    btn_vodseek_check = tk.Checkbutton(frm2b, text="Barra de progreso en VOD",
                                       variable=vodseek_var,
                                       fg="#f0f1ff", bg="#171c2d", activebackground="#171c2d",
                                       activeforeground="#f0f1ff", selectcolor="#20273b",
                                       font=("Segoe UI", 9, "bold"))
    btn_vodseek_check.pack(side="left", padx=(12, 0))

    def toggle_vodseek():
        cfg["twitch_vod_seekbar"] = bool(vodseek_var.get())
        save_config(cfg)
        if vodseek_var.get():
            log("Barra de progreso en VOD activada: se reproduciran en modo directo con barra "
                "deslizable (Twitch puede insertar anuncios en modo directo).")
        else:
            log("Barra de progreso en VOD desactivada: los VOD vuelven al modo sin anuncios (sin adelantar).")

    # Pie fiel a Compacta. Las herramientas del reproductor quedan en Ajustes.
    btn_row = tk.Frame(main_frame, bg="#171c2d")
    btn_row.pack(fill="x", padx=30, pady=(20, 8))
    layout_height = {"auto": None, "before": None}
    chat_summary = tk.Button(btn_row, text="Opciones de chat", fg="#7de2bd", bg="#171c2d",
                             activeforeground="#f0f1ff", activebackground="#171c2d",
                             disabledforeground="#a6b0ca", cursor="hand2", relief="flat",
                             bd=0, highlightthickness=0, font=("Segoe UI", 10), padx=4)
    chat_summary.pack(side="right")
    detail_actions = tk.Frame(main_frame, bg="#171c2d")

    def fit_auxiliary_height():
        root.update_idletasks()
        height=root.winfo_height()
        need=min(root.winfo_screenheight()-100,max(540,root.winfo_reqheight()))
        saved=layout_height
        if need>height+2:
            if saved["before"] is None:
                saved["before"]=height
            saved["auto"]=need
            root.geometry(f"{root.winfo_width()}x{need}")
        elif saved["before"] and saved["auto"] and abs(height-saved["auto"])<3 and need<height:
            back=max(need,saved["before"])
            root.geometry(f"{root.winfo_width()}x{back}")
            saved["auto"]=back if back>saved["before"] else None
            if saved["auto"] is None:
                saved["before"]=None

    def schedule_aux_fit():
        root.after_idle(fit_auxiliary_height)

    def toggle_advanced():
        opened = not advanced_var.get()
        advanced_var.set(opened)
        settings_btn.configure(text="Ajustes   v" if opened else "Ajustes   ›")
        if opened:
            detail_actions.pack(fill="x", padx=30, pady=(5, 0), before=panel_anchor)
            speed_row.pack(fill="x", padx=30, pady=(5, 0), before=panel_anchor)
            frm2b.pack(fill="x", padx=30, pady=(5, 0), before=panel_anchor)
            account_row.pack(fill="x", padx=30, pady=(3, 0), before=panel_anchor)
            yt_sub_row.pack(fill="x", padx=30, pady=(3, 0), before=panel_anchor)
            help_label.pack(anchor="w", padx=30, pady=(8, 10), before=panel_anchor)
            if mode_var.get() == "twitch":
                btn_open_twitch.pack(side="right")
        else:
            for item in (detail_actions, speed_row, frm2b, account_row, yt_sub_row, help_label):
                item.pack_forget()
            btn_open_twitch.pack_forget()
        sync_live_controls()
        schedule_aux_fit()

    settings_btn = ttk.Button(btn_row, text="Ajustes   ›", command=toggle_advanced)
    settings_btn.pack(side="left")
    refresh_btn = ttk.Button(detail_actions, text="Actualizar stream", state="disabled")
    refresh_btn.pack(side="left")
    def open_entry_in_browser():
        kind, target = classify_media_input(entry_for_playback())
        if kind != "twitch":
            return
        _k, _v, _s, _h = parse_twitch_target(target)
        if _k == "vod":
            webbrowser.open(f"https://www.twitch.tv/videos/{_v}")
        elif _k == "live":
            webbrowser.open(f"https://twitch.tv/{_v}")

    btn_open_twitch = ttk.Button(detail_actions, text="Abrir en Twitch", command=open_entry_in_browser)
    update_btn = ttk.Button(detail_actions, text="Actualizar app")
    update_btn.pack(side="right", padx=(0, 8))

    # El ancla queda empaquetada aunque los diagnósticos estén cerrados.
    panel_anchor = tk.Frame(main_frame, height=1, bg="#171c2d")
    panel_anchor.pack(fill="x")
    log_box = tk.Text(main_frame, height=7, bg="#121727", fg="#c3c9de", insertbackground="#f0f1ff",
                      relief="flat", font=("Consolas", 8), state="disabled", wrap="word", padx=10, pady=8)
    diag_var = tk.BooleanVar(value=False)

    def toggle_diagnostics():
        show_log = not diag_var.get()
        diag_var.set(show_log)
        if show_log:
            log_box.pack(fill="both", expand=True, padx=30, pady=(5, 10))
        else:
            log_box.pack_forget()
        schedule_aux_fit()

    ttk.Button(btn_row, text="Diagnóstico", command=toggle_diagnostics).pack(side="left", padx=(8, 0))
    thumb_var = tk.BooleanVar(value=bool(cfg.get("youtube_thumbnails", True)))
    thumb_toggle = ttk.Checkbutton(frm2b, text="Miniaturas de YouTube", variable=thumb_var)
    thumb_toggle.pack(side="left", padx=(12, 0))

    # --- YouTube: fila de cuenta/suscripciones + resultados (se muestran en modo YouTube) ---
    yt_sub_row = tk.Frame(main_frame, bg="#171c2d")
    btn_yt_connect = tk.Button(yt_sub_row, text="Conectar YouTube", fg="white", bg="#bea9f8",
                               activebackground="#ad94f1", activeforeground="white",
                               relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=5, cursor="hand2")
    btn_yt_connect.pack(side="left")
    btn_yt_subs = tk.Button(yt_sub_row, text="Mis suscripciones", fg="#f0f1ff", bg="#20273b",
                            activebackground="#303a56", activeforeground="white",
                            relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=5, cursor="hand2")
    btn_yt_subs.pack(side="left", padx=(8, 0))
    btn_yt_sugg = tk.Button(yt_sub_row, text="Sugerencias", fg="#f0f1ff", bg="#20273b",
                            activebackground="#303a56", activeforeground="white",
                            relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=5, cursor="hand2")
    btn_yt_sugg.pack(side="left", padx=(8, 0))
    yt_list_frame = tk.Frame(main_frame, bg="#171c2d")
    yt_list = ttk.Treeview(yt_list_frame, columns=("title",), show="tree headings",
                           height=6, selectmode="browse")
    yt_list.heading("#0", text="Video")
    yt_list.column("#0", stretch=True, minwidth=200)
    yt_scroll = ttk.Scrollbar(yt_list_frame, orient="vertical", command=yt_list.yview)
    yt_list.configure(yscrollcommand=yt_scroll.set)
    yt_scroll.pack(side="right", fill="y")
    yt_list.pack(side="left", fill="both", expand=True)
    account_row = tk.Frame(main_frame, bg="#171c2d")
    btn_twitch_connect = tk.Button(account_row, text="Conectar Twitch", fg="white", bg="#bea9f8",
                                   activebackground="#ad94f1", activeforeground="white",
                                   relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=5, cursor="hand2")
    btn_twitch_connect.pack(side="left")
    btn_follows = tk.Button(account_row, text="Seguidos en vivo", fg="#f0f1ff", bg="#20273b",
                            activebackground="#303a56", activeforeground="white",
                            relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=5, cursor="hand2")
    btn_follows.pack(side="left", padx=(8, 0))
    tk.Label(account_row, text="Cuentas opcionales", bg="#171c2d", fg="#a6b0ca").pack(side="left", padx=10)
    chat_var = tk.BooleanVar(value=False)
    overlay_var = tk.BooleanVar(value=False)
    overlay_holder = {"gui": None, "owns_chat": False, "settings": None, "full_check": None}
    overlay_options = cfg.get("overlay_options")
    if not isinstance(overlay_options, dict):
        overlay_options = {}
    # The chat control uses the same panel state as the regular chat row.

    def overlay_target():
        cur = state.get("current") or {}
        if cur.get("kind") != "twitch":
            return None, None
        return state["proc"], cur.get("channel")

    def enable_overlay():
        if not overlay_var.get():
            if overlay_holder["gui"]:
                overlay_holder["gui"].stop()
                overlay_holder["gui"] = None
            if overlay_holder["owns_chat"] and not chat_var.get():
                close_chat()
            overlay_holder["owns_chat"] = False
            log("Chat sobre el video desactivado.")
            sync_live_controls()
            return
        try:
            from twitch_overlay import Overlay
            overlay_holder["gui"] = Overlay(root, overlay_target, lambda: overlay_options,
                on_error=lambda message: log(f"Chat sobre video no disponible: {message}"),
                on_save=lambda: persist_overlay_options(),preview_window=overlay_settings_hwnd)
            overlay_holder["gui"].start()
        except (ImportError, OSError, tk.TclError) as exc:
            overlay_var.set(False)
            log(f"No se pudo activar el chat sobre el video: {exc}")
            return
        _, channel = overlay_target()
        if channel and not state.get("chat_on"):
            overlay_holder["owns_chat"] = not chat_var.get()
            open_chat(channel, show_window=chat_var.get())
        log("Chat sobre video activado para directos de Twitch en mpv. Se muestra al enfocar el video.")
        sync_live_controls()

    def persist_overlay_options():
        cfg["overlay_options"]=overlay_options
        save_config(cfg)

    def overlay_settings_hwnd():
        d=overlay_holder.get("settings")
        if d is None or not d.winfo_exists() or not d.winfo_viewable():
            return None
        try:
            from twitch_overlay import root_hwnd
            return root_hwnd(d)
        except (ImportError,OSError,tk.TclError):
            return None

    def overlay_settings():
        current=overlay_holder.get("settings")
        if current is not None and current.winfo_exists():
            if current.state()=="iconic":
                current.deiconify()
            current.lift()
            current.focus_set()
            return
        # Tk still destroys its child on application exit, but Windows has no native owner.
        dlg=tk.Toplevel(root)
        overlay_holder["settings"]=dlg
        dlg.title("Ajustar chat")
        dlg.resizable(False,False)
        panel=ttk.Frame(dlg,padding=14)
        panel.pack(fill="both",expand=True)
        side=tk.StringVar(master=dlg,value="Izquierda" if overlay_options.get("side")=="left" else "Derecha")
        width=tk.IntVar(master=dlg,value=overlay_options.get("width",32))
        font_size=tk.IntVar(master=dlg,value=overlay_options.get("size",11))
        opacity=tk.IntVar(master=dlg,value=overlay_options.get("opacity",58))
        bold_messages=tk.BooleanVar(master=dlg,value=bool(overlay_options.get("bold_messages",True)))
        passes=tk.BooleanVar(master=dlg,value=bool(overlay_options.get("pass_clicks",True)))
        ttk.Label(panel,text="Lado").grid(row=0,column=0,sticky="w",padx=(0,12))
        sides=ttk.Frame(panel)
        sides.grid(row=0,column=1,sticky="w")
        for label,code in (("Izquierda","left"),("Derecha","right")):
            ttk.Radiobutton(sides,text=label,variable=side,value=label,
                command=lambda c=code:preview_setting("side",c,True)).pack(side="left",padx=(0,4))
        options=(("Ancho (%)","width",width,1,100),
                 ("Tamaño del texto","size",font_size,9,20),
                 ("Opacidad del fondo (%)","opacity",opacity,20,90))
        for i,(label,key,var,minimum,maximum) in enumerate(options,start=1):
            ttk.Label(panel,text=label).grid(row=i,column=0,sticky="w",pady=5)
            ttk.Spinbox(panel,textvariable=var,from_=minimum,to=maximum,
                        width=8,state="readonly").grid(row=i,column=1,sticky="w",pady=5)
        ttk.Checkbutton(panel,text="Dejar que los clics pasen al video",variable=passes).grid(
            row=4,column=0,columnspan=2,sticky="w",pady=(3,8))
        ttk.Checkbutton(panel,text="Mensajes en negrita",variable=bold_messages).grid(
            row=5,column=0,columnspan=2,sticky="w",pady=(0,8))
        full_check=ttk.Checkbutton(panel,text="Chat en vivo",variable=chat_var,command=toggle_chat)
        full_check.grid(row=6,column=0,columnspan=2,sticky="w",pady=(0,8))
        overlay_holder["full_check"]=full_check
        sync_live_controls()
        text="Los ajustes se ven al instante sobre mpv." if overlay_var.get() else (
            "Los ajustes se guardan ahora. Para verlos, activa Chat sobre el video en un directo de Twitch.")
        ttk.Label(panel,text=text,wraplength=300).grid(row=7,column=0,columnspan=2,sticky="w")
        timer={"id":None}

        def flush_options():
            timer["id"]=None
            try:
                persist_overlay_options()
            except OSError as e:
                log(f"No se pudieron guardar los ajustes de chat: {e}")

        def preview_setting(key,val,reset_x=False):
            overlay_options[key]=val
            if reset_x:
                overlay_options.pop("x",None)
            cfg["overlay_options"]=overlay_options
            gui=overlay_holder.get("gui")
            if gui is not None and gui.failure is None:
                try:
                    if key=="bold_messages":
                        gui.set_message_weight(bool(val))
                    gui.update()
                except (OSError,tk.TclError):
                    pass  # The next overlay tick handles native window changes.
            if timer["id"] is not None:
                dlg.after_cancel(timer["id"])
            timer["id"]=dlg.after(300,flush_options)

        def on_spin(var,key,lo,hi):
            try:
                val=int(var.get())
            except (ValueError,tk.TclError):
                return
            if lo<=val<=hi:
                preview_setting(key,val)

        def close_dialog():
            if timer["id"] is not None:
                dlg.after_cancel(timer["id"])
                flush_options()
            overlay_holder.update(settings=None,full_check=None)
            dlg.destroy()

        for label,key,var,minimum,maximum in options:
            var.trace_add("write",lambda *_a,v=var,k=key,lo=minimum,hi=maximum:on_spin(v,k,lo,hi))
        passes.trace_add("write",lambda *_:preview_setting("pass_clicks",bool(passes.get())))
        bold_messages.trace_add("write",lambda *_:preview_setting("bold_messages",bool(bold_messages.get())))
        ttk.Button(panel,text="Listo",command=close_dialog).grid(row=8,column=1,sticky="e",pady=(9,0))
        dlg.protocol("WM_DELETE_WINDOW",close_dialog)

        def place_once():
            if not dlg.winfo_exists():
                return
            try:
                from twitch_overlay import root_hwnd, near_preview, find_video
                gui=overlay_holder.get("gui")
                proc,_=overlay_target()
                video=gui.video if gui is not None else None
                if video is None and proc is not None and proc.poll() is None:
                    video=find_video(proc.pid)
                near_preview(root_hwnd(dlg),video,gui.visible_box if gui is not None else None)
            except (ImportError,OSError,tk.TclError):
                pass

        dlg.after_idle(place_once)

    overlay_quick=ttk.Checkbutton(shortcuts,text="Chat sobre el video",variable=overlay_var,
                                  command=enable_overlay)
    overlay_quick.pack(side="left")
    chat_summary.configure(command=overlay_settings)
    def toggle_compressor():
        cfg["audio_compressor"] = bool(comp_var.get())
        save_config(cfg)
        if comp_var.get():
            log("Compresor de audio activado (nivelado tipo 7TV): se aplica en la proxima reproduccion.")
        else:
            log("Compresor de audio desactivado: se aplica en la proxima reproduccion.")

    def audio_af_args():
        return [f"--af={AUDIO_COMPRESSOR_AF}"] if comp_var.get() else []

    def hwdec_value():
        return "auto" if hwdec_var.get() else "no"

    def toggle_hwdec():
        cfg["hardware_decode"] = bool(hwdec_var.get())
        save_config(cfg)
        if hwdec_var.get():
            log("Aceleracion por hardware activada (decodifica la GPU): se aplica en la proxima reproduccion.")
        else:
            log("Aceleracion por hardware desactivada (decodifica la CPU): se aplica en la proxima reproduccion "
                "o con Actualizar stream.")
    help_label = tk.Label(main_frame, text="Ayuda: doble clic en el historial para reproducir · Enter para reproducir · "
                        "en el video: espacio=pausa, f=pantalla completa, q=salir, m=silencio · "
                        "Actualizar stream reconecta (en directos va al borde en vivo)",
             fg="#a6b0ca", bg="#171c2d", font=("Segoe UI", 8),
             wraplength=620, justify="left")

    # --- Registro de actividad ---
    def log(msg):
        log_box.configure(state="normal")
        log_box.insert("end", str(msg)[:1000] + "\n")
        line_count = int(log_box.index("end-1c").split(".")[0])
        if line_count > 321:
            log_box.delete("1.0", f"{line_count - 320}.0")
        log_box.see("end")
        log_box.configure(state="disabled")

    def set_status(msg):
        status_var.set(msg)

    def remember(channel, quality_label):
        cfg["last_channel"] = channel
        cfg["quality"] = quality_label
        new_history = [channel] + [h for h in cfg.get("history", []) if h != channel]
        cfg["history"] = new_history[:15]
        save_config(cfg)
        channel_box.configure(values=cfg["history"])

    # --- Cierre de hijo y lectura de salida ---
    def reader_thread(proc):
        try:
            for line in proc.stdout:
                line = line.rstrip()
                if line:
                    events.put(("log", line))
        except Exception:
            pass

    def waiter_thread(proc,label,control=None):
        try:
            code=proc.wait()
        finally:
            if control is not None:
                control.close()
        events.put(("ended",(proc,label,code)))

    def start_process(cmd, label):
        kwargs = dict(
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        # mpv busca yt-dlp en el PATH (hook ytdl): anteponer la carpeta de la app
        # y la de yt-dlp.exe para que la edicion portable lo encuentre siempre.
        try:
            env = dict(os.environ)
            extra_paths = [str(APP_DIR)]
            _yd = find_ytdlp()
            if _yd:
                _yp = Path(_yd[0])
                if _yp.parent and str(_yp) != sys.executable:
                    extra_paths.append(str(_yp.parent))
            _sep = ";" if os.name == "nt" else ":"
            env["PATH"] = _sep.join(extra_paths + [env.get("PATH", "")])
            kwargs["env"] = env
        except Exception:
            pass
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        control=None
        if player_kind=="mpv":
            try:
                control=PlayerSpeed(live=(state.get("current") or {}).get("kind")=="twitch")
                cmd=control.decorate(cmd)
            except OSError as exc:
                if control:
                    control.close()
                control=None
                log(f"No se pudo preparar el cambio instantáneo de velocidad: {exc}")
        try:
            proc=subprocess.Popen(cmd,**kwargs)
        except Exception:
            if control:
                control.close()
            raise
        state["proc"]=proc
        state["starting"]=False
        state["speed_control"]=control
        speed_sync["seen"]=None
        if control:
            request_playing_speed()
            root.after(400,lambda:poll_playing_speed(control))
        state["playing"] = True
        state["stopping"] = False
        threading.Thread(target=reader_thread, args=(proc,), daemon=True).start()
        threading.Thread(target=waiter_thread, args=(proc, label, control), daemon=True).start()
        play_btn.configure(state="normal")
        stop_btn.configure(state="normal")
        refresh_btn.configure(state="normal")
        redraw_playback_card()
        sync_live_controls()
        return proc

    def play_streamlink(channel, quality_label, sl_chain):
        if HEADLESS:
            extra = "--vo=null --ao=null --really-quiet --no-config"
        else:
            extra = f"--no-config --hwdec={hwdec_value()} --cache-secs=2"
        if comp_var.get():
            extra += f" --af={AUDIO_COMPRESSOR_AF}"
        if speed_value() != 1.0:
            extra += f" --speed={speed_value():g}"
        cmd = sl_prefix + [
            "--player", player_path,
            "--player-args", extra,
        ]
        cmd += [
            f"https://twitch.tv/{channel}",
            sl_chain,
        ]
        log("Streamlink + " + player_kind + ": filtrando anuncios y reproduciendo...")
        start_process(cmd, channel)

    def play_streamlink_vod(vod_id, quality_label, sl_chain, start_seconds):
        if HEADLESS:
            extra = "--vo=null --ao=null --really-quiet --no-config"
        else:
            # --osc=no: la barra de mpv no puede buscar en la tuberia de Streamlink;
            # ocultarla evita una barra que no responde (con la casilla de progreso
            # activada el VOD va en modo directo y ahi si se muestra --osc=yes).
            extra = f"--no-config --hwdec={hwdec_value()} --cache-secs=2 --osc=no"
        if comp_var.get():
            extra += f" --af={AUDIO_COMPRESSOR_AF}"
        if speed_value() != 1.0:
            extra += f" --speed={speed_value():g}"
        cmd = sl_prefix + [
            "--player", player_path,
            "--player-args", extra,
        ]
        if start_seconds:
            cmd.append(f"--hls-start-offset={int(start_seconds)}")
        cmd += [
            f"https://www.twitch.tv/videos/{vod_id}",
            sl_chain,
        ]
        log("Streamlink + " + player_kind + ": reproduciendo VOD...")
        start_process(cmd, f"VOD {vod_id}")

    def play_direct(channel, quality_label, target_height, vod_id=None, start_seconds=None, osc=False):
        variants = _fetch_master_variants(channel=channel, vod_id=vod_id)  # puede lanzar excepciones
        chosen = _choose_variant(variants, target_height)
        log(f"Modo directo{' VOD' if vod_id else ''}: {chosen['name']} "
            f"({chosen['width']}x{chosen['height']}, {chosen['fps']:.0f} fps)")
        log("Aviso: en modo directo Twitch puede insertar anuncios en algunos canales.")
        if player_kind != "mpv":
            raise TwitchLiteError("El modo directo necesita mpv. Ejecuta instalar.bat.")
        cmd = [player_path, "--no-config", f"--hwdec={hwdec_value()}", "--cache=yes",
               "--cache-secs=2",
               f"--title=TwitchLite - {('VOD ' + vod_id) if vod_id else channel}",
               "--http-header-fields=Referer: https://player.twitch.tv,Origin: https://player.twitch.tv"]
        cmd += audio_af_args()
        cmd += speed_args()
        if osc:
            cmd.append("--osc=yes")
        if vod_id and start_seconds:
            cmd.append(f"--start={int(start_seconds)}")
        if HEADLESS:
            cmd += ["--vo=null", "--ao=null"]
        cmd.append(chosen["url"])
        start_process(cmd, f"VOD {vod_id}" if vod_id else channel)

    def play_worker(channel, quality_label, sl_chain, target_height):
        try:
            if sl_prefix and player_kind:
                events.put(("status", f"Reproduciendo a {channel}..."))
                play_streamlink(channel, quality_label, sl_chain)
            elif player_kind == "mpv":
                events.put(("status", f"Reproduciendo a {channel} (modo directo)..."))
                play_direct(channel, quality_label, target_height)
            elif player_kind:
                # Hay VLC pero no Streamlink ni mpv: usa Streamlink si existe... no existe.
                raise TwitchLiteError(
                    "Falta Streamlink y mpv. Ejecuta instalar.bat "
                    "(instala ambos) y vuelve a intentarlo.")
            else:
                raise TwitchLiteError(
                    "No se encontro ni mpv ni VLC. Ejecuta instalar.bat.")
        except Exception as e:  # errores de red / offline / etc.
            events.put(("error", str(e)))

    def play_twitch_vod_worker(vod_id, start_seconds, quality_label, sl_chain, target_height):
        try:
            if vodseek_var.get() and player_kind == "mpv":
                # Barra deslizable: solo funciona contra la URL HLS directa (por la
                # tuberia de Streamlink mpv no puede buscar mas alla de lo ya bajado).
                events.put(("status", f"Reproduciendo VOD {vod_id} con barra de progreso..."))
                play_direct(None, quality_label, target_height,
                            vod_id=vod_id, start_seconds=start_seconds, osc=True)
            elif sl_prefix and player_kind:
                events.put(("status", f"Reproduciendo VOD {vod_id}..."))
                play_streamlink_vod(vod_id, quality_label, sl_chain, start_seconds)
            elif player_kind == "mpv":
                events.put(("status", f"Reproduciendo VOD {vod_id} (modo directo)..."))
                play_direct(None, quality_label, target_height,
                            vod_id=vod_id, start_seconds=start_seconds)
            elif player_kind:
                raise TwitchLiteError(
                    "Los VOD necesitan Streamlink o mpv. Ejecuta instalar.bat "
                    "(instala ambos) y vuelve a intentarlo.")
            else:
                raise TwitchLiteError(
                    "No se encontro ni mpv ni VLC. Ejecuta instalar.bat.")
        except Exception as e:  # errores de red / VOD inexistente / etc.
            events.put(("error", str(e)))

    def on_update():
        if getattr(sys, "frozen", False):
            # Edicion portable: auto-actualizacion desde GitHub Releases.
            if state.get("updating"):
                log("Actualización ya en curso (espera a que termine).")
                return
            cfg_now = load_config()
            repo = str(cfg_now.get("github_repo") or GITHUB_REPO_DEFAULT or "").strip()
            if not repo:
                from tkinter import simpledialog
                repo = simpledialog.askstring(
                    "GitHub",
                    "Tu repositorio (formato usuario/repo):",
                    initialvalue="tuusuario/twitchlite", parent=root)
                if not repo:
                    return
                repo = repo.strip()
                cfg_now["github_repo"] = repo
                save_config(cfg_now)
            state["updating"] = True
            set_status("Buscando actualización en GitHub...")
            log(f"Consultando GitHub: {repo} (latest release)")

            def worker_gh():
                try:
                    release = _fetch_github_release(repo)
                    manifest = _portable_manifest_from_release(release)
                    latest = str(manifest.get("version", "0"))
                    if _version_tuple(latest) <= _version_tuple(APP_VERSION):
                        events.put(("status", f"Ya estás en la última versión ({APP_VERSION})."))
                        return
                    zip_name = str(manifest.get("zip", "TwitchLitePortable.zip"))
                    asset = _release_asset(release, zip_name)
                    if not asset:
                        raise TwitchLiteError(f"La release no trae {zip_name}")
                    events.put(("log", f"Nueva versión {latest}: descargando {zip_name}..."))
                    zip_path = APP_DIR / ".update.zip"
                    tmp_path = APP_DIR / ".update.zip.tmp"
                    req = urllib.request.Request(
                        asset.get("browser_download_url", ""),
                        headers={"User-Agent": USER_AGENT})
                    with urllib.request.urlopen(req, timeout=120) as r, open(tmp_path, "wb") as f:
                        total = int(r.headers.get("Content-Length") or 0)
                        done = 0
                        last_pct = -1
                        while True:
                            chunk = r.read(256 * 1024)
                            if not chunk:
                                break
                            f.write(chunk)
                            done += len(chunk)
                            if total:
                                pct = done * 100 // total
                                if pct >= last_pct + 10:
                                    last_pct = pct
                                    events.put(("status", f"Descargando actualización... {pct}%"))
                    expected = str(manifest.get("zipSha256") or manifest.get("sha256") or "").lower()
                    if expected and _sha256_file(tmp_path).lower() != expected:
                        tmp_path.unlink(missing_ok=True)
                        raise TwitchLiteError("El hash del ZIP no coincide. Abortado por seguridad.")
                    os.replace(tmp_path, zip_path)
                    helper = write_update_helper(APP_DIR)
                    flags = getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(
                        subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    subprocess.Popen(
                        ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass",
                         "-File", str(helper),
                         "-ParentPid", str(os.getpid()),
                         "-Zip", str(zip_path), "-Target", str(APP_DIR)],
                        creationflags=flags, close_fds=True)
                    events.put(("log", "Descarga verificada. La app se va a cerrar, aplicar la actualización y reabrir sola."))
                    events.put(("restart_for_update", latest))
                except Exception as e:
                    events.put(("error", f"No se pudo actualizar desde GitHub: {e}"))
                finally:
                    events.put(("update_idle", None))

            threading.Thread(target=worker_gh, daemon=True).start()
            return
        if state.get("updating"):
            log("Actualización ya en curso (espera a que termine).")
            return
        state["updating"] = True
        url = load_config().get("update_url", UPDATE_URL_DEFAULT)
        set_status("Buscando actualización...")
        log(f"Buscando actualización en {url}")

        def worker():
            try:
                new_version = download_and_apply_update(
                    url, APP_DIR / "TwitchLite.pyw",
                    log=lambda m: events.put(("log", m)),
                    status=lambda m: events.put(("status", m)),
                )
                if new_version:
                    events.put(("updated", new_version))
                else:
                    events.put(("status", "Ya estás en la última versión."))
            except Exception as e:
                events.put(("error",
                            f"No se pudo actualizar: {e}\n"
                            "¿Está corriendo 2_servir_actualizaciones.bat en la PC?"))
            finally:
                events.put(("update_idle", None))

        threading.Thread(target=worker, daemon=True).start()

    def _fill_twitch_user(access):
        v = twitch_validate_token(access)
        if v.get("user_id"):
            cfg["twitch_user_id"] = v["user_id"]
        if v.get("login"):
            cfg["twitch_login"] = v["login"]
        return v

    def ensure_twitch_token():
        access = cfg.get("twitch_access_token") or ""
        try:
            exp = float(cfg.get("twitch_expires_at") or 0)
        except Exception:
            exp = 0
        refresh = cfg.get("twitch_refresh_token") or ""
        if access and exp > time.time() + 60:
            if not cfg.get("twitch_user_id"):
                try:
                    _fill_twitch_user(access)
                    save_config(cfg)
                except Exception:
                    pass
            return access
        if refresh:
            try:
                tok = twitch_refresh_token(refresh, cfg.get("twitch_client_id") or CLIENT_ID, cfg.get("twitch_client_secret") or "")
                cfg["twitch_access_token"] = tok.get("access_token", access)
                if tok.get("refresh_token"):
                    cfg["twitch_refresh_token"] = tok["refresh_token"]
                cfg["twitch_expires_at"] = time.time() + int(tok.get("expires_in") or 0)
                if not cfg.get("twitch_user_id"):
                    try:
                        _fill_twitch_user(cfg["twitch_access_token"])
                    except Exception:
                        pass
                save_config(cfg)
                return cfg["twitch_access_token"]
            except Exception:
                return access
        return access

    def update_twitch_button():
        login = cfg.get("twitch_login") or ""
        if login:
            btn_twitch_connect.configure(text=f"Twitch: {login} (clic: desconectar)")
            btn_follows.configure(state="normal")
        else:
            btn_twitch_connect.configure(text="Conectar Twitch")
            btn_follows.configure(state="disabled")

    def on_twitch_connect():
        if cfg.get("twitch_login"):
            if messagebox.askyesno("TwitchLite", "Desconectar Twitch? Tu chat y seguidos dejan de estar disponibles."):
                for k in ("twitch_access_token", "twitch_refresh_token",
                          "twitch_expires_at", "twitch_user_id", "twitch_login"):
                    cfg.pop(k, None)
                save_config(cfg)
                close_chat()
                chat_var.set(False)
                update_twitch_button()
                log("Twitch desconectado.")
            return
        if state.get("twitch_login_running"):
            set_status("Ya hay un login de Twitch en curso: revisa el navegador.")
            return
        client_id = cfg.get("twitch_client_id", "")
        client_secret = cfg.get("twitch_client_secret", "")
        if not client_id or not client_secret:
            from tkinter import simpledialog
            client_id = simpledialog.askstring(
                "TwitchLite",
                "Client-ID de tu app de Twitch (dev.twitch.tv/console)\n"
                "Redirect URI a registrar: " + TWITCH_REDIRECT_URI,
                parent=root)
            if not client_id:
                return
            client_secret = simpledialog.askstring(
                "TwitchLite", "Client Secret de tu app de Twitch:", show="*", parent=root)
            if not client_secret:
                return
            cfg["twitch_client_id"] = client_id.strip()
            cfg["twitch_client_secret"] = client_secret.strip()
            save_config(cfg)
            client_id = cfg["twitch_client_id"]
            client_secret = cfg["twitch_client_secret"]
        state["twitch_login_running"] = True
        set_status("Esperando autorización de Twitch en el navegador...")

        def worker():
            try:
                import secrets as _secrets
                from http.server import BaseHTTPRequestHandler, HTTPServer
                stateval = _secrets.token_urlsafe(16)
                auth_url = ("https://id.twitch.tv/oauth2/authorize?response_type=code"
                            f"&client_id={urllib.parse.quote(client_id)}"
                            f"&redirect_uri={urllib.parse.quote(TWITCH_REDIRECT_URI, safe='')}"
                            f"&scope={urllib.parse.quote(TWITCH_SCOPES, safe='')}"
                            f"&state={urllib.parse.quote(stateval)}&force_verify=true")
                result = {}

                class Handler(BaseHTTPRequestHandler):
                    def log_message(self, *args):
                        pass

                    def do_GET(self):
                        qs = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                        result.update({k: v[0] for k, v in qs.items()})
                        body = ("<html><body style='font-family:sans-serif;background:#171c2d;"
                                "color:#f0f1ff;text-align:center;padding-top:15vh'>"
                                "<h1>Listo</h1><p>Volvé a TwitchLite.</p></body></html>").encode("utf-8")
                        self.send_response(200)
                        self.send_header("Content-Type", "text/html; charset=utf-8")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        self.wfile.write(body)

                events.put(("twitch_code",
                            ("Autorizá TwitchLite en el navegador que se abrió (si no se abrió, entrá a la URL del Registro).",
                             auth_url)))
                server = HTTPServer(("127.0.0.1", 17533), Handler)
                server.timeout = 1
                deadline = time.time() + 300
                while time.time() < deadline and "code" not in result and "error" not in result:
                    server.handle_request()
                try:
                    server.server_close()
                except Exception:
                    pass
                if result.get("state") and result["state"] != stateval:
                    raise TwitchLiteError("state no coincide (posible suplantación)")
                if result.get("error"):
                    _desc = result.get("error_description") or result["error"]
                    raise TwitchLiteError(
                        f"{_desc} (registrá exactamente {TWITCH_REDIRECT_URI} "
                        "en los OAuth Redirect URLs de tu app de Twitch)")
                code = result.get("code")
                if not code:
                    raise TwitchLiteError("Tiempo de espera agotado (5 min)")
                tok = _twitch_post_form("https://id.twitch.tv/oauth2/token", {
                    "client_id": client_id, "client_secret": client_secret,
                    "grant_type": "authorization_code", "code": code,
                    "redirect_uri": TWITCH_REDIRECT_URI})
                cfg["twitch_access_token"] = tok.get("access_token", "")
                if tok.get("refresh_token"):
                    cfg["twitch_refresh_token"] = tok["refresh_token"]
                cfg["twitch_expires_at"] = time.time() + int(tok.get("expires_in") or 0)
                try:
                    _fill_twitch_user(cfg["twitch_access_token"])
                except Exception:
                    pass
                save_config(cfg)
                events.put(("twitch_logged", cfg.get("twitch_login") or "conectado"))
            except Exception as e:
                events.put(("log", f"Login de Twitch: {e}"))
                events.put(("status", "Error en el login de Twitch (ver Registro)."))
            finally:
                events.put(("twitch_login_idle", None))

        threading.Thread(target=worker, daemon=True).start()

    def load_followed():
        if not cfg.get("twitch_access_token") and not cfg.get("twitch_refresh_token"):
            set_status("Conectá Twitch primero (botón Conectar Twitch).")
            return
        set_status("Cargando tus seguidos en vivo...")

        def worker():
            try:
                access = ensure_twitch_token()
                if not access:
                    events.put(("status", "Tu sesión de Twitch venció: conectá de nuevo."))
                    return
                uid = cfg.get("twitch_user_id") or ""
                if not uid:
                    _fill_twitch_user(access)
                    uid = cfg.get("twitch_user_id") or ""
                data = twitch_helix(f"streams/followed?user_id={uid}&first=100", access,
                                   client_id=cfg.get("twitch_client_id") or CLIENT_ID)
                events.put(("follows", data if isinstance(data, list) else []))
            except Exception as e:
                events.put(("status", f"Error cargando seguidos: {e}"))
                events.put(("log", f"Seguidos: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def overlay_view(include_hidden=False):
        gui = overlay_holder.get("gui")
        if gui and gui.body is not None and (include_hidden or gui.shown):
            return gui.body, gui.image_refs, 30, 160, True
        return None

    def regular_view():
        txt=state.get("chat_text")
        if txt is not None:
            return txt,state.setdefault("chat_refs",{}),300,500,False
        return None

    def embed(txt,index,spec,alt,refs,image_limit):
        img=image_cache.get(spec)
        if img is None or len(refs)>=image_limit:
            txt.insert(index,alt)
            return
        image_cache.move_to_end(spec)
        name=txt.image_create(index,image=img)
        refs[name]=img

    def _paint_chat(view,parts):
        if view is None or not parts:
            return
        txt,refs,line_limit,image_limit,overlay=view
        try:
            follow=txt.yview()[1]>=0.99
            txt.configure(state="normal")
            incoming=sum(val.count("\n") for kind,val,tag in parts if kind=="text")
            present=int(txt.index("end-1c").split(".")[0])
            excess=min(present-1,max(0,present+incoming-line_limit))
            if excess:
                txt.delete("1.0",f"{excess+1}.0")
                live=set(txt.image_names())
                for name in tuple(refs):
                    if name not in live:
                        refs.pop(name,None)
            for kind,val,tag in parts:
                if kind=="img":
                    embed(txt,"end",val,tag,refs,image_limit)
                elif kind=="user":
                    normal,native,username=tag
                    marker=overlay_holder["gui"].user_tag(username,native) if overlay else normal
                    if marker:
                        txt.insert("end",val,marker)
                    else:
                        txt.insert("end",val)
                elif tag and (not overlay or tag.startswith("waiting_")):
                    txt.insert("end",val,tag)
                else:
                    txt.insert("end",val)
            lines=int(txt.index("end-1c").split(".")[0])
            if lines>line_limit:
                txt.delete("1.0",f"{lines-line_limit}.0")
                live=set(txt.image_names())
                for name in tuple(refs):
                    if name not in live:
                        refs.pop(name,None)
            if follow:
                txt.see("end")
        except tk.TclError:
            pass
        finally:
            if txt.winfo_exists():
                txt.configure(state="disabled")

    def _chat_append(parts):
        if chat_var.get():
            _paint_chat(regular_view(),parts)
        if state.get("chat_channel")==overlay_target()[1]:
            _paint_chat(overlay_view(),parts)

    def _chat_system(text):
        chat_batch.append(("text",text+"\n","sys"))

    def request_room_catalogs(serial,room):
        if serial!=state.get("chat_generation") or not str(room or "").isdigit():
            return
        state["chat_broadcaster_id"]=str(room)
        if providers:
            for name in ("7tv","bttv"):
                providers.add(serial,name,"room",room)

    def resolve_emote(serial,spec,data):
        nonlocal image_pixels
        image_futures.pop((serial,spec),None)
        if serial!=state.get("chat_generation"):
            return
        state["emote_inflight"].discard(spec)
        tag=state["emote_placeholders"].pop(spec,None)
        cached=False
        if data:
            try:
                img=tk.PhotoImage(data=data)
                if spec in image_cache:
                    prev=image_cache[spec]
                    image_pixels-=prev.width()*prev.height()
                image_cache[spec]=img
                image_cache.move_to_end(spec)
                image_pixels+=img.width()*img.height()
                while len(image_cache)>160 or image_pixels>256000:
                    _,old=image_cache.popitem(last=False)
                    image_pixels-=old.width()*old.height()
                cached=True
            except tk.TclError:
                pass
        if not cached:
            failed=state["emote_failed"]
            if len(failed)>=300:
                failed.pop()
            failed.add(spec)
        if not tag:
            return
        for view in (regular_view(),overlay_view(include_hidden=True)):
            if view is None:
                continue
            txt,refs,_,image_limit,_=view
            try:
                if cached:
                    ranges=list(txt.tag_ranges(tag))
                    follow=txt.yview()[1]>=0.99
                    txt.configure(state="normal")
                    for i in range(len(ranges)-2,-1,-2):
                        a,b=ranges[i:i+2]
                        if i < len(ranges)-48 or not txt.bbox(a) or len(refs)>=image_limit:
                            continue
                        alt=txt.get(a,b)
                        txt.delete(a,b)
                        embed(txt,a,spec,alt,refs,image_limit)
                    if follow:
                        txt.see("end")
            except tk.TclError:
                pass
            finally:
                if txt.winfo_exists():
                    txt.tag_delete(tag)
                    txt.configure(state="disabled")

    def render_chat_msg(payload):
        nonlocal emote_executor
        user = payload.get("user") or "?"
        native_color=payload.get("color") or ""
        color=native_color
        if not re.fullmatch(r"#[0-9a-fA-F]{6}", color or ""):
            color = "#a6b0ca"
        txt = state.get("chat_text")
        if not txt:
            return
        tagname = "u_" + re.sub(r"[^A-Za-z0-9]", "_", user)
        if tagname not in state["chat_tags"] and len(state["chat_tags"]) >= 256:
            tagname = ""
        if tagname and tagname not in state["chat_tags"]:
            try:
                txt.tag_configure(tagname, foreground=color)
                state["chat_tags"].add(tagname)
            except Exception:
                tagname = ""
        parts = [("user",f"{user}: ",(tagname,native_color,user))]
        emote_map = state.get("emote_map") or {}

        def add_emote(spec,label):
            nonlocal emote_executor
            if spec in image_cache:
                parts.append(("img",spec,label))
                return
            failed=state["emote_failed"]
            inflight=state["emote_inflight"]
            pending=state["emote_placeholders"]
            if spec not in failed and spec not in inflight and len(image_futures)<16:
                inflight.add(spec)
                state["emote_index"]+=1
                pending[spec]="waiting_"+str(state["emote_index"])
                serial=state["chat_generation"]
                if emote_executor is None:
                    emote_executor=ThreadPoolExecutor(max_workers=2,thread_name_prefix="emote")
                def fetch_img():
                    data=fast_emote_image(spec)
                    events.put(("emote_img",(serial,spec,data)))
                image_futures[(serial,spec)]=emote_executor.submit(fetch_img)
            parts.append(("text",label,pending.get(spec,"")))

        def add_text_segment(seg):
            # One widget call for contiguous text, and exact token matching for emotes.
            pos=0
            for lo,hi,spec in token_spans(seg,emote_map):
                if lo>pos:
                    parts.append(("text",seg[pos:lo],""))
                add_emote(spec,seg[lo:hi])
                pos=hi
            if pos<len(seg):
                parts.append(("text",seg[pos:],""))

        text = payload.get("text") or ""
        if text.startswith("\x01ACTION "):
            text=text[8:].removesuffix("\x01")
        ranges = []
        for pair in (payload.get("emotes") or "").split("/"):
            if not pair:
                continue
            eid, _, poss = pair.partition(":")
            for one in poss.split(","):
                if "-" in one:
                    a_s, _, b_s = one.partition("-")
                    try:
                        ranges.append((int(a_s), int(b_s) + 1, eid))
                    except Exception:
                        pass
        ranges.sort()
        if ranges:
            pos = 0
            for a, b, eid in ranges:
                if a < pos or a >= len(text) or b <= a:
                    continue
                b = min(b, len(text))
                if a > pos:
                    add_text_segment(text[pos:a])
                label = text[a:b]
                add_emote(("twitch",eid),label)
                pos = b
            if pos < len(text):
                add_text_segment(text[pos:])
        else:
            add_text_segment(text)
        parts.append(("text", "\n", ""))
        chat_batch.extend(parts)
        badges = payload.get("badges") or ""
        login = (payload.get("login") or user).lower()
        if login and login == (cfg.get("twitch_login") or "").lower() \
                and ("moderator" in badges or "broadcaster" in badges) \
                and not state.get("chat_is_mod"):
            state["chat_is_mod"] = True
            _chat_system("* Sos moderador en este canal: /ban y /timeout disponibles.")

    def close_chat():
        nonlocal chat_serial
        chat_serial += 1
        state["chat_generation"]=chat_serial
        if providers:
            providers.reset(chat_serial)
        chat_batch.clear()
        for key,future in tuple(image_futures.items()):
            if future.cancel():
                image_futures.pop(key,None)
        state["chat_refs"]={}
        state["chat_on"] = False
        sock = state.get("chat_sock")
        state["chat_sock"] = None
        if sock:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except Exception:
                pass
            try:
                sock.close()
            except Exception:
                pass
        win = state.get("chat_win")
        state["chat_win"] = None
        state["chat_text"] = None
        state["chat_entry"] = None
        state["chat_channel"] = None
        state["chat_is_mod"] = False
        state["chat_broadcaster_id"] = None
        if win:
            try:
                win.destroy()
            except Exception:
                pass

    def open_chat(channel=None, show_window=True):
        nonlocal providers,chat_serial
        channel = (channel or state.get("channel")
                   or normalize_channel(channel_var.get()) or "").lower()
        if not channel:
            set_status("Escribí un canal de Twitch para abrir su chat.")
            chat_var.set(False)
            return
        if state.get("chat_on") and state.get("chat_channel") == channel and state.get("chat_win"):
            try:
                if show_window:
                    state["chat_win"].deiconify()
                    state["chat_win"].lift()
            except Exception:
                pass
            return
        if state.get("chat_on"):
            close_chat()
        win = tk.Toplevel(root)
        if not show_window:
            win.withdraw()
        win.title(f"Chat - {channel}")
        win.geometry("440x540")
        win.configure(bg="#171c2d")
        txt = tk.Text(win, bg="#20273b", fg="#f0f1ff", insertbackground="#f0f1ff",
                      relief="flat", font=("Consolas", 10), state="disabled", wrap="word")
        txt.pack(fill="both", expand=True, padx=8, pady=(8, 4))
        txt.tag_configure("sys", foreground="#a6b0ca")
        row = tk.Frame(win, bg="#171c2d")
        row.pack(fill="x", padx=8, pady=(0, 8))
        entry = tk.Entry(row, bg="#20273b", fg="#f0f1ff", insertbackground="#f0f1ff",
                         relief="flat", font=("Segoe UI", 11))
        entry.pack(side="left", fill="x", expand=True)
        tk.Button(row, text="Enviar", fg="white", bg="#bea9f8", activebackground="#ad94f1",
                  activeforeground="white", relief="flat", font=("Segoe UI", 9, "bold"),
                  padx=12, pady=4, cursor="hand2", command=send_chat_msg).pack(side="left", padx=(8, 0))
        state["chat_on"] = True
        state["chat_win"] = win
        state["chat_text"] = txt
        state["chat_entry"] = entry
        state["chat_channel"] = channel
        state["chat_is_mod"] = False
        state["chat_broadcaster_id"] = None
        state["chat_tags"] = set()
        chat_serial += 1
        serial=chat_serial
        state.update(chat_generation=serial,emote_map={},emote_parts={},emote_inflight=set(),
                     emote_failed=set(),emote_placeholders={},chat_refs={},emote_index=0)
        if providers is None:
            providers=Discovery(events.put)
        providers.reset(serial)
        providers.add(serial,"ffz","room",channel)
        for name in ("7tv","ffz","bttv"):
            providers.add(serial,name,"global")
        def hide_or_close_chat():
            chat_var.set(False)
            if overlay_var.get() and (state.get("current") or {}).get("kind") == "twitch":
                overlay_holder["owns_chat"] = True
                win.withdraw()
            else:
                close_chat()
        win.protocol("WM_DELETE_WINDOW", hide_or_close_chat)
        entry.bind("<Return>", lambda _e: send_chat_msg())
        _chat_system(f"* Conectando al chat de #{channel}...")

        def worker():
            def send_ui(kind,payload):
                if state.get("chat_generation")==serial:
                    events.put((kind,payload))
            access = ""
            try:
                access = ensure_twitch_token() or ""
            except Exception:
                access = ""
            login = cfg.get("twitch_login") or ""
            sock = None
            try:
                ctx = ssl.create_default_context()
                raw = socket.create_connection((TWITCH_IRC_HOST, TWITCH_IRC_PORT), timeout=15)
                sock = ctx.wrap_socket(raw, server_hostname=TWITCH_IRC_HOST)
                sock.settimeout(None)
                if state.get("chat_generation")!=serial:
                    return
                state["chat_sock"] = sock

                def sendline(s):
                    sock.sendall((s + "\r\n").encode("utf-8"))

                sendline(f"PASS oauth:{access}" if access else "PASS SCHMOOPIIE")
                nick = login or f"justinfan{random.randint(10000, 99999)}"
                sendline(f"NICK {nick}")
                sendline("CAP REQ :twitch.tv/tags")
                sendline("CAP REQ :twitch.tv/commands")
                if access:
                    sendline("CAP REQ :twitch.tv/membership")
                sendline(f"JOIN #{channel}")
                send_ui("chat_system",
                            f"* Chat conectado a #{channel}"
                            + (f" como {login}" if login else " (anónimo, solo lectura)"))
                f = sock.makefile("r", encoding="utf-8", errors="replace")
                reported_room=False
                while state.get("chat_on") and state.get("chat_generation")==serial:
                    line = f.readline()
                    if not line:
                        break
                    msg = _parse_irc_line(line)
                    cmd = msg["command"]
                    tags = msg["tags"]
                    if not reported_room and cmd in ("ROOMSTATE","PRIVMSG"):
                        room=tags.get("room-id","")
                        if room.isdigit():
                            events.put(("chat_room",(serial,room)))
                            reported_room=True
                    if cmd == "PING":
                        sendline("PONG :tmi.twitch.tv")
                    elif cmd == "PRIVMSG":
                        events.put(("chat_msg", {
                            "channel": channel, "generation": serial,
                            "arrived": time.perf_counter(),
                            "user": tags.get("display-name") or msg["user"],
                            "login": msg["user"], "color": tags.get("color", ""),
                            "text": msg["text"], "badges": tags.get("badges", ""),
                            "emotes": tags.get("emotes", "")}))
                    elif cmd == "CLEARCHAT":
                        who = tags.get("target-user") or "?"
                        dur = tags.get("ban-duration")
                        send_ui("chat_system",
                                    f"* {who} {'timeout ' + dur + 's' if dur else 'baneado'} en este canal")
                    elif cmd == "USERSTATE":
                        badges = tags.get("badges", "")
                        if tags.get("mod") == "1" or "moderator" in badges or "broadcaster" in badges:
                            send_ui("chat_userstate", True)
                    elif cmd == "NOTICE" and msg["text"]:
                        send_ui("chat_system", f"* {msg['text']}")
            except Exception as e:
                if state.get("chat_on"):
                    send_ui("chat_system", f"* Chat: error de conexión ({e})")
            finally:
                try:
                    if sock:
                        sock.close()
                except Exception:
                    pass
                events.put(("chat_closed", serial))

        threading.Thread(target=worker, daemon=True).start()

    def toggle_chat():
        if chat_var.get():
            overlay_holder["owns_chat"] = False
            open_chat()
        elif overlay_var.get() and overlay_target()[1] and state.get("chat_win"):
            overlay_holder["owns_chat"] = True
            state["chat_win"].withdraw()
        else:
            close_chat()

    def _do_ban_worker(channel, target, seconds):
        try:
            access = ensure_twitch_token()
            if not access:
                events.put(("chat_system", "* Sin login de Twitch: no puedo banear."))
                return
            broadcaster_id = state.get("chat_broadcaster_id") \
                or twitch_user_id_by_login(channel, access,
                                           client_id=cfg.get("twitch_client_id") or CLIENT_ID)
            moderator_id = cfg.get("twitch_user_id") or ""
            if not moderator_id:
                _fill_twitch_user(access)
                moderator_id = cfg.get("twitch_user_id") or ""
            target_id = twitch_user_id_by_login(target, access,
                                                client_id=cfg.get("twitch_client_id") or CLIENT_ID)
            if not broadcaster_id or not moderator_id or not target_id:
                events.put(("chat_system", f"* No encontré al usuario {target} o al canal."))
                return
            data = {"user_id": target_id}
            if seconds:
                data["duration"] = int(seconds)
            twitch_helix(f"moderation/bans?broadcaster_id={broadcaster_id}&moderator_id={moderator_id}",
                         access, method="POST", body={"data": data},
                         client_id=cfg.get("twitch_client_id") or CLIENT_ID)
            events.put(("chat_system",
                        f"* {'Timeout ' + str(seconds) + 's' if seconds else 'Ban'} aplicado a {target}"))
        except Exception as e:
            events.put(("chat_system", f"* Error al banear: {e}"))

    def send_chat_msg():
        entry = state.get("chat_entry")
        if not entry:
            return
        try:
            text = entry.get().strip()
        except Exception:
            return
        if not text:
            return
        channel = state.get("chat_channel") or ""
        low = text.lower()
        if low.startswith("/ban ") or low.startswith("/timeout "):
            parts = text.split()
            cmd = parts[0].lower()
            if len(parts) < 2:
                _chat_system("* Uso: /ban usuario  |  /timeout usuario segundos")
                return
            target = parts[1].lstrip("@")
            seconds = None
            if cmd == "/timeout":
                seconds = 600
                if len(parts) > 2 and parts[2].isdigit():
                    seconds = int(parts[2])
            entry.delete(0, "end")
            if not state.get("chat_is_mod"):
                _chat_system("* No tenés badge de moderador en este canal: el comando no va a funcionar.")
                return
            threading.Thread(target=_do_ban_worker,
                             args=(channel, target, seconds), daemon=True).start()
            return
        entry.delete(0, "end")
        sock = state.get("chat_sock")
        if not sock or not state.get("chat_on"):
            _chat_system("* Chat no conectado todavía.")
            return
        try:
            sock.sendall(f"PRIVMSG #{channel} :{text}\r\n".encode("utf-8"))
        except Exception as e:
            _chat_system(f"* Error enviando: {e}")

    def set_mode(m):
        if mode_var.get() != m:
            # No exponer resultados de la consulta anterior en el contexto nuevo.
            state["yt_gen"] += 1
            invalidate_thumbnails()
            for iid in yt_list.get_children():
                yt_list.delete(iid)
            state["thumb_cache"].clear()
            yt_list_frame.pack_forget()
        mode_var.set(m)
        is_yt = m == "youtube"
        redraw_playback_card()
        if is_yt:
            btn_vodseek_check.pack_forget()
            btn_open_twitch.pack_forget()
        else:
            btn_vodseek_check.pack(side="left", padx=(12, 0))
            if advanced_var.get():
                btn_open_twitch.pack(side="right")
        sync_live_controls()

    def sync_live_controls():
        kind, target = classify_media_input(entry_for_playback())
        cur = state.get("current") or {}
        active_twitch = state["playing"] and cur.get("kind") == "twitch"
        pending_live = not state["playing"] and kind=="twitch" and not target.startswith("https://")
        live_context=active_twitch or pending_live
        can_overlay=live_context and player_kind=="mpv"
        overlay_quick.state(["!disabled"] if can_overlay or overlay_var.get() else ["disabled"])
        full_check=overlay_holder.get("full_check")
        if full_check is not None and full_check.winfo_exists():
            full_check.state(["!disabled"] if live_context else ["disabled"])

    def update_source_badge(*_):
        kind, _canonical = classify_media_input(entry_for_playback())
        label = {"twitch": "Twitch", "youtube": "YouTube", "query": "Texto de búsqueda",
                 "invalid": "Enlace no admitido", "unsupported": "Enlace no admitido"}
        paint_source_badge(label.get(kind, "Detección automática").upper())
        channel_box.configure(style="Ghost.Compact.TCombobox" if channel_var.get() == placeholder
                              else "Compact.TCombobox")
        sync_live_controls()

    def search_from_single_field():
        text = entry_for_playback().strip()
        if not text:
            channel_box.focus_set()
            set_status("Escribe el título, artista o canal que quieres buscar en YouTube.")
            return
        kind, val = classify_media_input(text)
        if kind == "youtube":
            on_play()
        elif kind in ("query", "twitch") and val and not val.startswith("https://"):
            set_mode("youtube")
            search_youtube(text)
        else:
            set_status("Para buscar en YouTube, escribe palabras en lugar de este enlace.")

    def update_yt_button():
        if cfg.get("youtube_refresh_token"):
            title = cfg.get("youtube_channel_title") or "conectado"
            btn_yt_connect.configure(text=f"YouTube: {title} (clic: desconectar)")
        else:
            btn_yt_connect.configure(text="Conectar YouTube")

    def on_yt_connect():
        if cfg.get("youtube_refresh_token"):
            if messagebox.askyesno("YouTube", "Desconectar YouTube? El Client-ID/Secret quedan guardados."):
                for k in ("youtube_access_token", "youtube_refresh_token",
                          "youtube_expires_at", "youtube_channel_title"):
                    cfg.pop(k, None)
                save_config(cfg)
                state["yt_results"] = []
                for _iid in yt_list.get_children():
                    yt_list.delete(_iid)
                state["thumb_cache"] = {}
                state["yt_iids"] = {}
                update_yt_button()
                log("YouTube desconectado.")
            return
        from tkinter import simpledialog
        client_id = cfg.get("youtube_client_id", "")
        client_secret = cfg.get("youtube_client_secret", "")
        if not client_id or not client_secret:
            client_id = simpledialog.askstring(
                "YouTube", "Client-ID de TV (tu proyecto de Google Cloud):", parent=root)
            if not client_id:
                return
            client_secret = simpledialog.askstring(
                "YouTube", "Client Secret:", show="*", parent=root)
            if not client_secret:
                return
            cfg["youtube_client_id"] = client_id.strip()
            cfg["youtube_client_secret"] = client_secret.strip()
            save_config(cfg)
            client_id = cfg["youtube_client_id"]
            client_secret = cfg["youtube_client_secret"]
        if state.get("yt_login_running"):
            set_status("Ya hay un pedido de código en curso: espera a que aparezca en el Registro.")
            log("Login de YouTube ya en curso (ignorando clic extra).")
            return
        state["yt_login_running"] = True
        set_status("Pidiendo código de Google para YouTube...")
        log("Esperando login de Google (Device Code)...")

        def worker():
            try:
                dc = None
                for attempt in range(3):
                    try:
                        dc = google_request_device_code(client_id)
                        break
                    except TwitchLiteError as e:
                        _m = str(e).lower()
                        if attempt < 2 and ("429" in _m or "slow_down" in _m or "rate" in _m):
                            espera = 20 * (attempt + 1)
                            events.put(("log", f"Google limitó el pedido de código (intento {attempt + 1}). Espero {espera}s y reintento solo..."))
                            events.put(("status", "Google limitando pedidos de código: espero y reintento solo..."))
                            time.sleep(espera)
                            continue
                        raise
                if dc is None:
                    raise TwitchLiteError("Google no devolvió un código (límite de pedidos)")
                events.put(("log", f"Código YouTube: {dc.get('user_code')} en {dc.get('verification_url')}"))
                events.put(("status", f"Ingresa el código {dc.get('user_code')} en YouTube"))
                webbrowser.open(dc.get("verification_url", "https://www.google.com/device"))
                deadline = time.time() + int(dc.get("expires_in", 1800))
                interval = int(dc.get("interval", 5) or 5)
                while time.time() < deadline:
                    time.sleep(max(1, interval))
                    try:
                        pair = google_poll_token(client_id, client_secret, dc["device_code"])
                    except TwitchLiteError as e:
                        if "slow_down" in str(e).lower():
                            interval += 5
                            continue
                        raise
                    if pair:
                        cfg["youtube_access_token"] = pair.get("access_token", "")
                        if pair.get("refresh_token"):
                            cfg["youtube_refresh_token"] = pair["refresh_token"]
                        cfg["youtube_expires_at"] = time.time() + int(pair.get("expires_in", 3600))
                        save_config(cfg)
                        title = ""
                        try:
                            title = yt_my_channel_title(cfg)
                        except Exception:
                            pass
                        if title:
                            cfg["youtube_channel_title"] = title
                            save_config(cfg)
                        events.put(("yt_logged", title))
                        return
                events.put(("error", "El código de Google venció. Tocá Conectar YouTube de nuevo."))
            except Exception as e:
                events.put(("error", f"YouTube login: {e}"))
            finally:
                events.put(("yt_login_idle", None))

        threading.Thread(target=worker, daemon=True).start()

    def load_yt_subscriptions():
        if not cfg.get("youtube_refresh_token"):
            set_status("Conecta YouTube primero (boton Conectar YouTube).")
            log("Sin conexion de YouTube: usa Conectar YouTube.")
            return
        invalidate_thumbnails()
        state["yt_gen"] += 1
        gen = state["yt_gen"]
        set_status("Cargando tus suscripciones de YouTube...")

        def worker():
            try:
                results = yt_subscriptions_feed(cfg, log=lambda m: events.put(("log", m)))
                events.put(("yt_results", (results, f"Suscripciones: {len(results)} videos recientes", gen)))
            except Exception as e:
                events.put(("error", f"YouTube suscripciones: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def invalidate_thumbnails():
        with thumbnail_lock:
            thumbnail_state["revision"] += 1
            thumbnail_state["pending"] = None

    def request_thumbnails(results):
        if not thumb_var.get():
            invalidate_thumbnails()
            return
        items = [(r["id"], r["thumb"]) for r in results[:24]
                 if r.get("id") and r.get("thumb")]
        with thumbnail_lock:
            thumbnail_state["revision"] += 1
            rev = thumbnail_state["revision"]
            thumbnail_state["pending"] = (rev, items)
            if thumbnail_state["thread"] is not None:
                return

            def worker():
                while True:
                    with thumbnail_lock:
                        job = thumbnail_state["pending"]
                        thumbnail_state["pending"] = None
                        if job is None:
                            thumbnail_state["thread"] = None
                            return
                    current_rev, targets = job
                    for vid, url in targets:
                        with thumbnail_lock:
                            if current_rev != thumbnail_state["revision"]:
                                break
                        try:
                            req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
                            with urllib.request.urlopen(req, timeout=6) as response:
                                raw = response.read(1024 * 1024 + 1)
                            if len(raw) <= 1024 * 1024:
                                events.put(("thumb", (current_rev, vid, thumbnail_png(raw))))
                        except Exception:
                            continue

            t = threading.Thread(target=worker, name="thumbnail", daemon=True)
            thumbnail_state["thread"] = t
            t.start()

    def toggle_thumbnails():
        cfg["youtube_thumbnails"] = bool(thumb_var.get())
        save_config(cfg)
        if thumb_var.get() and mode_var.get() == "youtube":
            request_thumbnails(state["yt_results"])
        else:
            invalidate_thumbnails()
            for iid in yt_list.get_children():
                yt_list.item(iid, image="")
            state["thumb_cache"].clear()

    thumb_toggle.configure(command=toggle_thumbnails)

    def load_yt_suggestions():
        invalidate_thumbnails()
        state["yt_gen"] += 1
        gen = state["yt_gen"]
        set_status("Cargando sugerencias de YouTube...")

        def worker():
            try:
                results = yt_home_suggestions(cfg)
                if not results:
                    events.put(("status", "Sin sugerencias: conecta YouTube (con el permiso nuevo) y reintenta."))
                    events.put(("log", "Sugerencias vacias (sin sesion valida o token de solo lectura)."))
                    return
                events.put(("yt_results", (results, f"Sugerencias para ti: {len(results)} videos", gen)))
            except Exception as e:
                events.put(("status", f"Sugerencias: {e}"))
                events.put(("log", f"Sugerencias error: {e} (si dice insufficient scopes, desconecta y volve a conectar YouTube para el permiso completo)"))

        threading.Thread(target=worker, daemon=True).start()

    def search_youtube(query):
        invalidate_thumbnails()
        state["yt_gen"] += 1
        gen = state["yt_gen"]
        set_status(f"Buscando en YouTube: {query}...")

        def worker():
            try:
                results = yt_search(query)
                events.put(("yt_results", (results, f"{len(results)} resultados - doble clic para reproducir", gen)))
            except Exception as e:
                events.put(("error", f"YouTube busqueda: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def play_youtube_id(video_id, queue=None, start_seconds=None):
        if state["playing"]:
            request_switch({"kind":"yt","id":video_id,"start":start_seconds,"quality":quality_var.get(),
                            "url":f"https://www.youtube.com/watch?v={video_id}"})
            return
        if player_kind != "mpv":
            messagebox.showerror("TwitchLite", "YouTube en PC necesita mpv. Ejecuta instalar.bat.")
            return
        state["starting"]=True
        state["yt_queue"] = list(queue or [])
        state["current"] = {"kind": "yt", "id": video_id,
                            "queue": list(queue or []), "start": start_seconds}
        quality_label = quality_var.get()
        set_status("Resolviendo video de YouTube...")
        log(f"--- YouTube {video_id} · {quality_label}{speed_suffix()} ---")
        if start_seconds:
            log(f"Marca de tiempo del enlace: empieza en {_fmt_ts(start_seconds)}.")

        def worker():
            try:
                # mpv resuelve con yt-dlp (hook ytdl) igual que las playlists: en directos
                # HLS arranca en ~3s; con URLs sueltas (-g) tardaba 12-28s pegado.
                fmt = _YT_FORMATS.get(quality_label, _YT_FORMATS["Mejor (automatico)"])
                cmd = [player_path, "--no-config", f"--hwdec={hwdec_value()}", f"--ytdl-format={fmt}"]
                cmd += audio_af_args()
                cmd += speed_args()
                if start_seconds:
                    cmd.append(f"--start={int(start_seconds)}")
                if HEADLESS:
                    cmd += ["--vo=null", "--ao=null"]
                cmd.append(f"https://www.youtube.com/watch?v={video_id}")
                state["channel"] = None
                start_process(cmd, f"YouTube {video_id}")
                events.put(("status", f"YouTube: {video_id}"))
            except Exception as e:
                events.put(("error", f"YouTube: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def play_youtube_from_entry(target=None):
        text = target if target is not None else channel_var.get().strip()
        kind, canonical = classify_media_input(text)
        if kind == "youtube":
            text = canonical
        elif target is not None:
            set_status("Ese enlace de YouTube no es válido.")
            return
        if not text:
            messagebox.showwarning("TwitchLite", "Escribe una busqueda o pega un link de YouTube.")
            return
        vid, start_seconds = extract_yt_info(text)
        if kind == "youtube" and "list=" in text:
            # Playlist/Mix real: mpv + yt-dlp avanza solo entre videos de la lista.
            if state["playing"]:
                set_status("Ya hay una reproduccion en curso: usa Detener primero.")
                return
            if player_kind != "mpv":
                messagebox.showerror("TwitchLite", "YouTube en PC necesita mpv. Ejecuta instalar.bat.")
                return
            fmt = _YT_FORMATS.get(quality_var.get(), _YT_FORMATS["Mejor (automatico)"])
            cmd = [player_path, "--no-config", f"--hwdec={hwdec_value()}", f"--ytdl-format={fmt}"]
            cmd += audio_af_args()
            cmd += speed_args()
            if start_seconds:
                cmd.append(f"--start={int(start_seconds)}")
            if HEADLESS:
                cmd += ["--vo=null", "--ao=null"]
            cmd += [text]
            state["channel"] = None
            state["yt_queue"] = []
            state["current"] = {"kind": "yt_playlist", "url": text, "start": start_seconds}
            set_status("Reproduciendo playlist de YouTube...")
            log(f"--- YouTube playlist (mpv avanza solo){speed_suffix()} ---")
            start_process(cmd, "YouTube playlist")
            return
        if vid:
            play_youtube_id(vid, start_seconds=start_seconds)
        else:
            search_youtube(text)

    def parse_playback_plan(source,target):
        quality=quality_var.get()
        if source=="youtube":
            ident,t=extract_yt_info(target)
            if "list=" in target:
                return {"kind":"yt_playlist","url":target,"start":t,"quality":quality}
            if ident:
                return {"kind":"yt","id":ident,"url":target,"start":t,"quality":quality}
            return None
        if source=="twitch":
            kind,value,t,hint=parse_twitch_target(target)
            if kind=="vod" and value:
                return {"kind":"twitch_vod","id":value,"start":t,"quality":quality,"hint":hint}
            if kind=="live" and value and not target.startswith("https://"):
                return {"kind":"twitch","channel":value,"quality":quality}
        return None

    def prepare_switch_args(plan,settings):
        q,hw,af,sp,seek,mvp,sl=settings
        kind=plan["kind"]
        simple=[mvp,"--no-config",f"--hwdec={hw}"]+af+sp
        if kind in ("yt","yt_playlist"):
            fmt=_YT_FORMATS.get(q,_YT_FORMATS["Mejor (automatico)"])
            if plan.get("start"):
                simple.append(f"--start={int(plan['start'])}")
            return simple+[f"--ytdl-format={fmt}",plan["url"]]
        chain=next(v[1] for v in QUALITIES if v[0]==q)
        height=next(v[2] for v in QUALITIES if v[0]==q)
        video=kind=="twitch_vod"
        cache_secs=2
        if sl and not (seek and video):
            mpv_args=f"--no-config --hwdec={hw} --cache-secs={cache_secs}"
            if video:
                mpv_args+=" --osc=no"
            if af or sp:
                mpv_args+=" "+" ".join(af+sp)
            args=list(sl)+["--player",mvp,"--player-args",mpv_args]
            if video and plan.get("start"):
                args.append(f"--hls-start-offset={int(plan['start'])}")
            url=(f"https://www.twitch.tv/videos/{plan['id']}" if video
                 else f"https://twitch.tv/{plan['channel']}")
            return args+[url,chain]
        variants=_fetch_master_variants(channel=plan.get("channel"),vod_id=plan.get("id") if video else None)
        chosen=_choose_variant(variants,height)
        simple += ["--cache=yes",f"--cache-secs={cache_secs}",
                   "--http-header-fields=Referer: https://player.twitch.tv,Origin: https://player.twitch.tv"]
        if seek and video:
            simple.append("--osc=yes")
        if video and plan.get("start"):
            simple.append(f"--start={int(plan['start'])}")
        return simple+[chosen["url"]]

    def switch_label(plan):
        return plan.get("channel") or plan.get("id") or "Lista de YouTube"

    def same_media(a,b):
        keys=("kind","channel","id","start")
        if not all(a.get(k)==b.get(k) for k in keys):
            return False
        return a.get("kind")!="yt_playlist" or a.get("url")==b.get("url")

    def stop_candidate(record):
        if record is None:
            return
        p=record.get("proc")
        ctrl=record.get("control")
        if p is not None:
            def dispose():
                try:
                    if ctrl is not None:
                        ctrl.action("quit")
                    p.wait(timeout=.85)
                except (OSError,subprocess.TimeoutExpired):
                    kill_tree(p)
                finally:
                    if ctrl is not None:
                        ctrl.close()
            threading.Thread(target=dispose,daemon=True).start()
        elif ctrl is not None:
            ctrl.close()

    def cancel_switch():
        r=state["switch"]
        state["switch"]=None
        state["switch_next"]=None
        stop_candidate(r)

    def switch_failure(r,message):
        if state["switch"] is not r:
            return
        cancel_switch()
        proc=state.get("proc")
        staying=proc is r["old"] and proc.poll() is None
        suffix=" · Se mantiene el video anterior." if staying else ""
        set_status("No se pudo abrir "+switch_label(r["plan"])+suffix)
        log("Cambio no aplicado: "+message+suffix)
        redraw_playback_card()

    def start_probe(r,cmd):
        if state["switch"] is not r:
            return
        control=None
        try:
            control=PlayerSpeed(live=r["plan"]["kind"]=="twitch",candidate=True)
            control.request(speed_value())
            env=dict(os.environ)
            extra_paths=[str(APP_DIR)]
            ytd=find_ytdlp()
            if ytd:
                extra_paths.append(str(Path(ytd[0]).parent))
            env["PATH"]=os.pathsep.join(extra_paths+[env.get("PATH","")])
            flags=getattr(subprocess,"CREATE_NO_WINDOW",0) if os.name=="nt" else 0
            proc=subprocess.Popen(control.decorate(cmd),stdout=subprocess.PIPE,stderr=subprocess.STDOUT,
                      text=True,encoding="utf-8",errors="replace",bufsize=1,env=env,creationflags=flags)
            r.update(proc=proc,control=control,phase="probing")
            def candidate_logs():
                try:
                    for line in proc.stdout:
                        if state.get("proc") is proc and line.strip():
                            events.put(("log",line.rstrip()))
                except Exception:
                    pass
            threading.Thread(target=candidate_logs,daemon=True).start()
        except (OSError,ValueError,subprocess.SubprocessError) as exc:
            if control:
                control.close()
            switch_failure(r,str(exc))

    def promote_switch(r):
        proc,control,plan=r["proc"],r["control"],r["plan"]
        try:
            if not control.action("present"):
                raise OSError("se cerró la comprobación")
        except OSError:
            r["present_retries"]=r.get("present_retries",0)+1
            if r["present_retries"]<4:
                root.after(75,lambda:watch_switch(r))
                return
            switch_failure(r,"mpv no abrió el video ya verificado")
            return
        upcoming=state["switch_next"]
        state.update(proc=proc,speed_control=control,playing=True,starting=False,stopping=False,
                     refreshing=False,current=plan,channel=plan.get("channel"),yt_queue=[],
                     switch=None,switch_next=None)
        speed_sync["seen"]=None
        target=switch_label(plan)
        set_mode("youtube" if plan["kind"] in ("yt","yt_playlist") else "twitch")
        if plan["kind"]=="twitch":
            remember(plan["channel"],plan["quality"])
            if chat_var.get() or overlay_var.get():
                overlay_holder["owns_chat"]=not chat_var.get()
                open_chat(plan["channel"],show_window=chat_var.get())
        play_btn.configure(state="normal")
        stop_btn.configure(state="normal")
        refresh_btn.configure(state="normal")
        set_status("Reproduciendo "+target+"...")
        threading.Thread(target=waiter_thread,args=(proc,target,control),daemon=True).start()
        request_playing_speed()
        root.after(400,lambda:poll_playing_speed(control))
        sync_live_controls()
        if upcoming:
            root.after_idle(lambda:request_switch(upcoming))

    def watch_switch(r):
        if state["switch"] is not r:
            return
        now=time.monotonic()
        p=r.get("proc")
        if r["phase"] in ("resolving","probing"):
            if p is not None and p.poll() is not None:
                switch_failure(r,"la prueba no llegó a reproducir")
                return
            if now>=r["deadline"]:
                switch_failure(r,"la prueba de reproducción agotó el tiempo")
                return
            if p is not None and r["control"].playable():
                r.update(phase="commit",old_quit_at=now)
                set_status("Video verificado. Cambiando a "+switch_label(r["plan"])+"...")
                close_chat()
                overlay_holder["owns_chat"]=False
                old_control=r["old_control"]
                if r["old"].poll() is None and old_control:
                    try:
                        old_control.action("quit")
                    except OSError:
                        pass
        if r["phase"]=="commit":
            if p.poll() is not None:
                switch_failure(r,"el nuevo video se cerró después de verificarse")
                return
            if r["old"].poll() is not None:
                promote_switch(r)
                return
            if now-r["old_quit_at"]>1.5 and not r.get("old_kill_sent"):
                r["old_kill_sent"]=True
                threading.Thread(target=kill_tree,args=(r["old"],),daemon=True).start()
            if now-r["old_quit_at"]>13:
                switch_failure(r,"no fue posible cerrar solo el reproductor anterior")
                return
        root.after(120,lambda:watch_switch(r))

    def request_switch(plan):
        previous=state.get("switch")
        if previous and previous["phase"]=="commit":
            state["switch_next"]=plan
            return
        old=state.get("proc")
        if old is None or old.poll() is not None:
            return
        if same_media(state.get("current") or {},plan):
            if previous:
                cancel_switch()
            set_status("Ese video ya se está reproduciendo.")
            return
        if player_kind!="mpv":
            set_status("El cambio verificado requiere mpv; mantengo el video anterior.")
            return
        if previous:
            cancel_switch()
        settings=(plan["quality"],hwdec_value(),audio_af_args(),speed_args(),
                  bool(vodseek_var.get()),player_path,sl_prefix)
        r={"plan":plan,"old":old,"old_control":state.get("speed_control"),"phase":"resolving",
           "deadline":time.monotonic()+15}
        state["switch"]=r
        set_status("Comprobando "+switch_label(plan)+"…")
        log("Verificando reproducción antes del cambio: "+switch_label(plan))
        def resolve():
            try:
                cmd=prepare_switch_args(plan,settings)
                events.put(("switch_probe",(r,cmd)))
            except Exception as exc:
                events.put(("switch_error",(r,str(exc))))
        threading.Thread(target=resolve,daemon=True).start()
        root.after(120,lambda:watch_switch(r))

    def on_play():
        source, target = classify_media_input(entry_for_playback())
        verifying=state.get("switch")
        if source not in ("twitch","youtube") and verifying and verifying["phase"]!="commit":
            cancel_switch()
        if source in ("twitch","youtube"):
            plan=parse_playback_plan(source,target)
            if not plan:
                if verifying and verifying["phase"]!="commit":
                    cancel_switch()
                set_status("Ese enlace no es un directo, video o lista compatible.")
                return
            if state["playing"] and state["proc"] is not None:
                request_switch(plan)
                return
            if state.get("starting"):
                set_status("Espera a que termine de abrir el video actual.")
                return
        if source == "youtube":
            set_mode("youtube")
            play_youtube_from_entry(target)
            return
        if source == "query":
            search_from_single_field()
            return
        if source != "twitch":
            set_status("Pega un enlace válido de Twitch o YouTube, o escribe @canal de Twitch.")
            channel_box.focus_set()
            return
        set_mode("twitch")
        kind, value, start_seconds, hint_channel = parse_twitch_target(target)
        if target.startswith("https://www.twitch.tv/") and kind != "vod":
            set_status("Ese enlace de Twitch no es un directo ni un VOD compatible.")
            return
        if kind == "vod":
            if state["playing"]:
                return
            quality_label = quality_var.get()
            sl_chain = next(q[1] for q in QUALITIES if q[0] == quality_label)
            target = next(q[2] for q in QUALITIES if q[0] == quality_label)
            state["channel"] = hint_channel
            state["yt_queue"] = []
            state["starting"]=True
            state["current"] = {"kind": "twitch_vod", "id": value,
                                "start": start_seconds, "quality": quality_label}
            if hint_channel:
                remember(hint_channel, quality_label)
            set_status(f"Conectando con el VOD {value}...")
            log(f"--- VOD {value} · {quality_label}{speed_suffix()} ---")
            if start_seconds:
                log(f"Marca de tiempo del enlace: empieza en {_fmt_ts(start_seconds)}.")
            threading.Thread(
                target=play_twitch_vod_worker,
                args=(value, start_seconds, quality_label, sl_chain, target),
                daemon=True).start()
            return
        channel = value if kind == "live" else None
        if not channel:
            messagebox.showwarning(
                "TwitchLite",
                "Escribe un nombre de canal valido o pega un link.\n"
                "Ejemplo: calco3000, twitch.tv/calco3000 o twitch.tv/videos/1234567890?t=1h30m")
            channel_box.focus_set()
            return
        if state["playing"]:
            return
        quality_label = quality_var.get()
        sl_chain = next(q[1] for q in QUALITIES if q[0] == quality_label)
        target = next(q[2] for q in QUALITIES if q[0] == quality_label)
        state["channel"] = channel
        state["yt_queue"] = []
        state["starting"]=True
        state["current"] = {"kind": "twitch", "channel": channel, "quality": quality_label}
        remember(channel, quality_label)
        set_status(f"Conectando con {channel}...")
        log(f"--- {channel} · {quality_label}{speed_suffix()} ---")
        threading.Thread(
            target=play_worker, args=(channel, quality_label, sl_chain, target),
            daemon=True).start()
        if chat_var.get() or overlay_var.get():
            overlay_holder["owns_chat"] = not chat_var.get()
            open_chat(channel, show_window=chat_var.get())

    def on_stop():
        cancel_switch()
        state["yt_queue"] = []
        if state["proc"] is not None:
            state["stopping"] = True
            set_status("Deteniendo...")
            kill_tree(state["proc"])

    def relaunch_current():
        """Vuelve a lanzar lo que estaba sonando (usado por Actualizar stream)."""
        cur = state.get("current") or {}
        kind = cur.get("kind")
        if kind == "twitch":
            channel = cur.get("channel") or state.get("channel")
            if not channel:
                return
            quality_label = cur.get("quality") or quality_var.get()
            sl_chain = next(q[1] for q in QUALITIES if q[0] == quality_label)
            target = next(q[2] for q in QUALITIES if q[0] == quality_label)
            state["channel"] = channel
            set_status(f"Actualizando {channel}...")
            log(f"--- {channel} · {quality_label}{speed_suffix()} (actualizando) ---")
            threading.Thread(
                target=play_worker, args=(channel, quality_label, sl_chain, target),
                daemon=True).start()
        elif kind == "twitch_vod":
            quality_label = cur.get("quality") or quality_var.get()
            sl_chain = next(q[1] for q in QUALITIES if q[0] == quality_label)
            target = next(q[2] for q in QUALITIES if q[0] == quality_label)
            set_status(f"Actualizando VOD {cur.get('id')}...")
            log(f"--- VOD {cur.get('id')} · {quality_label}{speed_suffix()} (actualizando) ---")
            threading.Thread(
                target=play_twitch_vod_worker,
                args=(cur.get("id"), cur.get("start"), quality_label, sl_chain, target),
                daemon=True).start()
        elif kind == "yt":
            log("Actualizando YouTube: se resuelve de nuevo (en directos va al borde en vivo; "
                "en videos vuelve a empezar o a la marca del enlace).")
            play_youtube_id(cur.get("id"), queue=cur.get("queue") or [],
                            start_seconds=cur.get("start"))
        elif kind == "yt_playlist":
            channel_var.set(cur.get("url") or "")
            play_youtube_from_entry()
        else:
            set_status("No hay un stream activo para actualizar.")

    def on_refresh():
        if state.get("switch"):
            set_status("Ya estoy verificando el próximo video.")
            return
        if state.get("refreshing"):
            return
        if not state["playing"] or state["proc"] is None:
            set_status("No hay nada reproduciendose para actualizar.")
            return
        if not state.get("current"):
            set_status("No se que stream estaba activo para actualizarlo.")
            return
        state["refreshing"] = True
        state["stopping"] = True  # el evento "ended" relanza en vez de cerrar el ciclo
        set_status("Actualizando stream...")
        log("Actualizando stream: cerrando y reconectando...")
        refresh_btn.configure(state="disabled")
        stop_btn.configure(state="disabled")
        kill_tree(state["proc"])

    def on_close():
        cancel_switch()
        if overlay_holder["gui"]:
            overlay_holder["gui"].stop()
        invalidate_thumbnails()
        close_chat()
        if providers:
            providers.stop()
        if emote_executor is not None:
            emote_executor.shutdown(wait=False, cancel_futures=True)
        if state["proc"] is not None:
            kill_tree(state["proc"])
        try:
            cfg["window_geometry"] = root.geometry()
            save_config(cfg)
        except Exception:
            pass
        root.destroy()

    def _drain_events_impl():
        try:
            start = time.perf_counter()
            for _ in range(48):
                if time.perf_counter() - start > 0.016:
                    break
                kind, payload = events.get_nowait()
                if kind == "log":
                    # Streamlink emite mucho ruido util: recortamos lineas vacias/largas
                    if len(payload) < 500:
                        log(payload)
                elif kind == "status":
                    set_status(payload)
                elif kind == "switch_probe":
                    start_probe(*payload)
                elif kind == "switch_error":
                    switch_failure(*payload)
                elif kind == "error":
                    active=state.get("proc")
                    if active is not None and active.poll() is None:
                        log("ERROR: "+str(payload))
                        continue
                    state["starting"]=False
                    state["playing"] = False
                    state["proc"] = None
                    state["refreshing"] = False
                    set_status("Error.")
                    log("ERROR: " + payload)
                    play_btn.configure(state="normal")
                    stop_btn.configure(state="disabled")
                    refresh_btn.configure(state="disabled")
                    messagebox.showerror("TwitchLite", payload)
                elif kind == "restart_for_update":
                    log(f"Actualización portable {payload}: cerrando para aplicar (el helper la aplica y reabre)...")
                    set_status("Aplicando actualización...")
                    try:
                        if state["proc"] is not None:
                            kill_tree(state["proc"])
                    except Exception:
                        pass
                    root.after(700, lambda: (root.destroy(), os._exit(0)))
                elif kind == "updated":
                    log(f"Actualizado a la versión {payload}. Reiniciando...")
                    set_status("Actualizado. Reiniciando...")
                    try:
                        if state["proc"] is not None:
                            kill_tree(state["proc"])
                        subprocess.Popen([sys.executable, str(APP_DIR / "TwitchLite.pyw")])
                    except Exception:
                        pass
                    root.after(500, lambda: (root.destroy(), os._exit(0)))
                elif kind == "yt_logged":
                    update_yt_button()
                    log(f"YouTube conectado: {payload or 'ok'}")
                    set_status("YouTube conectado. Cargando suscripciones...")
                    set_mode("youtube")
                    load_yt_subscriptions()
                elif kind == "yt_results":
                    results, label_text = payload[0], payload[1]
                    gen = payload[2] if len(payload) > 2 else None
                    if gen is not None and gen != state.get("yt_gen"):
                        continue  # respuesta vieja: una busqueda mas nueva ya la reemplazo
                    if mode_var.get() != "youtube":
                        continue
                    state["yt_results"] = results
                    yt_list_frame.pack(fill="both", expand=True, padx=16, pady=(6, 0), before=panel_anchor)
                    try:
                        style.configure("Treeview", rowheight=72)
                        yt_list.configure(height=6)
                        yt_list.column("#0", stretch=True)
                        yt_list.column("title", width=100, stretch=False)
                        yt_list.heading("#0", text="Video")
                        yt_list.heading("title", text="")
                    except Exception:
                        pass
                    for _iid in yt_list.get_children():
                        yt_list.delete(_iid)
                    state["thumb_cache"] = {}
                    state["yt_iids"] = {}
                    for idx, r in enumerate(results):
                        iid = f"yt{idx}"
                        if r.get("id"):
                            state["yt_iids"].setdefault(r["id"], iid)
                        extra = f" · {r['duration_text']}" if r.get("duration_text") else ""
                        yt_list.insert("", "end", iid=iid,
                                       text=f"{r.get('title', '')} — {r.get('channel', '')}{extra}")
                    if results:
                        _first = yt_list.get_children()[0]
                        yt_list.selection_set(_first)
                        yt_list.focus(_first)
                        yt_list.see(_first)
                    set_status(label_text)
                    log(label_text)
                    request_thumbnails(results)
                elif kind == "thumb":
                    rev, vid, png = payload
                    if rev != thumbnail_state["revision"] or not thumb_var.get() or mode_var.get() != "youtube":
                        continue
                    try:
                        img = tk.PhotoImage(data=png)
                    except Exception:
                        img = None
                    if img is not None:
                        cache = state.setdefault("thumb_cache", {})
                        cache[vid] = img
                        while len(cache) > 40:
                            cache.pop(next(iter(cache)))
                        iid = state.get("yt_iids", {}).get(vid)
                        if iid and yt_list.exists(iid):
                            yt_list.item(iid, image=img)
                elif kind == "twitch_code":
                    msg_text, uri = payload
                    set_status("Autorizá TwitchLite en el navegador...")
                    log(msg_text)
                    log(uri)
                    webbrowser.open(uri)
                elif kind == "twitch_logged":
                    update_twitch_button()
                    set_status(f"Twitch conectado: {payload}")
                    log(f"Login de Twitch OK: {payload}")
                elif kind == "twitch_login_idle":
                    state["twitch_login_running"] = False
                elif kind == "follows":
                    state["follows"] = payload or []
                    if mode_var.get() != "twitch":
                        continue
                    for _iid in yt_list.get_children():
                        yt_list.delete(_iid)
                    for idx, it in enumerate(state["follows"]):
                        _name = (it.get("broadcaster_name") or it.get("user_name")
                                 or it.get("broadcaster_login") or it.get("user_login") or "?")
                        _title = (it.get("title") or "")[:90]
                        _game = it.get("game_name") or ""
                        _viewers = it.get("viewer_count")
                        _suf = f" ({_viewers} espectadores)" if _viewers is not None else ""
                        _game_suf = f" · {_game}" if _game else ""
                        yt_list.insert("", "end", iid=f"tw{idx}", text=_name,
                                       values=(f"{_title}{_game_suf}{_suf}",))
                    try:
                        style.configure("Treeview", rowheight=30)
                        yt_list.configure(height=5)
                        yt_list.column("#0", width=190, minwidth=140, stretch=False)
                        yt_list.column("title", width=420, stretch=True)
                        yt_list.heading("#0", text="Canal")
                        yt_list.heading("title", text="Stream en vivo")
                    except Exception:
                        pass
                    if mode_var.get() == "twitch":
                        yt_list_frame.pack(fill="x", padx=16, pady=(6, 0), before=panel_anchor)
                    set_status(f"Seguidos en vivo: {len(state['follows'])}")
                elif kind == "chat_room":
                    request_room_catalogs(*payload)
                elif kind == "emote_map":
                    serial,key,mapping,room=payload
                    if serial!=state.get("chat_generation"):
                        continue
                    state["emote_parts"][key]=mapping
                    state["emote_map"]=merge_emotes(state["emote_parts"])
                    if room:
                        request_room_catalogs(serial,room)
                elif kind == "emote_img":
                    resolve_emote(*payload)
                elif kind == "chat_msg":
                    if payload.get("generation") != state.get("chat_generation"):
                        continue
                    overlay_render=(overlay_view() is not None and
                                    payload.get("channel")==overlay_target()[1])
                    if chat_var.get() or overlay_render:
                        render_chat_msg(payload)
                elif kind == "chat_system":
                    _chat_system(payload)
                elif kind == "chat_userstate":
                    if payload and not state.get("chat_is_mod"):
                        state["chat_is_mod"] = True
                        _chat_system("* Sos moderador en este canal: /ban y /timeout disponibles.")
                elif kind == "chat_closed":
                    if state.get("chat_generation") == payload:
                        state["chat_on"] = False
                        state["chat_sock"] = None
                        try:
                            chat_var.set(False)
                        except Exception:
                            pass
                elif kind == "yt_login_idle":
                    state["yt_login_running"] = False
                elif kind == "update_idle":
                    state["updating"] = False
                elif kind == "ended":
                    ended_proc,label,code=payload
                    if ended_proc is not state.get("proc"):
                        continue
                    switch=state.get("switch")
                    if switch is not None and switch["old"] is ended_proc and switch["phase"]=="commit":
                        continue
                    if overlay_holder["owns_chat"] and not state.get("refreshing"):
                        close_chat()
                        overlay_holder["owns_chat"] = False
                    if state.get("refreshing"):
                        # Venimos de Actualizar stream: relanzar lo mismo, sin tocar la cola.
                        state["refreshing"] = False
                        state["playing"] = False
                        state["proc"] = None
                        state["stopping"] = False
                        play_btn.configure(state="normal")
                        stop_btn.configure(state="disabled")
                        refresh_btn.configure(state="disabled")
                        relaunch_current()
                        continue
                    yt_queue = state.get("yt_queue") or []
                    if not state["stopping"] and yt_queue:
                        # Siguiente de la lista: mpv termino solo, seguimos con el que sigue.
                        nxt = yt_queue.pop(0)
                        state["yt_queue"] = yt_queue
                        state["playing"] = False
                        state["proc"] = None
                        state["stopping"] = False
                        play_btn.configure(state="normal")
                        stop_btn.configure(state="disabled")
                        refresh_btn.configure(state="disabled")
                        log(f"Siguiente en cola: {nxt.get('title', '')}")
                        set_status("Siguiente video...")
                        play_youtube_id(nxt["id"], queue=yt_queue)
                    else:
                        if state["stopping"]:
                            set_status("Detenido.")
                            log("Reproduccion detenida.")
                        else:
                            set_status(f"Se cerro la reproduccion de {label}.")
                            log(f"El reproductor termino (codigo {code}). "
                                "Si el canal estaba en directo, revisa el registro.")
                        state["playing"] = False
                        state["proc"] = None
                        state["speed_control"] = None
                        state["stopping"] = False
                        play_btn.configure(state="normal")
                        stop_btn.configure(state="disabled")
                        refresh_btn.configure(state="disabled")
                        redraw_playback_card()
                        sync_live_controls()
        except queue.Empty:
            pass

    def drain_events():
        # Blindado: un evento que falle no puede matar el polling de la UI.
        try:
            _drain_events_impl()
        except Exception as e:
            try:
                _msg = str(e)
                if state.get("last_drain_error") != _msg:
                    state["last_drain_error"] = _msg
                    log(f"Error interno al procesar eventos: {e}")
            except Exception:
                pass
        finally:
            if chat_batch:
                _chat_append(chat_batch)
                chat_batch.clear()
            try:
                root.after(24 if state.get("chat_on") else 120, drain_events)
            except Exception:
                pass

    play_btn.configure(command=on_play)
    stop_btn.configure(command=on_stop)
    refresh_btn.configure(command=on_refresh)
    update_btn.configure(command=on_update)
    ttk.Button(detail_actions, text="Buscar en YouTube", command=search_from_single_field).pack(side="left", padx=(8, 0))
    channel_box.bind("<Control-Return>", lambda _e: (search_from_single_field(), "break")[1])
    channel_var.trace_add("write", update_source_badge)
    btn_twitch_connect.configure(command=on_twitch_connect)
    btn_follows.configure(command=lambda: (set_mode("twitch"), load_followed()))
    btn_comp_check.configure(command=toggle_compressor)
    btn_vodseek_check.configure(command=toggle_vodseek)
    btn_hwdec_check.configure(command=toggle_hwdec)
    btn_yt_connect.configure(command=on_yt_connect)
    btn_yt_subs.configure(command=lambda: (set_mode("youtube"), load_yt_subscriptions()))
    btn_yt_sugg.configure(command=lambda: (set_mode("youtube"), load_yt_suggestions()))

    def on_yt_double(_e):
        if mode_var.get() == "twitch":
            sel_tw = yt_list.selection()
            if sel_tw and sel_tw[0].startswith("tw"):
                try:
                    idx_tw = int(sel_tw[0][2:])
                except ValueError:
                    return
                follows = state.get("follows") or []
                if 0 <= idx_tw < len(follows):
                    login_tw = (follows[idx_tw].get("broadcaster_login")
                                or follows[idx_tw].get("user_login") or "")
                    if login_tw:
                        channel_var.set(login_tw)
                        channel_box.set(login_tw)
                        on_play()
            return
        sel = yt_list.selection()
        if sel and state.get("yt_results"):
            iid = sel[0]
            if iid.startswith("yt"):
                try:
                    idx = int(iid[2:])
                except ValueError:
                    return
                if 0 <= idx < len(state["yt_results"]):
                    play_youtube_id(state["yt_results"][idx]["id"],
                                    queue=state["yt_results"][idx + 1:])

    yt_list.bind("<Double-Button-1>", on_yt_double)
    channel_box.bind("<Return>", lambda _e: on_play())
    channel_box.bind("<<ComboboxSelected>>", lambda _e: channel_box.focus_set())

    def on_history_double(_e):
        if classify_media_input(channel_box.get())[0] in ("twitch", "youtube"):
            on_play()
    channel_box.bind("<Double-Button-1>", on_history_double)

    root.protocol("WM_DELETE_WINDOW", on_close)
    update_yt_button()
    update_twitch_button()
    update_source_badge()
    root.after(120, drain_events)
    if autoplay:
        if start_overlay:
            def start_graphical_overlay():
                overlay_var.set(True)
                enable_overlay()
            root.after(250,start_graphical_overlay)
        root.after(400,on_play)
    if not player_kind:
        log("No se encontro mpv/VLC. Ejecuta instalar.bat (instala mpv y Streamlink).")
    elif not sl_prefix:
        log("Streamlink no encontrado: se usara el modo directo (puede tener anuncios). "
            "Ejecuta instalar.bat para activar el filtro de anuncios.")
    else:
        log("Listo: Streamlink + " + player_kind + " (filtrara los anuncios).")
    if smoke_output:
        def run_smoke():
            import io
            from PIL import Image
            with io.BytesIO() as preview:
                Image.new("RGB", (240, 180), "purple").save(preview, "PNG")
                img = tk.PhotoImage(data=thumbnail_png(preview.getvalue()))
            burst = UiEvents()
            for i in range(1000):
                burst.put(("log", str(i)))
                burst.put(("chat_msg", {"text": str(i)}))
            burst.put(("ended", ("smoke", 0)))
            report = {
                "version": APP_VERSION, "frozen": bool(getattr(sys, "frozen", False)),
                "window": root.winfo_exists(), "thumbnail": [img.width(), img.height()],
                "mpv_bundled": bool(player_path and Path(player_path).parent == APP_DIR / "mpv"),
                "ytdlp_bundled": find_ytdlp() == [str(APP_DIR / "yt-dlp.exe")],
                "streamlink_bundled": sl_prefix == [sys.executable, "-m", "streamlink"],
                "control_first": burst.get_nowait()[0], "log_buffer": len(burst.logs),
                "chat_buffer": len(burst.chat), "default_quality": quality_var.get(),
            }
            assert report["thumbnail"] == [84, 63], report
            assert report["control_first"] == "ended", report
            assert report["log_buffer"] == 160 and report["chat_buffer"] == 180, report
            Path(smoke_output).write_text(json.dumps(report, indent=2), encoding="utf-8")
            root.destroy()
        root.after(150, run_smoke)
    root.mainloop()


# --------------------------------------------------------------------------
# Actualizacion desde el servidor local (twitch-android/2_servir...)
# --------------------------------------------------------------------------
def _version_tuple(v):
    parts = [int(p) for p in re.findall(r"\d+", str(v))]
    return tuple(parts) if parts else (0,)


def check_for_update(url):
    """Devuelve (manifiesto, hay_nueva). Lanza excepcion si no responde."""
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=8) as r:
            manifest = json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        raise TwitchLiteError(f"sin respuesta del servidor ({e})") from e
    latest = str(manifest.get("version", "0"))
    return manifest, _version_tuple(latest) > _version_tuple(APP_VERSION)


def download_and_apply_update(url, dest_path, log=lambda m: None, status=lambda m: None):
    """Descarga, verifica SHA-256, respalda (.bak) y reemplaza. Devuelve la nueva version o None."""
    manifest, newer = check_for_update(url)
    if not newer:
        return None
    new_version = str(manifest.get("version"))
    fname = str(manifest.get("file", "TwitchLite.pyw"))
    file_url = fname if fname.startswith("http") else url.rsplit("/", 1)[0] + "/" + fname
    status(f"Descargando versión {new_version}...")
    req = urllib.request.Request(file_url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=30) as r:
        data = r.read()
    expected = str(manifest.get("sha256", "")).lower()
    if expected:
        actual = hashlib.sha256(data).hexdigest().lower()
        if actual != expected:
            raise TwitchLiteError("el hash SHA-256 no coincide (descarga corrupta). Abortado.")
    dest_path = Path(dest_path)
    if dest_path.is_file():
        backup = dest_path.with_name(dest_path.name + ".bak")
        backup.write_bytes(dest_path.read_bytes())
        log(f"Backup en {backup}")
    tmp = dest_path.with_name(dest_path.name + ".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, dest_path)
    log(f"Archivo actualizado a la versión {new_version}.")
    return new_version


# --------------------------------------------------------------------------
# YouTube en PC: login Google (Device Code) + suscripciones + yt-dlp externo
# yt-dlp corre como SUBPROCESO solo al resolver (RAM transitoria ~70 MB);
# la reproduccion es mpv como siempre, sin costo extra en regimen.
# --------------------------------------------------------------------------
def _http_json(url, headers=None, data_bytes=None, timeout=20):
    req = urllib.request.Request(url, data=data_bytes, headers=headers or {"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        msg = body
        try:
            err = json.loads(body)
            code = err.get("error")
            if isinstance(code, dict):
                msg = code.get("message") or code.get("status") or body
            else:
                # Google OAuth: {"error":"authorization_pending","error_description":"..."}
                # Hay que conservar el CODIGO: el polling lo necesita para saber que es "pending".
                partes = [str(x) for x in (code, err.get("error_description")) if x]
                msg = ": ".join(partes) if partes else body
        except Exception:
            pass
        raise TwitchLiteError(f"HTTP {e.code}: {msg}") from e
    except urllib.error.URLError as e:
        raise TwitchLiteError(f"sin conexion ({e.reason})") from e


def _post_form_json(url, params, timeout=20):
    data = urllib.parse.urlencode(params).encode("utf-8")
    return _http_json(url, headers={
        "User-Agent": USER_AGENT,
        "Content-Type": "application/x-www-form-urlencoded",
    }, data_bytes=data, timeout=timeout)


def google_request_device_code(client_id):
    return _post_form_json("https://oauth2.googleapis.com/device/code",
                           {"client_id": client_id, "scope": GOOGLE_SCOPE}, timeout=10)


def google_poll_token(client_id, client_secret, device_code):
    """None = pendiente. Lanza TwitchLiteError si expiro/denegaron."""
    try:
        return _post_form_json("https://oauth2.googleapis.com/token", {
            "client_id": client_id,
            "client_secret": client_secret,
            "device_code": device_code,
            "grant_type": "urn:ietf:params:oauth:grant-type:device_code",
        }, timeout=10)
    except TwitchLiteError as e:
        if "authorization_pending" in str(e).lower():
            return None
        raise


def google_access_token(cfg, force=False):
    with _GOOGLE_LOCK:
        access = cfg.get("youtube_access_token")
        expires = float(cfg.get("youtube_expires_at", 0) or 0)
        if access and not force and expires - time.time() > 120:
            return access
        refresh = cfg.get("youtube_refresh_token")
        if not refresh:
            raise TwitchLiteError("Sin sesion de YouTube (toca Conectar YouTube)")
        pair = _post_form_json("https://oauth2.googleapis.com/token", {
            "client_id": cfg.get("youtube_client_id", ""),
            "client_secret": cfg.get("youtube_client_secret", ""),
            "refresh_token": refresh,
            "grant_type": "refresh_token",
        })
        cfg["youtube_access_token"] = pair.get("access_token", "")
        if pair.get("refresh_token"):
            cfg["youtube_refresh_token"] = pair["refresh_token"]
        cfg["youtube_expires_at"] = time.time() + int(pair.get("expires_in", 3600))
        save_config(cfg)
        return cfg["youtube_access_token"]


def yt_api_get(cfg, path):
    token = google_access_token(cfg)
    try:
        return _http_json(f"{YT_API_BASE}/{path}", headers={
            "User-Agent": USER_AGENT, "Authorization": f"Bearer {token}"})
    except TwitchLiteError as e:
        if "401" in str(e):
            token = google_access_token(cfg, force=True)
            return _http_json(f"{YT_API_BASE}/{path}", headers={
                "User-Agent": USER_AGENT, "Authorization": f"Bearer {token}"})
        raise


def yt_my_channel_title(cfg):
    root = yt_api_get(cfg, "channels?" + urllib.parse.urlencode({"part": "snippet", "mine": "true"}))
    items = root.get("items") or []
    if not items:
        return ""
    return (items[0].get("snippet") or {}).get("title", "")


def yt_subscriptions(cfg):
    out, token_page, guard = [], None, 0
    while guard < 10:
        guard += 1
        params = {"part": "snippet", "mine": "true", "maxResults": 50}
        if token_page:
            params["pageToken"] = token_page
        root = yt_api_get(cfg, "subscriptions?" + urllib.parse.urlencode(params))
        for item in root.get("items") or []:
            snip = item.get("snippet") or {}
            cid = (snip.get("resourceId") or {}).get("channelId", "")
            if cid:
                out.append({"channel_id": cid, "title": snip.get("title", "")})
        token_page = root.get("nextPageToken") or None
        if not token_page:
            break
    return out


def yt_uploads_playlists(cfg, channel_ids):
    out = {}
    for i in range(0, len(channel_ids), 50):
        chunk = channel_ids[i:i + 50]
        if not chunk:
            continue
        root = yt_api_get(cfg, "channels?" + urllib.parse.urlencode(
            {"part": "contentDetails", "id": ",".join(chunk)}))
        for item in root.get("items") or []:
            uploads = ((item.get("contentDetails") or {}).get("relatedPlaylists") or {}).get("uploads", "")
            if uploads:
                out[item.get("id", "")] = uploads
    return out


def yt_channel_latest(cfg, channel_title, uploads_id):
    root = yt_api_get(cfg, "playlistItems?" + urllib.parse.urlencode(
        {"part": "snippet", "playlistId": uploads_id, "maxResults": 3}))
    out = []
    for item in root.get("items") or []:
        snip = item.get("snippet") or {}
        vid = (snip.get("resourceId") or {}).get("videoId", "")
        title = snip.get("title", "")
        if not vid or title in ("Private video", "Deleted video"):
            continue
        try:
            published = datetime.strptime(snip.get("publishedAt", ""), "%Y-%m-%dT%H:%M:%SZ") \
                .replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            published = 0
        thumbs = (snip.get("thumbnails") or {})
        thumb = ""
        for q in ("high", "medium", "default"):
            if (thumbs.get(q) or {}).get("url"):
                thumb = thumbs[q]["url"]
                break
        out.append({"id": vid, "title": title, "channel": channel_title,
                    "published": published, "thumb": thumb})
    return out


def yt_subscriptions_feed(cfg, log=lambda m: None):
    subs = yt_subscriptions(cfg)[:150]
    log(f"Suscripciones reales: {len(subs)} canales. Buscando ultimos videos...")
    uploads = yt_uploads_playlists(cfg, [s["channel_id"] for s in subs])

    def one(sub):
        up = uploads.get(sub["channel_id"])
        if not up:
            return []
        try:
            return yt_channel_latest(cfg, sub["title"], up)
        except Exception:
            return []

    results = []
    with ThreadPoolExecutor(max_workers=8) as ex:
        for batch in ex.map(one, subs):
            results.extend(batch)
    results.sort(key=lambda r: r.get("published", 0), reverse=True)
    return results[:60]


def _runs_text(obj):
    obj = obj or {}
    if obj.get("simpleText"):
        return obj["simpleText"]
    runs = obj.get("runs") or []
    return runs[0].get("text", "") if runs else ""


def _parse_tile_renderer(tr):
    """Formato TV: tileRenderer con contentId + metadata.tileMetadataRenderer."""
    vid = tr.get("contentId", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid or ""):
        vid = ((tr.get("onSelectCommand") or {}).get("watchEndpoint") or {}).get("videoId", "")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", vid or ""):
        return None
    meta = (tr.get("metadata") or {}).get("tileMetadataRenderer") or {}
    texts = []
    for line in meta.get("lines") or []:
        for item in (line.get("lineRenderer") or {}).get("items") or []:
            t = ((item.get("lineItemRenderer") or {}).get("text") or {}).get("simpleText", "")
            if t and t.strip() not in ("·", "•", ""):
                texts.append(t)
    views = ""
    for t in texts[1:]:
        low = t.lower()
        if "vista" in low or "view" in low:
            views = t
            break
    duration = ""
    header = (tr.get("header") or {}).get("tileHeaderRenderer") or {}
    for ov in header.get("thumbnailOverlays") or []:
        st = ov.get("thumbnailOverlayTimeStatusRenderer") or {}
        txt = _runs_text(st.get("text")) or (st.get("text") or {}).get("simpleText", "")
        if re.fullmatch(r"\d+:\d{2}(:\d{2})?", txt or ""):
            duration = txt
            break
    thumb = ""
    header = (tr.get("header") or {}).get("tileHeaderRenderer") or {}
    thumbs = (header.get("thumbnail") or {}).get("thumbnails") or []
    best_w = -1
    for t in thumbs:
        w = int(t.get("width") or 0)
        if w <= 640 and w >= best_w:
            best_w = w
            thumb = t.get("url", "")
    if not thumb and thumbs:
        thumb = thumbs[-1].get("url", "")
    return {
        "id": vid,
        "title": _runs_text(meta.get("title")),
        "channel": texts[0] if texts else "",
        "duration_text": duration,
        "views_text": views,
        "thumb": thumb,
    }


def _collect_video_renderers(node, out, depth=0):
    if depth > 40 or len(out) >= 80:
        return
    if isinstance(node, dict):
        vr = node.get("videoRenderer")
        if isinstance(vr, dict) and vr.get("videoId"):
            _thumbs = ((vr.get("thumbnail") or {}).get("thumbnails") or [])
            _thumb = ""
            _best = -1
            for _t in _thumbs:
                _w = int(_t.get("width") or 0)
                if _w <= 640 and _w >= _best:
                    _best = _w
                    _thumb = _t.get("url", "")
            if not _thumb and _thumbs:
                _thumb = _thumbs[-1].get("url", "")
            out.append({
                "id": vr.get("videoId", ""),
                "title": _runs_text(vr.get("title")),
                "channel": _runs_text(vr.get("longBylineText")),
                "duration_text": (vr.get("lengthText") or {}).get("simpleText", ""),
                "views_text": (vr.get("shortViewCountText") or vr.get("viewCountText") or {}).get("simpleText", ""),
                "thumb": _thumb,
            })
        tr = node.get("tileRenderer")
        if isinstance(tr, dict):
            parsed = _parse_tile_renderer(tr)
            if parsed:
                out.append(parsed)
        for v in node.values():
            _collect_video_renderers(v, out, depth + 1)
    elif isinstance(node, list):
        for v in node:
            _collect_video_renderers(v, out, depth + 1)


def yt_home_suggestions(cfg):
    """Inicio personalizado de YouTube (InnerTube TV, browseId 'default').

    Con token de scope completo devuelve sugerencias reales; sin token devuelve
    vacio (YouTube solo muestra el cartel de iniciar sesion). La Data API oficial
    ya no ofrece el feed de Inicio (home=true deprecado).
    """
    token = None
    if cfg.get("youtube_refresh_token"):
        token = google_access_token(cfg)
    body = {
        "context": {
            "client": {
                "clientName": "TVHTML5",
                "clientVersion": "7.20260901.15.00",
                "clientScreen": "WATCH",
                "userAgent": YT_TV_UA,
                "browserName": "Cobalt",
                "browserVersion": "25.lts.30.1034943-gold",
                "acceptLanguage": "es",
                "acceptRegion": "AR",
                "utcOffsetMinutes": -180,
                "visitorData": "",
            },
            "tvAppInfo": {"appQuality": "TV_APP_QUALITY_FULL_ANIMATION", "zylonLeftNav": True},
            "webpSupport": False,
            "animatedWebpSupport": True,
            "user": {"enableSafetyMode": False, "lockedSafetyMode": False},
        },
        "racyCheckOk": True,
        "contentCheckOk": True,
        "browseId": "default",
    }
    headers = {
        "User-Agent": YT_TV_UA,
        "Content-Type": "application/json",
        "X-YouTube-Client-Name": "7",
        "X-YouTube-Client-Version": "7.20260901.15.00",
        "X-Origin": "https://www.youtube.com/tv",
        "Referer": "https://www.youtube.com/tv",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
        headers["X-Goog-Auth-User"] = "0"
    root = _http_json(
        f"https://www.youtube.com/youtubei/v1/browse?key={INNERTUBE_KEY}&prettyPrint=false",
        headers=headers, data_bytes=json.dumps(body).encode("utf-8"))
    out = []
    _collect_video_renderers(root, out)
    return out


def find_ytdlp():
    bundled = APP_DIR / "yt-dlp.exe"
    if bundled.is_file():
        return [str(bundled)]
    exe = shutil.which("yt-dlp")
    if exe:
        return [exe]
    cand = Path(sys.executable).parent / "Scripts" / "yt-dlp.exe"
    if cand.is_file():
        return [str(cand)]
    try:
        import importlib.util
        if importlib.util.find_spec("yt_dlp") is not None:
            return [sys.executable, "-m", "yt_dlp"]
    except Exception:
        pass
    return None


_YT_ID_RE = re.compile(r"(?:youtube\.com/(?:watch\?.*v=|shorts/|embed/|live/)|youtu\.be/)([A-Za-z0-9_-]{6,})")


def extract_yt_id(text):
    if not text:
        return None
    t = text.strip()
    if re.fullmatch(r"[A-Za-z0-9_-]{11}", t):
        return t
    m = _YT_ID_RE.search(t)
    return m.group(1) if m else None


def parse_yt_timestamp(text):
    """Segundos de la marca de tiempo de un enlace de YouTube (?t=, &start=, #t=), o None.

    Acepta 90, 90s, 1m30s, 1h2m3s y 1:30. En directos no se usa: mpv arranca en el
    borde en vivo igual (la marca solo vale dentro de la ventana DVR).
    """
    if not text:
        return None
    m = re.search(r"[?&#](?:t|start)=([^&#\s]+)", text.strip())
    if not m:
        return None
    val = urllib.parse.unquote(m.group(1)).strip().lower()
    if not val:
        return None
    if val.isdigit():
        secs = int(val)
        return secs or None
    if ":" in val:
        parts = val.split(":")
        if parts and all(p.isdigit() for p in parts):
            secs = 0
            for p in parts:
                secs = secs * 60 + int(p)
            return secs or None
        return None
    mm = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s?)?", val)
    if not mm or not any(mm.groups()):
        return None
    h, mi, s = (int(g) if g else 0 for g in mm.groups())
    secs = h * 3600 + mi * 60 + s
    return secs or None


def extract_yt_info(text):
    """(video_id, start_seconds) de un enlace de YouTube; start_seconds puede ser None."""
    vid = extract_yt_id(text)
    if not vid:
        return None, None
    return vid, parse_yt_timestamp(text)


def _fmt_ts(secs):
    secs = int(secs or 0)
    h, rem = divmod(secs, 3600)
    mi, s = divmod(rem, 60)
    return f"{h}:{mi:02d}:{s:02d}" if h else f"{mi}:{s:02d}"


def yt_search(query):
    prefix = find_ytdlp()
    if not prefix:
        raise TwitchLiteError("Falta yt-dlp: ejecuta instalar.bat (instala streamlink + yt-dlp)")
    proc = subprocess.run(
        prefix + ["-j", "--flat-playlist", "--no-warnings", f"ytsearch8:{query}"],
        capture_output=True, text=True, timeout=90)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        raise TwitchLiteError("yt-dlp busqueda: " + " | ".join(tail))
    out = []
    for line in (proc.stdout or "").splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            d = json.loads(line)
        except Exception:
            continue
        if not d.get("id") or d.get("_type") == "playlist":
            continue
        _thumb = ""
        _best = -1
        for _t in d.get("thumbnails") or []:
            _w = int(_t.get("width") or 0)
            if _w <= 480 and _w >= _best:
                _best = _w
                _thumb = _t.get("url", "")
        if not _thumb and d.get("thumbnail"):
            _thumb = d.get("thumbnail")
        out.append({
            "id": d.get("id"), "title": d.get("title", ""),
            "channel": d.get("channel") or d.get("uploader") or "",
            "duration": d.get("duration") or 0,
            "views": d.get("view_count") or 0,
            "thumb": _thumb,
        })
    return out[:30]


_YT_FORMATS = {
    "Mejor (automatico)": "bv*[height<=1080]+ba/b[height<=1080]",
    "1080p60": "bv*[height<=1080]+ba/b[height<=1080]",
    "720p60": "bv*[height<=720]+ba/b[height<=720]",
    "480p (ligero)": "bv*[height<=480]+ba/b[height<=480]",
    "360p (muy ligero)": "bv*[height<=360]+ba/b[height<=360]",
    "Solo audio": "ba[ext=m4a]/ba",
}


# --------------------------------------------------------------------------
# Actualizacion de la edicion portable desde GitHub Releases
# (la edicion script se actualiza desde el servidor local, ver on_update)
# --------------------------------------------------------------------------
_UPDATE_PS1 = r'''
param([int]$ParentPid, [string]$Zip, [string]$Target)
$ErrorActionPreference = 'SilentlyContinue'
for ($i = 0; $i -lt 60; $i++) {
    if (-not (Get-Process -Id $ParentPid -ErrorAction SilentlyContinue)) { break }
    Start-Sleep -Milliseconds 500
}
$staging = Join-Path $Target ('.update-staging-' + (Get-Date -Format 'yyyyMMddHHmmss'))
New-Item -ItemType Directory -Force $staging | Out-Null
Expand-Archive -LiteralPath $Zip -DestinationPath $staging -Force
$src = Join-Path $staging 'TwitchLitePortable'
if (-not (Test-Path $src)) { $src = $staging }
robocopy $src $Target /E /R:2 /W:1 /NJH /NJS | Out-Null
Remove-Item -Recurse -Force $staging -ErrorAction SilentlyContinue
Remove-Item -Force $Zip -ErrorAction SilentlyContinue
try { Start-Process -FilePath (Join-Path $Target 'TwitchLite.exe') } catch {}
try { Remove-Item -Force $PSCommandPath -ErrorAction SilentlyContinue } catch {}
'''


def _fetch_github_release(repo):
    return _http_json(
        f"https://api.github.com/repos/{repo}/releases/latest",
        headers={"User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})


def _release_asset(release, name):
    for asset in release.get("assets") or []:
        if asset.get("name") == name:
            return asset
    return None


def _portable_manifest_from_release(release):
    asset = _release_asset(release, "latest.json")
    if not asset:
        raise TwitchLiteError("La release de GitHub no trae latest.json")
    return _http_json(asset.get("browser_download_url", ""))


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def write_update_helper(target_dir):
    script = Path(target_dir) / ".apply_update.ps1"
    script.write_text(_UPDATE_PS1, encoding="utf-8")
    return script


# --------------------------------------------------------------------------
# Diagnostico por consola:  python TwitchLite.pyw --test <canal>
# --------------------------------------------------------------------------
def _http_error_message(e):
    try:
        raw = e.read().decode("utf-8", "replace")
        err = json.loads(raw)
        return err.get("message") or err.get("error") or str(e), err
    except Exception:
        return str(e), {}


def _twitch_post_form(url, data):
    body = urllib.parse.urlencode(data).encode("utf-8")
    req = urllib.request.Request(
        url, data=body,
        headers={"User-Agent": USER_AGENT, "Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        msg, err = _http_error_message(e)
        code = err.get("error", "")
        raise TwitchLiteError(f"{code}: {msg}" if code else msg) from e


def twitch_validate_token(access):
    req = urllib.request.Request(
        "https://id.twitch.tv/oauth2/validate",
        headers={"Authorization": f"OAuth {access}", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def twitch_refresh_token(refresh, client_id=None, client_secret=""):
    data = {"client_id": client_id or CLIENT_ID,
            "grant_type": "refresh_token", "refresh_token": refresh}
    if client_secret:
        data["client_secret"] = client_secret
    return _twitch_post_form("https://id.twitch.tv/oauth2/token", data)


def twitch_helix(path, access, method="GET", body=None, client_id=None):
    # El Client-Id debe ser el de la app que emitió el token (si no: "do not match").
    headers = {"Client-Id": client_id or CLIENT_ID, "Authorization": f"Bearer {access}",
               "User-Agent": USER_AGENT}
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request("https://api.twitch.tv/helix/" + path,
                                 data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            payload = json.loads(r.read().decode("utf-8", "replace"))
    except urllib.error.HTTPError as e:
        msg, _err = _http_error_message(e)
        raise TwitchLiteError(msg) from e
    return payload.get("data", payload)


def twitch_user_id_by_login(login, access, client_id=None):
    data = twitch_helix(f"users?login={urllib.parse.quote(login)}", access, client_id=client_id)
    if isinstance(data, list) and data:
        return data[0].get("id")
    return None


def _parse_irc_line(line):
    line = line.rstrip("\r\n")
    tags = {}
    if line.startswith("@"):
        raw, _, line = line[1:].partition(" ")
        for part in raw.split(";"):
            k, _, v = part.partition("=")
            v = (v.replace("\\s", " ").replace("\\n", "\n")
                 .replace("\\:", ";").replace("\\\\", "\\"))
            tags[k] = v
    prefix = ""
    if line.startswith(":"):
        prefix, _, line = line[1:].partition(" ")
    trailing = ""
    if " :" in line:
        line, _, trailing = line.partition(" :")
    parts = line.split()
    return {"tags": tags, "prefix": prefix,
            "command": parts[0] if parts else "", "params": parts[1:],
            "text": trailing.strip(), "user": prefix.split("!")[0] if prefix else ""}


def _seven_tv_get(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT,
                                                "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def fetch_7tv_emote_map(broadcaster_id):
    mapping = {}
    try:
        g = _seven_tv_get(f"{SEVEN_TV_API}/emote-sets/global")
        for e in g.get("emotes") or []:
            if e.get("name") and e.get("id"):
                mapping[e["name"]] = ("7tv", e["id"])
    except Exception:
        pass
    if broadcaster_id:
        try:
            u = _seven_tv_get(f"{SEVEN_TV_API}/users/twitch/{broadcaster_id}")
            eset = u.get("emote_set") or {}
            set_id = eset.get("id") or u.get("emote_set_id")
            if set_id:
                s = _seven_tv_get(f"{SEVEN_TV_API}/emote-sets/{set_id}")
                for e in s.get("emotes") or []:
                    if e.get("name") and e.get("id"):
                        mapping[e["name"]] = ("7tv", e["id"])
        except Exception:
            pass
    return mapping



def _download_bytes(url, timeout=10):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _webp_first_frame_png(webp_bytes):
    try:
        import io
        from PIL import Image
        im = Image.open(io.BytesIO(webp_bytes))
        try:
            im.seek(0)
        except Exception:
            pass
        if im.mode not in ("RGBA", "RGB"):
            im = im.convert("RGBA")
        out = io.BytesIO()
        im.save(out, format="PNG")
        return out.getvalue()
    except Exception:
        return None


def _image_bytes_from_url(url):
    data = _download_bytes(url)
    if not data:
        return None
    if data[:3] == b"GIF" or data[:4] == b"\x89PNG":
        return data
    if data[:4] == b"RIFF":
        return _webp_first_frame_png(data)
    return data


def fetch_7tv_image_bytes(emote_id):
    # GIF directo si existe (Tk lo muestra sin Pillow). La mayoria de 7TV es WebP:
    # en ese caso se convierte el primer frame a PNG con Pillow (import perezoso).
    for ext in ("1x.gif", "1x.webp"):
        try:
            data = _image_bytes_from_url(f"https://cdn.7tv.app/emote/{emote_id}/{ext}")
            if data:
                return data
        except Exception:
            continue
    return None


def fetch_bttv_emote_map(broadcaster_id):
    mapping = {}
    try:
        data = _seven_tv_get("https://api.betterttv.net/3/cached/emotes/global")
        for e in data or []:
            if e.get("code") and e.get("id"):
                mapping[e["code"]] = ("bttv", e["id"])
    except Exception:
        pass
    if broadcaster_id:
        try:
            u = _seven_tv_get(f"https://api.betterttv.net/3/cached/users/twitch/{broadcaster_id}")
            for key in ("channelEmotes", "sharedEmotes"):
                for e in u.get(key) or []:
                    if e.get("code") and e.get("id"):
                        mapping[e["code"]] = ("bttv", e["id"])
        except Exception:
            pass
    return mapping


def fetch_ffz_emote_map(login):
    mapping = {}

    def add_set(obj):
        for e in (obj or {}).get("emoticons") or []:
            if e.get("name") and e.get("id") is not None:
                mapping[e["name"]] = ("ffz", str(e["id"]))

    try:
        add_set(_seven_tv_get("https://api.frankerfacez.com/v1/set/3").get("set"))
    except Exception:
        pass
    if login:
        try:
            room = _seven_tv_get(
                f"https://api.frankerfacez.com/v1/room/{urllib.parse.quote(login)}")
            for sid, sobj in (room.get("sets") or {}).items():
                if isinstance(sobj, dict) and sobj.get("emoticons"):
                    add_set(sobj)
                else:
                    try:
                        add_set(_seven_tv_get(
                            f"https://api.frankerfacez.com/v1/set/{sid}").get("set"))
                    except Exception:
                        pass
        except Exception:
            pass
    return mapping


def fetch_emote_image(spec):
    try:
        source, eid = spec
    except Exception:
        source, eid = "7tv", spec
    try:
        if source == "bttv":
            for ext in ("1x.png", "1x.webp"):
                try:
                    data = _image_bytes_from_url(f"https://cdn.betterttv.net/emote/{eid}/{ext}")
                    if data:
                        return data
                except Exception:
                    continue
            return None
        if source == "ffz":
            return _image_bytes_from_url(f"https://cdn.frankerfacez.com/emoticon/{eid}/1")
        if source == "twitch":
            return _image_bytes_from_url(
                f"https://static-cdn.jtvnw.net/emoticons/v2/{eid}/default/dark/1.0")
        return fetch_7tv_image_bytes(eid)
    except Exception:
        return None

def run_test(channel):
    channel = normalize_channel(channel)
    if not channel:
        print("Uso: TwitchLite.pyw --test <canal>")
        return 2
    kind, path = find_player()
    print(f"Reproductor: {kind} -> {path}")
    print(f"Streamlink : {streamlink_prefix()}")
    try:
        variants = _fetch_master_variants(channel)
    except ChannelOffline as e:
        print(f"OFFLINE: {e}")
        return 1
    except TwitchLiteError as e:
        print(f"ERROR: {e}")
        return 1
    for v in variants:
        print(f"  {v['id']:22s} {v['width']}x{v['height']} @{v['fps']:.0f}fps bw={v['bandwidth']}")
    chosen = _choose_variant(variants, None)
    print(f"Elegida (mejor): {chosen['id']} -> {chosen['url'][:100]}...")
    print("TEST OK")
    return 0


def main():
    if len(sys.argv) == 3 and sys.argv[1] == "--smoke-overlay":
        from overlay_smoke import run
        run(sys.argv[2],find_player()[1])
        return
    if len(sys.argv) == 3 and sys.argv[1] == "--smoke-ui":
        build_gui(smoke_output=sys.argv[2])
        return
    # Lanzador interno de Streamlink cuando corremos como .exe portable:
    # la propia GUI nos invoca como `TwitchLite.exe -m streamlink ...`
    if getattr(sys, "frozen", False) and len(sys.argv) > 2 and sys.argv[1] == "-m" and sys.argv[2] == "streamlink":
        sys.argv = [sys.argv[0]] + sys.argv[3:]
        from streamlink_cli.main import main as _sl_main
        _sl_main()
        return
    if "--check-update" in sys.argv:
        idx = sys.argv.index("--check-update")
        url = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else UPDATE_URL_DEFAULT
        try:
            manifest, newer = check_for_update(url)
            print(f"Actual: {APP_VERSION} / Disponible: {manifest.get('version')}")
            print("UPDATE AVAILABLE" if newer else "UP TO DATE")
            sys.exit(0)
        except Exception as e:
            print(f"ERROR: {e}")
            sys.exit(1)
    if "--test" in sys.argv:
        idx = sys.argv.index("--test")
        channel = sys.argv[idx + 1] if idx + 1 < len(sys.argv) else ""
        sys.exit(run_test(channel))
    # Uso: TwitchLite.pyw calco3000   -> abre la ventana y reproduce ese canal
    autoplay = normalize_channel(sys.argv[1]) if len(sys.argv) > 1 else None
    if len(sys.argv) > 1 and not autoplay:
        build_gui()
        return
    if autoplay:
        # build_gui lee el canal del entry; lo precargamos via config rapida
        cfg = load_config()
        cfg["last_channel"] = autoplay
        save_config(cfg)
    build_gui(autoplay=autoplay, start_overlay="--overlay-chat" in sys.argv[2:])


if __name__ == "__main__":
    main()
