# OI Radar — проверка окружения, доустановка библиотек и запуск.
# Запускается из OI_Radar.bat (или build_exe.bat с ключом -Build).
param([switch]$Build)

$ErrorActionPreference = 'Continue'
$Root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $Root
try { $Host.UI.RawUI.WindowTitle = 'OI Radar — проверка и запуск' } catch {}

function Ok($t)   { Write-Host "  [OK] $t" -ForegroundColor Green }
function Info($t) { Write-Host "  [..] $t" -ForegroundColor Cyan }
function Warn($t) { Write-Host "  [--] $t" -ForegroundColor Yellow }
function Fail($t) {
    Write-Host ""
    Write-Host "  [X] $t" -ForegroundColor Red
    Write-Host ""
    Read-Host '  Нажмите Enter, чтобы закрыть окно' | Out-Null
    exit 1
}

Write-Host ""
Write-Host "  ==============================================" -ForegroundColor DarkCyan
Write-Host "    OI Radar — скринер открытого интереса" -ForegroundColor White
Write-Host "  ==============================================" -ForegroundColor DarkCyan
Write-Host ""

# ---------- 1. Python 3.10+
function Find-Python {
    $cands = New-Object System.Collections.ArrayList
    if (Get-Command py -ErrorAction SilentlyContinue)     { [void]$cands.Add(@('py', '-3')) }
    if (Get-Command python -ErrorAction SilentlyContinue) { [void]$cands.Add(@('python')) }
    $local = Join-Path $env:LOCALAPPDATA 'Programs\Python'
    if (Test-Path $local) {
        Get-ChildItem $local -Directory | Sort-Object Name -Descending | ForEach-Object {
            $exe = Join-Path $_.FullName 'python.exe'
            if (Test-Path $exe) { [void]$cands.Add(@($exe)) }
        }
    }
    foreach ($c in $cands) {
        $exe = $c[0]
        $pre = @($c | Select-Object -Skip 1)
        try {
            $out = & $exe @pre -c "import sys; print(sys.executable) if sys.version_info >= (3, 10) else sys.exit(1)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $out) { return ($out | Select-Object -Last 1).Trim() }
        } catch {}
    }
    return $null
}

$py = Find-Python
if (-not $py) {
    Warn 'Python 3.10 или новее не найден'
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Info 'Устанавливаю Python 3.12 через winget (пару минут)...'
        winget install -e --id Python.Python.3.12 --scope user --accept-package-agreements --accept-source-agreements
        $py = Find-Python
    }
}
if (-not $py) {
    Fail ('Не удалось установить Python автоматически.' + [Environment]::NewLine +
          '      Скачайте Python 3.12 с https://www.python.org/downloads/' + [Environment]::NewLine +
          '      и при установке отметьте галочку "Add python.exe to PATH", затем запустите этот файл снова.')
}
$ver = (& $py -c "import sys; print(sys.version.split()[0])") | Select-Object -Last 1
Ok "Python $ver"

# ---------- 2. Собственное окружение программы — в систему ничего не ставится
$venv = Join-Path $Root '.venv'
$vpy = Join-Path $venv 'Scripts\python.exe'
if (-not (Test-Path $vpy)) {
    Info 'Создаю окружение программы (.venv)...'
    & $py -m venv $venv
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path $vpy)) { Fail 'Не удалось создать окружение .venv' }
}

# ---------- 3. Библиотеки: проверяем каждую, недостающие доустанавливаем
$missing = @()
foreach ($m in @('PySide6', 'pyqtgraph', 'requests', 'numpy')) {
    & $vpy -c "import $m" 2>$null
    if ($LASTEXITCODE -eq 0) { Ok $m } else { Warn "$m не найдена"; $missing += $m }
}
if ($missing.Count -gt 0) {
    Write-Host ""
    Info 'Устанавливаю недостающие библиотеки (первый раз — пару минут)...'
    & $vpy -m pip install --disable-pip-version-check -q --upgrade pip
    & $vpy -m pip install --disable-pip-version-check -r (Join-Path $Root 'requirements.txt')
    if ($LASTEXITCODE -ne 0) { Fail 'Ошибка установки библиотек. Проверьте интернет (или VPN) и запустите снова.' }
    & $vpy -c "import PySide6, pyqtgraph, requests, numpy" 2>$null
    if ($LASTEXITCODE -ne 0) { Fail 'Библиотеки установились с ошибкой.' }
    Ok 'Все библиотеки установлены'
}

# ---------- 4а. Сборка .exe
if ($Build) {
    Write-Host ""
    & $vpy -c "import PyInstaller" 2>$null
    if ($LASTEXITCODE -ne 0) {
        Info 'Устанавливаю PyInstaller...'
        & $vpy -m pip install --disable-pip-version-check -q pyinstaller
        if ($LASTEXITCODE -ne 0) { Fail 'Не удалось установить PyInstaller' }
    }
    Info 'Рисую иконку...'
    & $vpy -c "import sys; from PySide6.QtWidgets import QApplication; a = QApplication(sys.argv); from oi_radar.gui import app_icon; app_icon().pixmap(256, 256).save('oi_radar.ico')"
    Info 'Собираю OI Radar.exe (несколько минут)...'
    & $vpy -m PyInstaller --noconfirm --clean --windowed --name 'OI Radar' --icon oi_radar.ico `
        --exclude-module tkinter --exclude-module matplotlib `
        --exclude-module PySide6.QtWebEngineCore --exclude-module PySide6.QtWebEngineWidgets `
        --exclude-module PySide6.Qt3DCore --exclude-module PySide6.QtQuick --exclude-module PySide6.QtQml `
        OI_Radar.pyw
    if ($LASTEXITCODE -ne 0) { Fail 'Сборка не удалась — см. сообщения выше.' }
    $dist = Join-Path $Root 'dist\OI Radar'
    Write-Host ""
    Ok "Готово: $dist\OI Radar.exe"
    Write-Host '       Папку «dist\OI Radar» можно копировать куда угодно — Python там не нужен.'
    Start-Process explorer.exe $dist
    Read-Host '  Нажмите Enter, чтобы закрыть окно' | Out-Null
    exit 0
}

# ---------- 4б. Запуск без чёрного окна
Write-Host ""
Info 'Запускаю OI Radar...'
$pyw = Join-Path $venv 'Scripts\pythonw.exe'
Start-Process -FilePath $pyw -ArgumentList ('"' + (Join-Path $Root 'OI_Radar.pyw') + '"') -WorkingDirectory $Root
Start-Sleep -Seconds 2
exit 0
