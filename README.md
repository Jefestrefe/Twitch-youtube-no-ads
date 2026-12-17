# TwitchLite — Twitch ligero para PC, sin navegador

Reproductor de escritorio para ver Twitch **sin abrir el navegador**,
con el menor consumo de RAM posible y **sin anuncios** en su modo principal.

> Medido en esta PC reproduciendo un directo en calidad máxima (ventana abierta):
> interfaz ~37 MB · Streamlink (lanzador + su `python.exe`) ~66 MB · mpv ~168 MB
> → **~270 MB en total**.
> CPU durante la reproducción: ~9 % de **un** núcleo (≈0,8 % de la PC completa
> de 12 hilos), casi todo en mpv; la decodificación va por GPU (`--hwdec=auto`).
> (Una pestaña de Twitch en Chrome suele pasar de 600 MB solo ella.)

## Instalación (una sola vez)

1. Doble clic en **`instalar.bat`**. Instala:
   - **Streamlink** vía `pip` → resuelve el stream y **filtra los segmentos de anuncios**.
   - **mpv** vía `winget` (`shinchiro.mpv`) → reproductor ligero con aceleración por hardware.
2. Requisitos: Windows 10/11 y Python 3.10+ (python.org, marcando *Add Python to PATH*).

Si `instalar.bat` no puede instalar mpv, descárgalo desde <https://mpv.io> y vuelve a ejecutarlo.

## Uso

- Doble clic en **`Iniciar_TwitchLite.bat`** (o en el acceso directo **TwitchLite** del Escritorio).
- Escribe el nombre del canal — `calco3000`, `@calco3000` o `twitch.tv/calco3000` — y pulsa **▶ Reproducir** (o Enter).
- Elige la calidad: mejor automática, 1080p60, 720p60, **480p/360p para ahorrar aún más** o **solo audio** (ideal para escuchar directos y gastar casi nada).
- Tus últimos canales quedan en el desplegable: doble clic para reproducirlos al instante.
- **■ Detener** cierra el reproductor. La ventana principal se puede cerrar sin dejar procesos colgados.
- En la sección Twitch también puedes pegar un **link de VOD** (`twitch.tv/videos/...`, con `t=1h30m` si quieres empezar en un punto concreto): se reproduce con Streamlink (o en modo directo) igual que un directo, y respeta la marca de tiempo.
- Con la casilla **Barra de progreso en VOD** activada, el VOD se reproduce en modo directo con la barra deslizable de mpv para adelantar/retroceder a cualquier punto — a cambio, Twitch puede insertar anuncios en modo directo. Sin esa casilla, por Streamlink no se puede buscar más allá de lo ya descargado (la tubería es secuencial) y se mantiene el modo sin anuncios.
- **↻ Actualizar stream** reconecta la reproducción actual (en directos va al borde en vivo; sirve también tras pausar mucho rato un directo de YouTube).
- **Velocidad** 1x/1.25x/1.5x/2x: a 2x alcanzas el borde en vivo en la mitad del delay acumulado, y al llegar (primer corte por falta de caché) la velocidad vuelve sola a 1x para seguir con delay mínimo. **Latencia mínima en Twitch** (casilla, solo en la sección Twitch): borde en vivo 1 y caché de 1 s — menos delay, más riesgo de cortes.
- **Compresor de audio** (general): nivelado tipo DynamicsCompressorNode de 7TV aplicado por mpv. **Aceleración por hardware** (general): apagada, mpv decodifica con la CPU.
- Los botones **Twitch / YouTube** de la izquierda cambian de sección; cada una muestra solo sus opciones (las generales —calidad, velocidad, compresor, aceleración— quedan en ambas).
- También puedes crear un acceso directo con argumento para abrir un canal concreto:
  `pythonw TwitchLite.pyw calco3000`

### Controles dentro del video (mpv)
| Tecla | Acción |
|---|---|
| `Espacio` | Pausar / reanudar |
| `f` | Pantalla completa |
| `m` | Silencio |
| `←` / `→` | Retroceder / adelantar 5 s |
| `q` | Salir del reproductor |

## ¿Sin anuncios? Cómo funciona (y sus límites)

- **Modo sin anuncios (el habitual):** si Streamlink está instalado, la app lo usa y
  Streamlink descarta los segmentos de publicidad que Twitch inserta en el HLS
  (en el registro verás `Will skip ad segments`). mpv solo recibe el directo.
- **Modo directo (reserva):** si Streamlink no está, la app pide el token a la API
  pública de Twitch y le da la URL del stream a mpv. Funciona sin instalar nada más,
  pero **en este modo Twitch sí puede insertar anuncios en algunos canales partner**
  (es el servidor quien los mete). Para evitarlos usa el modo Streamlink
  (`instalar.bat`) o ten en cuenta que **Turbo** y las **suscripciones** eliminan los
  anuncios del servidor de forma legítima.
