@echo off
rem Run from source; uv installs the dependencies listed at the top of x4_companion.py.
cd /d "%~dp0"
uv run x4_companion.py
