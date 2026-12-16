@echo off
rem Build a single-file Windows exe into windows-companion\dist\ (needs uv: https://docs.astral.sh/uv/).
cd /d "%~dp0"
uvx --python 3.12 --with bleak --with pyserial --with pillow --with pystray pyinstaller ^
  --noconfirm --onefile --noconsole --name CrossDiTo-Companion ^
  --collect-all bleak --collect-submodules winrt --hidden-import pystray._win32 ^
  x4_companion.py
