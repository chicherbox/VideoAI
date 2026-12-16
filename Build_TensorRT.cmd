@echo off
setlocal
cd /d "%~dp0"
if exist "%~dp0.venv\Scripts\pythonw.exe" (
    start "" "%~dp0.venv\Scripts\pythonw.exe" "%~dp0build_tensorrt.pyw"
    exit /b
)
for /f "delims=" %%P in ('where pythonw.exe 2^>nul') do (
    start "" "%%P" "%~dp0build_tensorrt.pyw"
    exit /b
)
mshta "javascript:alert('Python was not found. Install Python or restore .venv in the VideoAI folder.');close();"
exit /b 1
