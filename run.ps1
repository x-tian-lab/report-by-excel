# 每日日报自动化 —— 双击 run.bat 时实际执行的脚本
#
# 做三件事：
#   1. 找一个「真的能用」的 Python（排除微软商店占位程序），并检查 pandas/openpyxl
#   2. 跑 main.py --once，把输出实时显示出来
#   3. 结束后停住窗口并提示结果文件位置

$ErrorActionPreference = 'Stop'
$here = Split-Path -Parent $MyInvocation.MyCommand.Definition
Set-Location $here

function Info($msg, $color = 'Gray') { Write-Host $msg -ForegroundColor $color }

Write-Host ""
Write-Host "============================================================" -ForegroundColor Cyan
Info  "  每日日报自动化   $(Get-Date -Format 'yyyy-MM-dd HH:mm:ss')"
Write-Host "============================================================" -ForegroundColor Cyan
Info  "  工作目录: $here"
Write-Host ""

# ---------------------------------------------------------------- 找解释器
$candidates = New-Object System.Collections.ArrayList
function Add-Cand($exe, [string[]]$pre = @()) {
    if ($exe) { [void]$candidates.Add([pscustomobject]@{ Exe = $exe; Pre = $pre }) }
}

if (Get-Command py -ErrorAction SilentlyContinue) { Add-Cand 'py' @('-3') }
if (Get-Command python -ErrorAction SilentlyContinue) { Add-Cand 'python' }
if (Get-Command python3 -ErrorAction SilentlyContinue) { Add-Cand 'python3' }

$globals = @(
    "$env:LOCALAPPDATA\Programs\Python\Python313\python.exe",
    "$env:LOCALAPPDATA\Programs\Python\Python312\python.exe",
    "$env:LOCALAPPDATA\Programs\Python\Python311\python.exe",
    "$env:LOCALAPPDATA\Programs\Python\Python310\python.exe",
    "C:\Python313\python.exe", "C:\Python312\python.exe",
    "C:\Python311\python.exe", "C:\Python310\python.exe"
)
foreach ($g in $globals) { if (Test-Path $g) { Add-Cand $g } }

# 兜底：DSH 运行时自带的 Python（已经装好 pandas / openpyxl）
$bundled = "$env:USERPROFILE\.dsh\dsh-runtimes\dsh-primary-runtime\dependencies\python\python.exe"
$hasBundled = Test-Path $bundled
if ($hasBundled) { Add-Cand $bundled }

$py = $null
$pyDesc = $null
foreach ($c in $candidates) {
    $label = ($c.Exe + ' ' + ($c.Pre -join ' ')).Trim()
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $real = (& $c.Exe @($c.Pre) -c "import sys;print(sys.executable)" 2>$null | Select-Object -First 1)
        $probeRc = $LASTEXITCODE
    } catch {
        $real = $null
        $probeRc = 1
    } finally {
        $ErrorActionPreference = $prevEAP
    }
    if ($probeRc -ne 0 -or -not $real) { continue }
    if ($real -match 'WindowsApps') {
        Info "  跳过 $label —— 这是微软商店的占位程序，不是真 Python" 'DarkYellow'
        continue
    }
    $prevEAP = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $null = & $c.Exe @($c.Pre) -c "import pandas, openpyxl" 2>$null
        $depRc = $LASTEXITCODE
    } catch {
        $depRc = 1
    } finally {
        $ErrorActionPreference = $prevEAP
    }
    if ($depRc -ne 0) {
        Info "  跳过 $label —— 缺 pandas / openpyxl" 'DarkYellow'
        continue
    }
    $py = $c
    $pyDesc = $real
    break
}

if (-not $py) {
    Write-Host ""
    Info "没有找到可用的 Python（需要 pandas、openpyxl）。" 'Red'
    Info "解决办法（二选一）：" 'Yellow'
    Info "  A. 装一个正式版 Python 3.12： https://www.python.org/downloads/windows/"
    Info "     安装时勾选 Add python.exe to PATH，然后在本目录执行："
    Info "       pip install -r requirements.txt"
    if ($hasBundled) {
        Info "  B. 直接用本机已有的运行时（应已存在，请检查下面这个路径）："
        Info "       $bundled"
    }
    Write-Host ""
    $null = Read-Host "按回车关闭"
    exit 2
}

