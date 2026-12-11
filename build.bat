@echo off
rem Build a standalone SpaceSleuth.exe from the current commit.
rem
rem  - Refuses to build from uncommitted changes (asks first), so every exe
rem    matches a commit.
rem  - Runs the tests and stops if they fail.
rem  - Builds with PyInstaller in a private venv (.venv-build), so nothing is
rem    installed into your normal Python.
rem  - Output: releases\SpaceSleuth-<commit date>-<commit hash>.exe
rem    plus releases\SpaceSleuth.exe as a copy of the latest build.

setlocal
cd /d "%~dp0"

where git >nul 2>&1 || (echo git not found. & goto :fail)
where python >nul 2>&1 || (echo python not found. & goto :fail)

rem ---- 1. Committed state ---------------------------------------------------
set "DIRTY="
for /f "delims=" %%l in ('git status --porcelain --untracked-files^=no') do set "DIRTY=1"
if defined DIRTY (
    echo.
    echo WARNING: there are uncommitted changes. The exe would not match a commit.
    git status --short --untracked-files=no
    choice /c YN /n /m "Build anyway? [Y/N] "
    if errorlevel 2 goto :cancel
)

for /f "delims=" %%h in ('git rev-parse --short HEAD') do set "HASH=%%h"
for /f "delims=" %%d in ('git log -1 --format^=%%cd --date^=format:%%Y-%%m-%%d') do set "CDATE=%%d"
if defined DIRTY set "HASH=%HASH%-dirty"
echo.
echo Building SpaceSleuth from commit %HASH% (%CDATE%)

rem ---- 2. Tests -------------------------------------------------------------
echo.
echo Running tests...
python -m unittest discover -s tests
if errorlevel 1 (
    echo.
    echo Tests failed - no exe built.
    goto :fail
)

rem ---- 3. Build environment -------------------------------------------------
if not exist ".venv-build\Scripts\python.exe" (
    echo.
    echo Creating build environment .venv-build ...
    python -m venv .venv-build || goto :fail
)
".venv-build\Scripts\python.exe" -m pip install --quiet --upgrade pip pyinstaller || goto :fail

rem ---- 4. Build -------------------------------------------------------------
rem Stamp the commit into the app (shown in the window title).
> _build_info.py echo COMMIT = "%HASH% (%CDATE%)"

echo.
echo Running PyInstaller...
".venv-build\Scripts\python.exe" -m PyInstaller --noconfirm --clean --onefile --windowed ^
    --name SpaceSleuth --distpath build\dist --workpath build\work --specpath build ^
    spacesleuth.py
set "RC=%errorlevel%"
del _build_info.py >nul 2>&1
if not "%RC%"=="0" goto :fail

if not exist releases mkdir releases
set "OUT=releases\SpaceSleuth-%CDATE%-%HASH%.exe"
copy /y "build\dist\SpaceSleuth.exe" "%OUT%" >nul || goto :fail
copy /y "build\dist\SpaceSleuth.exe" "releases\SpaceSleuth.exe" >nul || goto :fail

echo.
echo Done:
echo   %CD%\%OUT%
echo   %CD%\releases\SpaceSleuth.exe  (latest)
echo.
pause
exit /b 0

:cancel
echo Cancelled.
pause
exit /b 1

:fail
echo.
echo BUILD FAILED.
pause
exit /b 1
