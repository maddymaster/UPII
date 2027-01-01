@echo off
:: Build the single-file upii.exe for Windows from upii.spec, the same definition
:: release.yml uses. Run from the repository root with the venv active.
setlocal
echo Building upii.exe for Windows from upii.spec...

:: Install PyInstaller, and pin setuptools<81: setuptools 81 removed
:: pkg_resources.NullProvider, which PyInstaller's runtime hook needs. PyInstaller
:: bundles the build-env's pkg_resources, so a newer setuptools crashes the frozen
:: binary at launch. (setuptools' own warning recommends "pin to Setuptools<81".)
pip install "setuptools<81" pyinstaller || exit /b 1

:: Same build settings as CI: fixed hash seed, timestamps from the last commit.
set PYTHONHASHSEED=0
for /f %%t in ('git log -1 --format^=%%ct 2^>nul') do set SOURCE_DATE_EPOCH=%%t

:: Clean previous builds (keep the committed upii.spec)
if exist build rd /s /q build
if exist dist rd /s /q dist
if exist build (
    echo Could not remove the old build folder
    exit /b 1
)
if exist dist (
    echo Could not remove the old dist folder
    exit /b 1
)

pyinstaller --clean --noconfirm upii.spec || exit /b 1
echo Build complete. Binary at dist\upii.exe

:: Check: upii doctor in an empty folder with empty model caches, as in CI.
echo Running upii doctor in a clean folder...
set "BIN=%CD%\dist\upii.exe"
set "WORK=%TEMP%\upii-doctor-%RANDOM%%RANDOM%"
mkdir "%WORK%" || exit /b 1
pushd "%WORK%" || exit /b 1
set "HF_HOME=%WORK%\hf"
set "XDG_CACHE_HOME=%WORK%\cache"
set "SENTENCE_TRANSFORMERS_HOME=%WORK%\st"
"%BIN%" doctor > doctor.txt 2>&1
set RC=%ERRORLEVEL%
type doctor.txt
findstr /c:"FAIL" doctor.txt > nul
set FOUND_FAIL=%ERRORLEVEL%
popd
rd /s /q "%WORK%"
if not "%RC%"=="0" (
    echo upii doctor failed, rc=%RC%
    exit /b 1
)
if "%FOUND_FAIL%"=="0" (
    echo upii doctor reported FAIL
    exit /b 1
)

python -c "import hashlib,sys; sys.stdout.buffer.write((hashlib.sha256(open(sys.argv[1],'rb').read()).hexdigest() + '  upii.exe\n').encode())" dist\upii.exe > dist\upii.exe.sha256 || exit /b 1
type dist\upii.exe.sha256
endlocal
