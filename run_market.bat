@echo off
REM 行情侧一键跑：取数 -> 归一 -> 入库 -> 出简报/看板
REM
REM   run_market.bat                取默认观察池（4 指数 + 4 权重股）并出看板
REM   run_market.bat 600519.SH      只跑指定标的（逗号分隔可多个）
REM   run_market.bat report         不取数，只用库里的数据重出看板（断网也能跑）
REM   run_market.bat quality        只看数据检查
REM   run_market.bat load 文件.csv  从本地 CSV 导入（离线重放/换源兜底）
REM
REM 注意：只读公开行情接口，不碰 原始数据/，也不修改任何上游文件。

setlocal
cd /d "%~dp0"

set "ARG=%~1"
set "PY=python"

if /i "%ARG%"=="report" (
    %PY% -m quant market report
    set "RC=%ERRORLEVEL%"
    goto :open
)

if /i "%ARG%"=="quality" (
    %PY% -m quant market quality
    set "RC=%ERRORLEVEL%"
    pause
    exit /b %RC%
)

if /i "%ARG%"=="load" (
    if "%~2"=="" (
        echo 用法：run_market.bat load path\to\bars.csv
        pause
        exit /b 1
    )
    %PY% -m quant market load "%~2" %~3 %~4
    set "RC=%ERRORLEVEL%"
    goto :open
)

if "%ARG%"=="" (
    %PY% -m quant market fetch
) else (
    %PY% -m quant market fetch --symbols %ARG%
)
set "RC=%ERRORLEVEL%"

:open
echo.
if exist "quant\out\market_dashboard.html" (
    echo 正在打开行情看板 …… 关掉浏览器窗口就回到这里
    start "" "quant\out\market_dashboard.html"
) else (
    echo 没找到看板文件，请看上面的报错。
)
pause
exit /b %RC%
