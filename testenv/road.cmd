@echo off
rem The whole road on the rig's desktop, with the toolkit exactly as shipped.
rem   road.cmd <toolkit folder> <controller address> <out folder> <screen width> <screen height> [minutes]
rem Run it as a non-admin user in a logged-in session: screen capture needs a desktop.
setlocal
set KIT=%~1
set PIDS=call "%KIT%\pids.cmd"
set C=%~2
set OUT=%~3
set /a W=%4, BOX=%5-32, BAR=%5-10
set MINUTES=%6
if "%MINUTES%"=="" set MINUTES=20
set /a SECONDS=MINUTES*60
set WS=ws://%C%:8080/ws
set SEND=--send "%~dp0subscribe.json"
mkdir "%OUT%" 2>nul

%PIDS% doctor --reach %C%:8080 --out "%OUT%\doctor" || goto :failed
%PIDS% selftest --out "%OUT%\selftest" || goto :failed

rem Every way in at once: the screen, a byte stream, datagrams, a polled page, and the stream itself.
start "" "%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe" --no-first-run --kiosk http://%C%:8080/ --edge-kiosk-type=fullscreen
ping -n 16 127.0.0.1 >nul
start "" /b cmd /c ""%KIT%\pids.cmd" record screen --every 5 --seconds %SECONDS% --out "%OUT%\screen" >"%OUT%\screen.log" 2>&1"
start "" /b cmd /c ""%KIT%\pids.cmd" record tcp://%C%:9000 --seconds 60 --out "%OUT%\tcp" >"%OUT%\tcp.log" 2>&1"
start "" /b cmd /c ""%KIT%\pids.cmd" record udp://:9001 --seconds 60 --out "%OUT%\udp" >"%OUT%\udp.log" 2>&1"
start "" /b cmd /c ""%KIT%\pids.cmd" record http://%C%:8080/latest --every 0.25 --seconds 60 --out "%OUT%\http" >"%OUT%\http.log" 2>&1"
%PIDS% record %WS% %SEND% --seconds %SECONDS% --out "%OUT%\recording" || goto :failed
ping -n 11 127.0.0.1 >nul
taskkill /im msedge.exe /f >nul 2>&1

rem The alarm list, as an operator would export it, then the road.
curl.exe -sS -f -o "%OUT%\alarm_export.csv" http://%C%:8080/export/alarms.csv || goto :failed
%PIDS% alarms "%OUT%\alarm_export.csv" --out "%OUT%\alarms" || goto :failed
%PIDS% probe "%OUT%\recording" --out "%OUT%\probe" || goto :failed
%PIDS% decode "%OUT%\recording" --layout "%OUT%\probe\layout.json" --out "%OUT%\waterfall" || goto :failed
%PIDS% match "%OUT%\waterfall" "%OUT%\alarm_export.csv" --clock-offset 7 --out "%OUT%\match" || goto :failed
%PIDS% train "%OUT%\match" --out "%OUT%\model" || goto :failed
%PIDS% live %WS% %SEND% --layout "%OUT%\probe\layout.json" --model "%OUT%\model\model.joblib" --seconds 300 --out "%OUT%\live" || goto :failed

rem The other ways in must lead to the same format, and the screen to the same alarms.
for %%s in (tcp udp http) do %PIDS% probe "%OUT%\%%s" --out "%OUT%\probe-%%s" || goto :failed
%PIDS% decode "%OUT%\screen" --box 0,16,%W%,%BOX% --colorbar 0,%BAR%,%W%,6 --out "%OUT%\screen-waterfall" || goto :failed
%PIDS% match "%OUT%\screen-waterfall" "%OUT%\alarm_export.csv" --clock-offset 7 --out "%OUT%\screen-match" || goto :failed

echo ROAD COMPLETE
exit /b 0

:failed
echo ROAD FAILED
exit /b 1