- Nada de esto es garantía eterna: Twitch cambia su API de vez en cuando. Si un día
  deja de funcionar, actualiza con `python -m pip install -U streamlink` y reintenta.

## Sin navegador, cuenta opcional

- El video se reproduce en mpv; **no necesitas abrir Chrome/Edge/Firefox** para mirar videos.
- **Conectar Twitch** (opcional): la app te pide el Client-ID/Secret de tu propia app en
  `dev.twitch.tv/console` (Redirect URI: `http://localhost:17533`) y guarda los tokens
  solo en `twitchlite_config.json` de esta carpeta. Con sesión puedes ver **Seguidos en
  vivo** y abrir el chat del canal actual.
- **Chat en vivo** (opcional, apagado por defecto): ventana de chat con emotes de 7TV,
  BTTV, FFZ y nativos de Twitch. Si tienes insignia de moderador en el canal, también
  están `/ban usuario` y `/timeout usuario segundos`. Sin cuenta, el chat entra anónimo
  en modo de solo lectura.
- Sin cuenta todo lo demás funciona igual: escribes un canal y a reproducir. La ventana
  principal recuerda su tamaño entre sesiones.

## Solución de problemas

| Problema | Solución |
|---|---|
| «No se encontró ni mpv ni VLC» | Ejecuta `instalar.bat` (o instala mpv/VLC manualmente). |
| «no está en directo ahora» | El canal está offline o el nombre no existe. Prueba otro canal. |
| Se ve pero con anuncios | Estás en modo directo: ejecuta `instalar.bat` para activar el filtro de Streamlink. |
| Error al pedir el token | Twitch rotó su Client-ID/hash: `python -m pip install -U streamlink` y/o usa el modo Streamlink. |
| Forzar el modo directo (diagnóstico) | `set TWITCHLITE_FORCE_DIRECT=1` antes de iniciar (salta Streamlink, usa solo mpv). |
| Comprobar el modo directo por consola | `python TwitchLite.pyw --test calco3000` (lista calidades y elige la mejor). |

## YouTube en TwitchLite (PC)

En la ventana, botón **YouTube** arriba de todo:

- Escribe una búsqueda (Enter) o pega un link/id de video → doble clic en un resultado para reproducirlo con mpv (pantalla completa igual). El selector de calidad elige el formato (hasta solo audio).
- yt-dlp corre como proceso externo solo al resolver (**pico transitorio ~70 MB por 2–3 s**); en régimen no suma RAM permanente (el mismo mpv de Twitch). `instalar.bat` ya lo instala junto a Streamlink.
- Si pegas un link con marca de tiempo (`t=1m30s`), arranca en ese punto. Los directos de YouTube arrancan rápido: mpv resuelve con yt-dlp igual que las playlists (con URLs sueltas tardaban 12–28 s pegados).
- **Conectar YouTube** (con tu Client-ID/Secret de TV; ver la guía de Google en el README de TwitchMovil): muestra un código para `google.com/device`; después, **Mis suscripciones** carga los últimos videos de tus canales reales (API oficial). Los tokens quedan en `twitchlite_config.json` de esta carpeta: no lo compartas.

## Actualizar TwitchLite

Botón **⟳ Actualizar** en la ventana: consulta el servidor local de actualizaciones
(`http://127.0.0.1:8777/pc/latest.json`, ver `2_servir_actualizaciones.bat` de TwitchMovil),
descarga la versión nueva, verifica su SHA-256, guarda backup `.bak`, reemplaza el archivo y se reinicia solo.
Por consola: `python TwitchLite.pyw --check-update` (solo consulta, no aplica nada).

**Edición portable (`TwitchLite.exe`):** el mismo botón ⟳ se auto-actualiza desde **GitHub Releases**: consulta la última release del repo configurado (`github_repo` en el config, formato `usuario/repo`), baja `TwitchLitePortable.zip`, verifica su SHA-256 y un helper la aplica conservando tu `twitchlite_config.json`, reabriendo la app sola. Los assets de release (`latest.json` + `TwitchLitePortable.zip` + `TwitchMovil.apk`) se generan con `publicar_actualizacion.py`.

## Desinstalar

1. Borra la carpeta `twitch-lite` y el acceso directo del Escritorio.
2. Opcional: `python -m pip uninstall streamlink` · `winget uninstall --id shinchiro.mpv -e`.

## Archivos

| Archivo | Para qué |
|---|---|
| `TwitchLite.pyw` | La app (Tkinter + stdlib; Streamlink es opcional). |
| `Iniciar_TwitchLite.bat` | Lanzarla sin ventana de consola. |
| `instalar.bat` | Instala/actualiza Streamlink y mpv. |
| `twitchlite_config.json` | Se crea sola: guarda historial y última calidad. |