Info "  解释器: $pyDesc" 'Green'
Write-Host ""

# ---------------------------------------------------------------- 读配置里的目录（预检用）
# 把 config.yaml 里某个 key 的值取出来（去掉首尾引号与注释）
function Get-CfgPath([string]$text, [string]$key) {
    $m = [regex]::Match($text, '(?m)^\s*' + $key + ':\s*(.+?)\s*$')
    if (-not $m.Success) { return $null }
    $v = $m.Groups[1].Value.Trim()
    if ($v.StartsWith('"') -and $v.EndsWith('"')) { $v = $v.Substring(1, $v.Length - 2) }
    elseif ($v.StartsWith("'") -and $v.EndsWith("'")) { $v = $v.Substring(1, $v.Length - 2) }
    if ($v -match '\s#') { $v = ($v -split '\s#')[0].Trim() }
    return $v
}

$cfgPath = Join-Path $here 'config.yaml'
$outDir = $null
$logDir = $null
try {
    $cfgText = Get-Content $cfgPath -Encoding UTF8 -Raw
    $outDir = Get-CfgPath $cfgText 'output_dir'
    $logDir = Get-CfgPath $cfgText 'log_dir'
    if ($outDir -and -not [System.IO.Path]::IsPathRooted($outDir)) {
        $outDir = Join-Path $here $outDir
    }
    if ($logDir -and -not [System.IO.Path]::IsPathRooted($logDir)) {
        $logDir = Join-Path $here $logDir
    }
} catch { }
if (-not $logDir) { $logDir = Join-Path $here 'logs' }
New-Item -ItemType Directory -Force -Path $logDir | Out-Null

# ---------------------------------------------------------------- 预检 1：模板/配置
Info "预检：配置与模板结构 ..." 'DarkCyan'
$checkOut = Join-Path $logDir 'precheck.txt'
$prevEAP = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
    & $py.Exe @($py.Pre) (Join-Path $here 'main.py') --check *> $checkOut
    $checkRc = $LASTEXITCODE
} finally {
    $ErrorActionPreference = $prevEAP
}
if ($checkRc -ne 0) {
    Write-Host ""
    Info "!! 预检没通过，已中止（避免把数据写到错误的位置）" 'Red'
    Get-Content $checkOut -Encoding UTF8 -ErrorAction SilentlyContinue |
        Select-Object -Last 12 | ForEach-Object { Info "   $_" 'DarkYellow' }
    Info "   常见原因：模板被改名/加列后 config 的 excel.labels 或 project.rules 没跟上" 'Yellow'
    Info "   也可以跑 run.bat remap 让它帮你找出对不上的列" 'Yellow'
    if (-not $env:NO_PAUSE) { $null = Read-Host "按回车关闭" }
    exit 3
}
$checkLine = Get-Content $checkOut -Encoding UTF8 -ErrorAction SilentlyContinue |
    Where-Object { $_ -match '项目列=' } | Select-Object -First 1
Info ("  OK  {0}" -f ($checkLine -replace '^\s+', '')) 'Green'

# ---------------------------------------------------------------- 预检 2：Excel 是否占用
if ($outDir -and (Test-Path $outDir)) {
    $locks = Get-ChildItem $outDir -Filter '~$*.xlsx' -Force -ErrorAction SilentlyContinue
    if ($locks) {
        Write-Host ""
        Info "!! 这些文件正在 Excel 里打开：" 'Yellow'
        $locks | ForEach-Object { Info ("   {0}（对应 {1}）" -f $_.Name, ($_.Name -replace '^~\$', '')) 'DarkYellow' }
        Info "   现在跑的话，写入会绕成「带时间戳的副本」，正式文件不会更新。" 'Yellow'
        Info "   建议先关掉 Excel。继续执行中…" 'Yellow'
    }
}

