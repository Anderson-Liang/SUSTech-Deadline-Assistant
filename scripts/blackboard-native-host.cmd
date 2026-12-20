@echo off
setlocal
pushd "%~dp0.." >nul
if errorlevel 1 exit /b 1
python -m ddl_assistant.blackboard_host
set "host_exit=%errorlevel%"
popd
exit /b %host_exit%
