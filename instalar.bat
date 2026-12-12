@echo off
title TwitchLite - Instalacion
cd /d "%~dp0"
echo ============================================================
echo  TwitchLite - Instalacion
echo  Instala: Streamlink (filtra anuncios) + mpv (reproductor)
echo ============================================================
echo.

rem Busqueda de Python SIN depender del PATH (rutas conocidas primero).
set "PY="
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY="%LOCALAPPDATA%\Programs\Python\Python312\python.exe""
if not defined PY if exist "%LOCALAPPDATA%\Python\bin\python.exe" set "PY="%LOCALAPPDATA%\Python\bin\python.exe""
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" set "PY="%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" -3"
if not defined PY if exist "%ProgramFiles%\Python312\python.exe" set "PY="%ProgramFiles%\Python312\python.exe""
if not defined PY if exist "%ProgramFiles%\Python311\python.exe" set "PY="%ProgramFiles%\Python311\python.exe""
if not defined PY set "PY=python"
%PY% --version >nul 2>nul
if errorlevel 1 (
    echo ERROR: No se encontro Python.
    echo Instala Python 3.10 o superior desde https://www.python.org
    echo marcando "Add Python to PATH" y vuelve a ejecutar instalar.bat
    pause
    exit /b 1
)

echo [1/2] Instalando / actualizando Streamlink...
%PY% -m pip install --upgrade streamlink yt-dlp Pillow
if errorlevel 1 (
    echo.
    echo Aviso: fallo la instalacion de Streamlink. Revisa tu conexion
    echo e intentalo de nuevo con:  python -m pip install streamlink
)

echo.
echo [2/2] Instalando mpv (reproductor ligero)...
where mpv >nul 2>nul
if not errorlevel 1 (
    echo mpv ya esta en el PATH, no hace falta instalarlo.
    goto :resumen
)
if exist "C:\Program Files\MPV Player\mpv.exe" (
    echo mpv ya esta instalado en "C:\Program Files\MPV Player".
    goto :resumen
)
where winget >nul 2>nul
if errorlevel 1 (
    echo No se encontro winget. Descarga mpv manualmente desde https://mpv.io
    echo e instalalo, luego ejecuta este archivo otra vez.
    goto :resumen
)
winget install --id shinchiro.mpv -e --accept-package-agreements --accept-source-agreements --silent --disable-interactivity
if errorlevel 1 (
    echo.
    echo Aviso: winget no pudo instalar mpv. Descargalo desde https://mpv.io
)

:resumen
echo.
echo ============================================================
echo  Listo. Ahora ejecuta:  Iniciar_TwitchLite.bat
echo  (o haz doble clic en TwitchLite.pyw si Python esta asociado)
echo ============================================================
pause
