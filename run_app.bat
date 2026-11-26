@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo ============================================================
echo   Business requirements extraction - local Streamlit app
echo ============================================================

REM 1. Model file
if not exist "models\xgb_requirement_classifier.json" (
    echo [!] Model file not found: models\xgb_requirement_classifier.json
    echo     Copy it from the main_file folder into app\models and run again.
    pause
    exit /b 1
)

REM 2. Libraries - installed only if something is missing (needs internet once)
REM    find_spec only looks for the packages on disk, without loading them - takes a second
echo Checking libraries...
python -c "import importlib.util as u, sys; sys.exit(any(u.find_spec(m) is None for m in ['streamlit','skfuzzy','xgboost','sentence_transformers','spacy']))"
if errorlevel 1 (
    echo Installing missing libraries...
    python -m pip install -r requirements.txt
    if errorlevel 1 goto :error
)
python -c "import importlib.util as u, sys; sys.exit(u.find_spec('en_core_web_trf') is None)"
if errorlevel 1 (
    echo Downloading spaCy model en_core_web_trf...
    python -m spacy download en_core_web_trf
    if errorlevel 1 goto :error
)

REM 3. Skip the one-time Streamlit e-mail question
if not exist "%USERPROFILE%\.streamlit\credentials.toml" (
    if not exist "%USERPROFILE%\.streamlit" mkdir "%USERPROFILE%\.streamlit"
    (echo [general]& echo email = "") > "%USERPROFILE%\.streamlit\credentials.toml"
)

REM 4. All models are already on disk - no internet needed from here on
set HF_HUB_OFFLINE=1
set TRANSFORMERS_OFFLINE=1

echo.
echo Starting... the browser will open at http://localhost:8501
echo First start takes up to a minute (loading models).
echo To stop the app: close this window or press Ctrl+C.
echo.
python -m streamlit run requirement_ticket.py
goto :eof

:error
echo.
echo [!] Something went wrong - see the messages above and README.md (section "Problems").
pause
