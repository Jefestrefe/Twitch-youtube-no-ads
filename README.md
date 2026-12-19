# Twitch-Lite

Reproductor de escritorio para Twitch y YouTube en Windows 10/11, con mpv y sin tener que dejar abierto el navegador.

## Descargas

**[Descargar Twitch-Lite 0.6.8 para Windows (ZIP portable)](https://github.com/Jefestrefe/Twitch-youtube-no-ads/releases/download/v0.6.8/TwitchLitePortable.zip)** · [Notas de la versión](https://github.com/Jefestrefe/Twitch-youtube-no-ads/releases/tag/v0.6.8)

Extrae el ZIP completo y abre **TwitchLite.exe**. No necesitas instalador ni Python. Si Windows indica que el ejecutable no está firmado, comprueba el SHA-256 publicado en las notas.

**Android: [descargar el APK histórico de v0.5.9](https://github.com/Jefestrefe/Twitch-youtube-no-ads/releases/download/v0.5.9/TwitchMovil.apk).** No hay APK en 0.6.8 porque el rediseño completo de Android sigue pendiente. El enlace genérico de APK de la última versión ya no se sirve; usa el enlace histórico. La actualización automática de Android no está admitida mientras se prepara el rediseño.

## Uso

- Pega un enlace de Twitch o YouTube, o escribe el nombre de un canal de Twitch. Para buscar un título o artista en YouTube, usa la opción explícita del mismo campo.
- **Mejor (automático)** es la calidad inicial. Cambia entre **1× y 2×** desde la pantalla principal. En un directo, 2× puede recuperar retraso, pero no adelantar la emisión.
- Al cambiar de video, la app verifica que el nuevo avance antes de cerrar el anterior. Si no se puede reproducir o vence la espera de 15 segundos, el video anterior sigue.
- **Chat sobre el video** es opcional para los directos de Twitch en mpv. Arrastra y redimensiona el chat desde sus tiradores. En **Opciones de chat**, ajusta tamaño, opacidad, paso de clics y negrita del overlay, o abre **Chat en vivo** por separado. Ambos chats inician apagados. Los emotes de Twitch, 7TV, BetterTTV y FrankerFaceZ se muestran estáticos.
- El chat de Twitch puede leerse sin iniciar sesión. Conectar una cuenta es opcional para acceder a seguidos y a funciones autenticadas. No publiques el archivo local de configuración.

## Ejecutar desde el código

Instala Python 3.10 o posterior y ejecuta:

    python -m pip install -r requirements.txt
    python TwitchLite.pyw

Instala [mpv](https://mpv.io/installation/) y [yt-dlp](https://github.com/yt-dlp/yt-dlp#installation) para reproducir video.

Para generar la carpeta de aplicación en Windows:

    python -m pip install pyinstaller
    python -m PyInstaller --noconfirm TwitchLite.spec

La compilación queda en dist/TwitchLite. mpv y yt-dlp son proyectos separados: si los incluyes en una distribución, conserva los avisos y las condiciones de sus licencias.

## Licencia

Consulta [LICENSE](LICENSE) para el código de Twitch-Lite. Las dependencias mantienen sus propias licencias.