# ---------------------------------------------------------------- 运行
# 支持： run.bat                → 处理下载目录里的新文件
#        run.bat replay         → 重跑今天已归档的原始数据（模板改过时用）
#        run.bat replay 20261019→ 重跑指定日期
#        run.bat remap          → 扫描任务家族 vs 模板表头，找改名对不上的列
if ($args.Count -gt 0 -and $args[0] -eq 'replay') {
    $rest = @()
    if ($args.Count -gt 1) { $rest = $args[1..($args.Count - 1)] }
    $argsList = @('main.py', '--replay') + $rest
    Info "模式: 重跑已归档数据（不会移动源文件）" 'Cyan'
} elseif ($args.Count -gt 0 -and $args[0] -eq 'remap') {
    $rest = @()
    if ($args.Count -gt 1) { $rest = $args[1..($args.Count - 1)] }
    $argsList = @('main.py', '--remap') + $rest
    Info "模式: 检查任务家族与模板表头是否对得上" 'Cyan'
} else {
    $argsList = @('main.py', '--once') + $args
}
$batLog = Join-Path $logDir ("run_bat_{0}.log" -f (Get-Date -Format 'yyyyMMdd'))

Write-Host ""
Info "开始处理（读取导出文件可能需要 1~2 分钟，请勿关闭窗口）..." 'Cyan'
Write-Host "------------------------------------------------------------"

$code = 0
$prevEAP = $ErrorActionPreference
$ErrorActionPreference = 'Continue'
try {
    & $py.Exe @($py.Pre) @argsList
    $code = $LASTEXITCODE
} catch {
    Info "运行出错: $_" 'Red'
    $code = 1
} finally {
    $ErrorActionPreference = $prevEAP
}

Write-Host "------------------------------------------------------------"
if ($code -eq 0) {
    Info "处理完成（退出码 0）" 'Green'
} else {
    Info "处理结束，但有异常（退出码 $code）—— 详情见日志" 'Yellow'
}

# 结果在哪儿（$outDir / $logDir 已在预检阶段解析好）
Write-Host ""
if ($outDir -and (Test-Path $outDir)) {
    Info "日报目录: $outDir"
    $latest = Get-ChildItem $outDir -Filter '*.xlsx' -ErrorAction SilentlyContinue |
              Where-Object { $_.Name -notlike '~$*' } |
              Sort-Object LastWriteTime -Descending | Select-Object -First 1
    if ($latest) {
        Info ("最新日报: {0}  （{1}）" -f $latest.Name, $latest.LastWriteTime.ToString('HH:mm:ss')) 'Green'
        if ($latest.Name -match '_\d{6}\.xlsx$') {
            Write-Host ""
            Info "注意：正式文件名当时被 Excel 占用，本次写成了带时间戳的副本。" 'Yellow'
            Info "      关掉 Excel 后再跑一次，才会覆盖正式文件名。" 'Yellow'
        }
        if (-not $env:NO_OPEN) {
            $ans = Read-Host "现在打开这个文件吗？(Y/n)"
            if ($ans -eq '' -or $ans -match '^[Yy]') {
                Start-Process -FilePath $latest.FullName
            }
        }
    }
}
$alertPath = Join-Path $logDir 'alert.log'
if (Test-Path $alertPath) {
    $alerts = @(Get-Content $alertPath -Encoding UTF8 -ErrorAction SilentlyContinue)
    # 只显示今天的
    $today = (Get-Date).ToString('yyyy-MM-dd')
    $todays = @($alerts | Where-Object { $_ -like "$today*" })
    if ($todays.Count -gt 0) {
        Write-Host ""
        Info "本次提醒（完整记录: $alertPath）：" 'Yellow'
        $todays | Select-Object -Last 6 | ForEach-Object { Info "  $_" 'DarkYellow' }
    }
}

Write-Host ""
if (-not $env:NO_PAUSE) { $null = Read-Host "按回车关闭窗口" }
exit $code
