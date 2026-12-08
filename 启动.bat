@echo off
rem 启动 Maya 批量渲染提交器
setlocal
set "PY=C:\Users\SY-XC\AppData\Local\Programs\Python\Python37\pythonw.exe"
if not exist "%PY%" set "PY=pythonw.exe"
start "" "%PY%" "%~dp0main.py"
endlocal
