@echo off
rem Build a single-file Windows exe into windows-companion\dist\ (needs uv: https://docs.astral.sh/uv/).
cd /d "%~dp0"
uvx --python 3.12 --with bleak --with pyserial --with pillow pyinstaller ^
  --noconfirm --onefile --noconsole --name CrossDiTo-Companion ^
  --collect-all bleak --collect-submodules winrt ^
  x4_companion.py
