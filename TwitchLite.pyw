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
import subprocess
import sys
import threading
import time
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
APP_VERSION = "1.2.8"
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


def find_player():
    """Devuelve ('mpv'|'vlc', ruta) o (None, None)."""
    mpv = shutil.which("mpv")
    candidates = [
        mpv,
        r"C:\Program Files\MPV Player\mpv.exe",
        r"C:\Program Files (x86)\MPV Player\mpv.exe",
        str(Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "mpv" / "mpv.exe"),
        str(APP_DIR / "mpv" / "mpv.exe"),
        str(APP_DIR / "mpv.exe"),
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
def _gql_playback_token(channel):
    body = json.dumps([{
        "operationName": "PlaybackAccessToken",
        "extensions": {"persistedQuery": {"version": 1, "sha256Hash": PLAYBACK_TOKEN_HASH}},
        "variables": {
            "isLive": True, "login": channel, "isVod": False, "vodID": "",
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
        tok = data[0]["data"]["streamPlaybackAccessToken"]
    except Exception:
        raise TwitchLiteError("Respuesta inesperada de Twitch. Prueba el modo Streamlink (instalar.bat).")
    if not tok:
        raise ChannelOffline(f"«{channel}» no esta en directo ahora (o no existe).")
    return tok["signature"], tok["value"]


def _fetch_master_variants(channel):
    sig, token = _gql_playback_token(channel)
    params = {
        "platform": "web",
        "p": str(random.randint(0, 999999)),
        "allow_source": "true",
        "allow_audio_only": "true",
        "playlist_include_framerate": "true",
        "multigroup_video": "true",
        "supported_codecs": "h264",
        "sig": sig,
        "token": token,
        "fast_bread": "True",
    }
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
def build_gui(autoplay=None):
    import tkinter as tk
    from tkinter import messagebox, ttk

    cfg = load_config()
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
    root.title("TwitchLite - Twitch ligero, sin navegador")
    root.geometry("560x440")
    root.minsize(480, 380)
    root.configure(bg="#0e0e10")

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
        style.configure("Treeview", background="#1f1f23", fieldbackground="#1f1f23",
                        foreground="#d7d7de", rowheight=72, borderwidth=0)
        style.configure("Treeview.Heading", background="#26262c", foreground="#efeff1")
        style.map("Treeview", background=[("selected", "#9146ff")],
                  foreground=[("selected", "white")])
    except Exception:
        pass

    events = queue.Queue()
    state = {"proc": None, "playing": False, "stopping": False, "channel": None,
             "yt_results": [], "yt_gen": 0, "thumb_cache": {}, "yt_iids": {},
             "yt_queue": [], "yt_login_running": False, "updating": False}

    # --- Cabecera ---
    tk.Label(root, text="TwitchLite", fg="#a970ff", bg="#0e0e10",
             font=("Segoe UI", 20, "bold")).pack(anchor="w", padx=16, pady=(12, 0))
    tk.Label(root, text="Escribe un canal y a reproducir. Sin navegador y con el minimo consumo.",
             fg="#adadb8", bg="#0e0e10", font=("Segoe UI", 9)).pack(anchor="w", padx=16)

    # --- Modo Twitch / YouTube ---
    mode_var = tk.StringVar(value="twitch")
    mode_row = tk.Frame(root, bg="#0e0e10")
    mode_row.pack(fill="x", padx=16, pady=(10, 0))
    btn_mode_twitch = tk.Button(mode_row, text="Twitch", fg="white", bg="#9146ff",
                                activebackground="#772ce8", activeforeground="white",
                                relief="flat", font=("Segoe UI", 10, "bold"), padx=14, pady=4, cursor="hand2")
    btn_mode_twitch.pack(side="left")
    btn_mode_yt = tk.Button(mode_row, text="YouTube", fg="#efeff1", bg="#2f2f35",
                            activebackground="#3d3d46", activeforeground="white",
                            relief="flat", font=("Segoe UI", 10, "bold"), padx=14, pady=4, cursor="hand2")
    btn_mode_yt.pack(side="left", padx=(8, 0))

    # --- Fila canal ---
    frm = tk.Frame(root, bg="#0e0e10")
    frm.pack(fill="x", padx=16, pady=(12, 0))
    channel_label = tk.Label(frm, text="Canal de Twitch:", fg="#efeff1", bg="#0e0e10",
                             font=("Segoe UI", 10, "bold"))
    channel_label.pack(anchor="w")
    channel_var = tk.StringVar(value=cfg.get("last_channel", ""))
    channel_box = ttk.Combobox(frm, textvariable=channel_var, values=history,
                               font=("Segoe UI", 11), width=48)
    channel_box.pack(fill="x", pady=(4, 0))
    channel_box.focus_set()
    hint_label = tk.Label(root, text="Vale el nombre (calco3000), @calco3000 o la URL completa (twitch.tv/calco3000).",
                          fg="#7c7c85", bg="#0e0e10", font=("Segoe UI", 8))
    hint_label.pack(anchor="w", padx=16)

    # --- Fila calidad ---
    frm2 = tk.Frame(root, bg="#0e0e10")
    frm2.pack(fill="x", padx=16, pady=(8, 0))
    tk.Label(frm2, text="Calidad:", fg="#efeff1", bg="#0e0e10",
             font=("Segoe UI", 10, "bold")).pack(anchor="w")
    quality_var = tk.StringVar(value=last_quality)
    ttk.Combobox(frm2, textvariable=quality_var, state="readonly",
                 values=[q[0] for q in QUALITIES], font=("Segoe UI", 11), width=30).pack(anchor="w", pady=(4, 0))

    # --- Botones ---
    btn_row = tk.Frame(root, bg="#0e0e10")
    btn_row.pack(fill="x", padx=16, pady=(14, 0))
    play_btn = tk.Button(btn_row, text="▶  Reproducir", fg="white", bg="#9146ff",
                         activebackground="#772ce8", activeforeground="white",
                         relief="flat", font=("Segoe UI", 11, "bold"), padx=18, pady=6, cursor="hand2")
    play_btn.pack(side="left")
    stop_btn = tk.Button(btn_row, text="■  Detener", fg="#efeff1", bg="#2f2f35",
                         activebackground="#3d3d46", activeforeground="white",
                         relief="flat", font=("Segoe UI", 11, "bold"), padx=18, pady=6,
                         cursor="hand2", state="disabled")
    stop_btn.pack(side="left", padx=(8, 0))
    tk.Button(btn_row, text="Abrir en Twitch ↗", fg="#adadb8", bg="#18181b",
              activebackground="#26262c", activeforeground="white", relief="flat",
              font=("Segoe UI", 9), padx=10, pady=7, cursor="hand2",
              command=lambda: webbrowser.open(
                  f"https://twitch.tv/{state['channel'] or channel_var.get().strip()}")
              if normalize_channel(channel_var.get()) else None).pack(side="right")
    update_btn = tk.Button(btn_row, text="⟳ Actualizar", fg="#adadb8", bg="#18181b",
                           activebackground="#26262c", activeforeground="white", relief="flat",
                           font=("Segoe UI", 9), padx=10, pady=7, cursor="hand2")
    update_btn.pack(side="right", padx=(0, 8))

    # --- Estado y modo ---
    status_var = tk.StringVar(value="Listo.")
    tk.Label(root, textvariable=status_var, fg="#a970ff", bg="#0e0e10",
             font=("Segoe UI", 10, "bold")).pack(anchor="w", padx=16, pady=(12, 0))
    mode_label = tk.Label(root, text=mode_text, fg="#7c7c85", bg="#0e0e10",
                          font=("Segoe UI", 8))
    mode_label.pack(anchor="w", padx=16)

    # --- Registro ---
    tk.Label(root, text="Registro:", fg="#adadb8", bg="#0e0e10",
             font=("Segoe UI", 9, "bold")).pack(anchor="w", padx=16, pady=(10, 2))
    log_box = tk.Text(root, height=8, bg="#18181b", fg="#d7d7de", insertbackground="#d7d7de",
                      relief="flat", font=("Consolas", 8), state="disabled", wrap="word")
    log_box.pack(fill="both", expand=True, padx=16)

    # --- YouTube: fila de cuenta/suscripciones + resultados (se muestran en modo YouTube) ---
    yt_sub_row = tk.Frame(root, bg="#0e0e10")
    btn_yt_connect = tk.Button(yt_sub_row, text="Conectar YouTube", fg="white", bg="#9146ff",
                               activebackground="#772ce8", activeforeground="white",
                               relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=5, cursor="hand2")
    btn_yt_connect.pack(side="left")
    btn_yt_subs = tk.Button(yt_sub_row, text="Mis suscripciones", fg="#efeff1", bg="#2f2f35",
                            activebackground="#3d3d46", activeforeground="white",
                            relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=5, cursor="hand2")
    btn_yt_subs.pack(side="left", padx=(8, 0))
    btn_yt_sugg = tk.Button(yt_sub_row, text="Sugerencias", fg="#efeff1", bg="#2f2f35",
                            activebackground="#3d3d46", activeforeground="white",
                            relief="flat", font=("Segoe UI", 9, "bold"), padx=12, pady=5, cursor="hand2")
    btn_yt_sugg.pack(side="left", padx=(8, 0))
    yt_list_frame = tk.Frame(root, bg="#0e0e10")
    yt_list = ttk.Treeview(yt_list_frame, columns=("title",), show="tree headings",
                           height=6, selectmode="browse")
    yt_list.heading("#0", text="Video")
    yt_list.column("#0", stretch=True, minwidth=200)
    yt_scroll = ttk.Scrollbar(yt_list_frame, orient="vertical", command=yt_list.yview)
    yt_list.configure(yscrollcommand=yt_scroll.set)
    yt_scroll.pack(side="right", fill="y")
    yt_list.pack(side="left", fill="both", expand=True)

    tk.Label(root, text="Ayuda: doble clic en el historial para reproducir · Enter para reproducir · "
                        "en el video: espacio=pausa, f=pantalla completa, q=salir, m=silencio",
             fg="#5c5c66", bg="#0e0e10", font=("Segoe UI", 8),
             wraplength=520, justify="left").pack(anchor="w", padx=16, pady=(6, 10))

    # --- Registro de actividad ---
    def log(msg):
        log_box.configure(state="normal")
        log_box.insert("end", msg + "\n")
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

    def waiter_thread(proc, label):
        code = proc.wait()
        events.put(("ended", (label, code)))

    def start_process(cmd, label):
        kwargs = dict(
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
        )
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(cmd, **kwargs)
        state["proc"] = proc
        state["playing"] = True
        state["stopping"] = False
        threading.Thread(target=reader_thread, args=(proc,), daemon=True).start()
        threading.Thread(target=waiter_thread, args=(proc, label), daemon=True).start()
        play_btn.configure(state="disabled")
        stop_btn.configure(state="normal")
        return proc

    def play_streamlink(channel, quality_label, sl_chain):
        if HEADLESS:
            extra = "--vo=null --ao=null --really-quiet --no-config"
        else:
            extra = "--no-config --hwdec=auto --cache-secs=2"
        cmd = sl_prefix + [
            "--player", player_path,
            "--player-args", extra,
            "--twitch-low-latency",
            f"https://twitch.tv/{channel}",
            sl_chain,
        ]
        log("Streamlink + " + player_kind + ": filtrando anuncios y reproduciendo...")
        start_process(cmd, channel)

    def play_direct(channel, quality_label, target_height):
        variants = _fetch_master_variants(channel)  # puede lanzar excepciones
        chosen = _choose_variant(variants, target_height)
        log(f"Modo directo: {chosen['name']} "
            f"({chosen['width']}x{chosen['height']}, {chosen['fps']:.0f} fps)")
        log("Aviso: en modo directo Twitch puede insertar anuncios en algunos canales.")
        if player_kind != "mpv":
            raise TwitchLiteError("El modo directo necesita mpv. Ejecuta instalar.bat.")
        cmd = [player_path, "--no-config", "--hwdec=auto", "--cache=yes", "--cache-secs=2",
               f"--title=TwitchLite - {channel}",
               "--http-header-fields=Referer: https://player.twitch.tv,Origin: https://player.twitch.tv"]
        if HEADLESS:
            cmd += ["--vo=null", "--ao=null"]
        cmd.append(chosen["url"])
        start_process(cmd, channel)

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

    def set_mode(m):
        mode_var.set(m)
        is_yt = m == "youtube"
        btn_mode_twitch.configure(bg="#9146ff" if not is_yt else "#2f2f35",
                                  fg="white" if not is_yt else "#efeff1")
        btn_mode_yt.configure(bg="#9146ff" if is_yt else "#2f2f35",
                              fg="white" if is_yt else "#efeff1")
        channel_label.configure(
            text="Buscar en YouTube o pegar link:" if is_yt else "Canal de Twitch:")
        hint_label.configure(
            text="Escribe una busqueda y Enter, o pega un link de YouTube. Doble clic en un resultado para verlo."
            if is_yt else
            "Vale el nombre (calco3000), @calco3000 o la URL completa (twitch.tv/calco3000).")
        mode_label.configure(
            text="Modo YouTube: yt-dlp + mpv · Conectar para suscripciones y sugerencias reales"
            if is_yt else mode_text)
        if is_yt:
            yt_sub_row.pack(fill="x", padx=16, pady=(8, 0), before=log_box)
            yt_list_frame.pack(fill="x", padx=16, pady=(6, 0), before=log_box)
        else:
            yt_sub_row.pack_forget()
            yt_list_frame.pack_forget()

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

    def request_thumbnails(results):
        items = [{"id": r.get("id"), "url": r.get("thumb")}
                 for r in results[:24] if r.get("id") and r.get("thumb")]
        if not items:
            return

        def worker():
            code = r'''
import sys, json, base64, io, urllib.request
from PIL import Image
items = json.loads(sys.stdin.read())
for it in items:
    try:
        req = urllib.request.Request(it["url"], headers={"User-Agent": "Mozilla/5.0"})
        data = urllib.request.urlopen(req, timeout=15).read()
        im = Image.open(io.BytesIO(data)).convert("RGB")
        im.thumbnail((112, 63), Image.LANCZOS)
        buf = io.BytesIO()
        im.save(buf, format="PNG")
        print(json.dumps({"id": it["id"], "png": base64.b64encode(buf.getvalue()).decode()}), flush=True)
    except Exception as e:
        print(json.dumps({"id": it["id"], "error": str(e)}), flush=True)
'''
            try:
                proc = subprocess.run([sys.executable, "-c", code],
                                      input=json.dumps(items), capture_output=True,
                                      text=True, timeout=90)
            except Exception:
                return
            for line in (proc.stdout or "").splitlines():
                try:
                    d = json.loads(line)
                except Exception:
                    continue
                if d.get("png"):
                    events.put(("thumb", (d.get("id"), d["png"])))

        threading.Thread(target=worker, daemon=True).start()

    def load_yt_suggestions():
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

    def play_youtube_id(video_id, queue=None):
        if state["playing"]:
            set_status("Detene la reproduccion actual primero (boton Detener).")
            return
        if player_kind != "mpv":
            messagebox.showerror("TwitchLite", "YouTube en PC necesita mpv. Ejecuta instalar.bat.")
            return
        state["yt_queue"] = list(queue or [])
        quality_label = quality_var.get()
        set_status("Resolviendo video de YouTube...")
        log(f"--- YouTube {video_id} · {quality_label} ---")

        def worker():
            try:
                urls = yt_resolve_urls(video_id, quality_label)
                cmd = [player_path, "--no-config", "--hwdec=auto"]
                if HEADLESS:
                    cmd += ["--vo=null", "--ao=null"]
                if len(urls) >= 2:
                    cmd += [urls[0], f"--audio-file={urls[1]}"]
                elif urls:
                    cmd += [urls[0]]
                else:
                    raise TwitchLiteError("yt-dlp no devolvio URLs para este video")
                state["channel"] = None
                start_process(cmd, f"YouTube {video_id}")
                events.put(("status", f"YouTube: {video_id}"))
            except Exception as e:
                events.put(("error", f"YouTube: {e}"))

        threading.Thread(target=worker, daemon=True).start()

    def play_youtube_from_entry():
        text = channel_var.get().strip()
        if not text:
            messagebox.showwarning("TwitchLite", "Escribe una busqueda o pega un link de YouTube.")
            return
        vid = extract_yt_id(text)
        if vid and "list=" in text:
            # Playlist/Mix real: mpv + yt-dlp avanza solo entre videos de la lista.
            if state["playing"]:
                set_status("Detene la reproduccion actual primero (boton Detener).")
                return
            if player_kind != "mpv":
                messagebox.showerror("TwitchLite", "YouTube en PC necesita mpv. Ejecuta instalar.bat.")
                return
            fmt = _YT_FORMATS.get(quality_var.get(), _YT_FORMATS["Mejor (automatico)"])
            cmd = [player_path, "--no-config", "--hwdec=auto", f"--ytdl-format={fmt}"]
            if HEADLESS:
                cmd += ["--vo=null", "--ao=null"]
            cmd += [text]
            state["channel"] = None
            state["yt_queue"] = []
            set_status("Reproduciendo playlist de YouTube...")
            log("--- YouTube playlist (mpv avanza solo) ---")
            start_process(cmd, "YouTube playlist")
            return
        if vid:
            play_youtube_id(vid)
        else:
            search_youtube(text)

    def on_play():
        if mode_var.get() == "youtube":
            play_youtube_from_entry()
            return
        channel = normalize_channel(channel_var.get())
        if not channel:
            messagebox.showwarning(
                "TwitchLite",
                "Escribe un nombre de canal valido.\n"
                "Ejemplo: calco3000  (o pega la URL twitch.tv/calco3000)")
            channel_box.focus_set()
            return
        if state["playing"]:
            return
        quality_label = quality_var.get()
        sl_chain = next(q[1] for q in QUALITIES if q[0] == quality_label)
        target = next(q[2] for q in QUALITIES if q[0] == quality_label)
        state["channel"] = channel
        state["yt_queue"] = []
        remember(channel, quality_label)
        set_status(f"Conectando con {channel}...")
        log(f"--- {channel} · {quality_label} ---")
        threading.Thread(
            target=play_worker, args=(channel, quality_label, sl_chain, target),
            daemon=True).start()

    def on_stop():
        state["yt_queue"] = []
        if state["proc"] is not None:
            state["stopping"] = True
            set_status("Deteniendo...")
            kill_tree(state["proc"])

    def on_close():
        if state["proc"] is not None:
            kill_tree(state["proc"])
        root.destroy()

    def _drain_events_impl():
        try:
            while True:
                kind, payload = events.get_nowait()
                if kind == "log":
                    # Streamlink emite mucho ruido util: recortamos lineas vacias/largas
                    if len(payload) < 500:
                        log(payload)
                elif kind == "status":
                    set_status(payload)
                elif kind == "error":
                    state["playing"] = False
                    state["proc"] = None
                    set_status("Error.")
                    log("ERROR: " + payload)
                    play_btn.configure(state="normal")
                    stop_btn.configure(state="disabled")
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
                    load_yt_subscriptions()
                elif kind == "yt_results":
                    results, label_text = payload[0], payload[1]
                    gen = payload[2] if len(payload) > 2 else None
                    if gen is not None and gen != state.get("yt_gen"):
                        continue  # respuesta vieja: una busqueda mas nueva ya la reemplazo
                    state["yt_results"] = results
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
                    vid, png_b64 = payload
                    try:
                        img = tk.PhotoImage(data=base64.b64decode(png_b64))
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
                elif kind == "yt_login_idle":
                    state["yt_login_running"] = False
                elif kind == "update_idle":
                    state["updating"] = False
                elif kind == "ended":
                    label, code = payload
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
                        state["stopping"] = False
                        play_btn.configure(state="normal")
                        stop_btn.configure(state="disabled")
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
            try:
                root.after(120, drain_events)
            except Exception:
                pass

    play_btn.configure(command=on_play)
    stop_btn.configure(command=on_stop)
    update_btn.configure(command=on_update)
    btn_mode_twitch.configure(command=lambda: set_mode("twitch"))
    btn_mode_yt.configure(command=lambda: set_mode("youtube"))
    btn_yt_connect.configure(command=on_yt_connect)
    btn_yt_subs.configure(command=load_yt_subscriptions)
    btn_yt_sugg.configure(command=load_yt_suggestions)

    def on_yt_double(_e):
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
        if mode_var.get() == "youtube":
            return
        sel = channel_box.get()
        if normalize_channel(sel):
            on_play()
    channel_box.bind("<Double-Button-1>", on_history_double)

    root.protocol("WM_DELETE_WINDOW", on_close)
    update_yt_button()
    root.after(120, drain_events)
    if autoplay:
        root.after(400, on_play)
    if not player_kind:
        log("No se encontro mpv/VLC. Ejecuta instalar.bat (instala mpv y Streamlink).")
    elif not sl_prefix:
        log("Streamlink no encontrado: se usara el modo directo (puede tener anuncios). "
            "Ejecuta instalar.bat para activar el filtro de anuncios.")
    else:
        log("Listo: Streamlink + " + player_kind + " (filtrara los anuncios).")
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


def yt_resolve_urls(video_id, quality_label):
    prefix = find_ytdlp()
    if not prefix:
        raise TwitchLiteError("Falta yt-dlp: ejecuta instalar.bat (instala streamlink + yt-dlp)")
    fmt = _YT_FORMATS.get(quality_label, _YT_FORMATS["Mejor (automatico)"])
    url = f"https://www.youtube.com/watch?v={video_id}"
    proc = subprocess.run(
        prefix + ["-g", "--no-warnings", "--format", fmt, url],
        capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()[-3:]
        raise TwitchLiteError("yt-dlp: " + " | ".join(tail))
    return [ln.strip() for ln in (proc.stdout or "").splitlines() if ln.strip().startswith("http")]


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
    build_gui(autoplay=autoplay)


if __name__ == "__main__":
    main()
