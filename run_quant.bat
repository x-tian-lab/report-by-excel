@echo off
chcp 65001 >nul
REM 量化分析中间层一键跑：摄取 -> 对账 -> 出简报/看板
REM
REM   run_quant.bat              增量摄取全部日期，出最新一天的简报
REM   run_quant.bat 20261105     只重跑这一天（上游补数/重跑之后用）
REM   run_quant.bat rebuild      删库重建（口径改过、或想全量重算时用）
REM   run_quant.bat verify       前视偏差自检（改了分析代码之后必跑）
REM   run_quant.bat calendar     看日期轴与缺口
REM   run_quant.bat attr         归因：把今天差了多少拆到原因上
REM   run_quant.bat attr 20261119  指定日期归因
REM
REM 注意：本脚本不修改 run_case.bat，也不移动/删除任何源文件，只读 原始数据/。

setlocal EnableExtensions EnableDelayedExpansion
cd /d "%~dp0"

set "ARG=%~1"
set "ARG2=%~2"
set "PY=python"

if /i "!ARG!"=="verify" (
    %PY% -m quant verify --last 17
    set "RC=!ERRORLEVEL!"
    pause
    exit /b !RC!
)

if /i "!ARG!"=="calendar" (
    %PY% -m quant calendar
    set "RC=!ERRORLEVEL!"
    pause
    exit /b !RC!
)

if /i "!ARG!"=="attr" (
    if "!ARG2!"=="" (
        %PY% -m quant attr
    ) else (
        echo "!ARG2!" | findstr /r /c:"^\"[0-9-]*\"$" >nul
        if errorlevel 1 (
            echo !! 非法日期参数：仅允许数字与短横线
            pause
            exit /b 2
        )
        %PY% -m quant attr --date "!ARG2!"
    )
    set "RC=!ERRORLEVEL!"
    pause
    exit /b !RC!
)

if /i "!ARG!"=="rebuild" (
    echo === 1/2 全量重建指标库 ===
    %PY% -m quant ingest --rebuild
    if errorlevel 1 goto :fail
    echo === 2/2 出最新简报 ===
    %PY% -m quant report
    if errorlevel 1 goto :fail
    goto :done
)

if "!ARG!"=="" (
    if not exist "quant\data\quant.db" (
        echo === 首次运行：全量摄取 ===
        %PY% -m quant ingest
        if errorlevel 1 goto :fail
    ) else (
        echo === 1/2 增量摄取 ===
        %PY% -m quant ingest
        if errorlevel 1 goto :fail
    )
    echo === 2/2 出最新简报 ===
    %PY% -m quant report
    if errorlevel 1 goto :fail
    goto :done
)

echo "!ARG!" | findstr /r /c:"^\"[0-9,-]*\"$" >nul
if errorlevel 1 (
    echo !! 非法日期参数：仅允许数字、短横线与逗号
    pause
    exit /b 2
)

echo === 1/2 摄取 !ARG! ===
%PY% -m quant ingest --dates "!ARG!"
if errorlevel 1 goto :fail
echo === 2/2 出简报 !ARG! ===
%PY% -m quant report --date "!ARG!"
if errorlevel 1 goto :fail

:done
echo.
if exist "quant\out\dashboard.html" (
    echo 正在打开看板 …… 关掉浏览器窗口就回到这里
    start "" "quant\out\dashboard.html"
) else (
    echo 没找到看板文件，请看上面的报错。
)
pause
exit /b 0

:fail
echo.
echo !! 中间层运行失败：可能是对账不一致、质量闸门 error、或数据读取出错，上面有明细。
echo    对账问题 -> python -m quant check
echo    闸门问题 -> 看简报「质量闸门」那一节
echo    分析结果可疑 -> python -m quant verify
pause
exit /b 1
