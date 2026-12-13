@echo off
chcp 65001 >nul
title Agent IKE
cd /d "%~dp0"
echo.
echo  Uruchamiam Agenta IKE...
echo  Za chwile aplikacja otworzy sie w przegladarce.
echo  NIE ZAMYKAJ tego okna, dopoki korzystasz z aplikacji.
echo  Aby wylaczyc aplikacje: zamknij to okno.
echo.
rem Zamknij stara wersje aplikacji (jesli dziala), zeby zawsze startowal aktualny kod
powershell -NoProfile -Command "Get-NetTCPConnection -LocalPort 8501 -State Listen -ErrorAction SilentlyContinue | ForEach-Object { Stop-Process -Id $_.OwningProcess -Force -ErrorAction SilentlyContinue }"
start "" cmd /c "timeout /t 5 >nul & start http://localhost:8501"
".venv\Scripts\python.exe" -m streamlit run app.py --server.headless true --browser.gatherUsageStats false --server.port 8501
echo.
echo  Aplikacja sie zatrzymala. Jesli widzisz blad powyzej, zrob zrzut ekranu.
pause
