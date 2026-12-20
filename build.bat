@echo off
chcp 65001 >nul
cd /d "%~dp0"

python tools\make_icon.py
if errorlevel 1 (
    echo 图标生成失败
    pause
    exit /b 1
)

for /f "delims=" %%v in ('python -c "import version;print(version.PACKAGE_NAME)"') do set PKG=%%v
echo 正在打包：%PKG%

python -m PyInstaller --noconfirm --clean --windowed --onefile ^
  --name "%PKG%" ^
  --distpath dist --workpath build ^
  --icon assets\app.ico ^
  --collect-all winrt ^
  --collect-all zhconv ^
  --collect-all capstone ^
  --collect-all comtypes ^
  --hidden-import winrt.windows.media.control ^
  --hidden-import winrt.windows.media ^
  --hidden-import winrt.windows.foundation ^
  --hidden-import winrt.windows.foundation.collections ^
  --hidden-import winrt.windows.storage.streams ^
  --exclude-module tkinter --exclude-module unittest --exclude-module pydoc ^
  --exclude-module doctest --exclude-module setuptools --exclude-module pip ^
  --exclude-module matplotlib --exclude-module pandas --exclude-module scipy ^
  main.py
if errorlevel 1 (
    pause
    exit /b 1
)

echo.
echo 打包完成：dist\%PKG%.exe
pause