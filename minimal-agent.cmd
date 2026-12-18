@echo off
setlocal
pushd "%~dp0" || exit /b 1

if "%~1"=="" goto help
python -X utf8 -m agent %*
goto finish

:help
python -X utf8 -m agent --help

:finish
set "minimal_agent_exit=%errorlevel%"
popd
exit /b %minimal_agent_exit%
