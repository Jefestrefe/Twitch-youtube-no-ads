# Twitch-Lite

Reproductor de escritorio para Twitch y YouTube en Windows 10/11, con mpv y sin tener que dejar abierto el navegador.

## Portable para Windows

Abre [Releases](https://github.com/Jefestrefe/Twitch-youtube-no-ads/releases), descarga el ZIP de Windows y extráelo completo antes de abrir **TwitchLite.exe**. No necesitas un instalador ni Python para el portable. Comprueba la suma publicada si Windows marca el ejecutable como no firmado.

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
