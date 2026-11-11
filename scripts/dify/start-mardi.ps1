param([switch]$NoBrowser, [string]$LauncherRoot = $PSScriptRoot)
$ErrorActionPreference = 'Stop'
$projectRoot = [IO.Path]::GetFullPath((Join-Path $LauncherRoot '../..'))
$pythonPath = Join-Path $projectRoot 'venv/Scripts/python.exe'
try {
    if (-not (Test-Path -LiteralPath $pythonPath)) { throw '项目 Python 环境不存在，请先安装项目既有依赖。' }
    [Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
    $env:PYTHONIOENCODING = 'utf-8'
    Push-Location $projectRoot
    try {
        $resolvedPath = & $pythonPath -B -m src.dify_mardi.common --credentials-path
        if ($LASTEXITCODE -ne 0) { throw '无法定位原 Mardi 连接配置，请查看上方具体原因。' }
        $credentialsPath = ($resolvedPath | Out-String).Trim()
        if (-not [IO.Path]::IsPathRooted($credentialsPath)) { throw '连接配置检查未返回有效的绝对路径。' }
        $env:MARDI_SETTINGS_PATH = $credentialsPath
        Write-Output ('使用原连接配置：' + $credentialsPath)
        & $pythonPath -B -m src.dify_mardi.database
        if ($LASTEXITCODE -ne 0) { throw '商品数据库尚未就绪，未打开分析入口。' }
    } finally { Pop-Location }
    $dockerReady = $false
    & docker info --format '{{.ServerVersion}}' *> $null
    if ($LASTEXITCODE -eq 0) { $dockerReady = $true }
    if (-not $dockerReady) {
        Start-Process -FilePath 'C:/Program Files/Docker/Docker/Docker Desktop.exe' -WindowStyle Hidden
        for ($attempt = 0; $attempt -lt 60; $attempt++) {
            Start-Sleep -Seconds 2
            & docker info --format '{{.ServerVersion}}' *> $null
            if ($LASTEXITCODE -eq 0) { $dockerReady = $true; break }
        }
    }
    if (-not $dockerReady) { throw 'Docker Desktop 尚未就绪，请检查它的启动提示。' }
    Push-Location 'D:/dify/docker'
    try {
        & docker compose up -d --quiet-pull
        if ($LASTEXITCODE -ne 0) { throw 'Dify 容器启动失败。' }
    } finally { Pop-Location }
    $ready = $false
    try { $health = Invoke-RestMethod 'http://127.0.0.1:18081/health' -TimeoutSec 2; $ready = $health.service -eq 'dify-mardi' } catch { $ready = $false }
    if (-not $ready) {
        $logRoot = Join-Path $env:LOCALAPPDATA 'Dify/logs'
        New-Item -ItemType Directory -Path $logRoot -Force | Out-Null
        Start-Process -FilePath $pythonPath -ArgumentList '-B','-m','src.dify_mardi.server' -WorkingDirectory $projectRoot -WindowStyle Hidden -RedirectStandardOutput (Join-Path $logRoot 'mardi.stdout.log') -RedirectStandardError (Join-Path $logRoot 'mardi.stderr.log') | Out-Null
        for ($attempt = 0; $attempt -lt 30; $attempt++) {
            Start-Sleep -Seconds 1
            try { $health = Invoke-RestMethod 'http://127.0.0.1:18081/health' -TimeoutSec 2; $ready = $health.service -eq 'dify-mardi' } catch { $ready = $false }
            if ($ready) { break }
        }
    }
    if (-not $ready) { throw 'Mardi 连接服务启动失败，请查看本机 Dify/logs 目录。' }
    $connection = Get-Content -LiteralPath $credentialsPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $NoBrowser) { Start-Process $connection.apps.batch.web_url }
    Write-Output 'Mardi 工作流已经就绪。'
} catch {
    Write-Error ('Mardi 工作流启动失败：' + $_.Exception.Message)
    exit 1
}
