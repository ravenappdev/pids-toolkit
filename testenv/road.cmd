@echo off
rem The whole road on the rig's desktop, with the toolkit exactly as shipped.
rem   road.cmd <toolkit folder> <controller address> <out folder> [minutes]
rem Run it as a non-admin user.
setlocal
set KIT=%~1
set PIDS=call "%KIT%\pids.cmd"
set C=%~2
set OUT=%~3
set MINUTES=%4
if "%MINUTES%"=="" set MINUTES=20
set /a SECONDS=MINUTES*60
set WS=ws://%C%:8080/ws
set SEND=--send "%~dp0subscribe.json"
mkdir "%OUT%" 2>nul

%PIDS% doctor --reach %C%:8080 --out "%OUT%\doctor" || goto :failed
%PIDS% selftest --out "%OUT%\selftest" || goto :failed

rem Every way in at once: a byte stream, datagrams, a polled page, and the stream itself.
start "" /b cmd /c ""%KIT%\pids.cmd" record tcp://%C%:9000 --seconds 60 --out "%OUT%\tcp" >"%OUT%\tcp.log" 2>&1"
start "" /b cmd /c ""%KIT%\pids.cmd" record udp://:9001 --seconds 60 --out "%OUT%\udp" >"%OUT%\udp.log" 2>&1"
start "" /b cmd /c ""%KIT%\pids.cmd" record http://%C%:8080/latest --every 0.25 --seconds 60 --out "%OUT%\http" >"%OUT%\http.log" 2>&1"
%PIDS% record %WS% %SEND% --seconds %SECONDS% --out "%OUT%\recording" || goto :failed

rem The alarm list, as an operator would export it, then the four commands and what follows them.
curl.exe -sS -f -o "%OUT%\alarm_export.csv" http://%C%:8080/export/alarms.csv || goto :failed
%PIDS% alarms "%OUT%\alarm_export.csv" --out "%OUT%\alarms" || goto :failed
%PIDS% dump "%OUT%\recording" --minutes 0 2 --out "%OUT%\dump" || goto :failed
%PIDS% pair "%OUT%\dump" "%OUT%\alarm_export.csv" --out "%OUT%\pair" || goto :failed
%PIDS% match "%OUT%\recording" "%OUT%\alarm_export.csv" --clock-offset 7 --out "%OUT%\match" || goto :failed
%PIDS% train "%OUT%\match" --out "%OUT%\model" || goto :failed
%PIDS% live %WS% %SEND% --layout "%OUT%\match\layout.json" --model "%OUT%\model\model.joblib" --seconds 300 --out "%OUT%\live" || goto :failed

rem The other ways in must lead to the same format.
for %%s in (tcp udp http) do %PIDS% probe "%OUT%\%%s" --out "%OUT%\probe-%%s" || goto :failed

echo ROAD COMPLETE
exit /b 0

:failed
echo ROAD FAILED
exit /b 1
