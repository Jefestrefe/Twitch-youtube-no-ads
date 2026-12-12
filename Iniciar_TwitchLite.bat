@echo off
title TwitchLite
cd /d "%~dp0"
rem Busqueda de Python SIN depender del PATH (rutas conocidas primero).
set "PYW="
if exist "%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe" set "PYW="%LOCALAPPDATA%\Programs\Python\Python312\pythonw.exe""
if not defined PYW if exist "%LOCALAPPDATA%\Programs\Python\Launcher\pyw.exe" set "PYW="%LOCALAPPDATA%\Programs\Python\Launcher\pyw.exe" -3"
if not defined PYW if exist "%LOCALAPPDATA%\Python\bin\pythonw.exe" set "PYW="%LOCALAPPDATA%\Python\bin\pythonw.exe""
if defined PYW (
    start "" %PYW% "%~dp0TwitchLite.pyw"
    exit /b
)
set "PY="
if exist "%LOCALAPPDATA%\Programs\Python\Python312\python.exe" set "PY="%LOCALAPPDATA%\Programs\Python\Python312\python.exe""
if not defined PY if exist "%LOCALAPPDATA%\Python\bin\python.exe" set "PY="%LOCALAPPDATA%\Python\bin\python.exe""
if not defined PY if exist "%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" set "PY="%LOCALAPPDATA%\Programs\Python\Launcher\py.exe" -3"
if not defined PY set "PY=python"
%PY% "%~dp0TwitchLite.pyw"
pause
