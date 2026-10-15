param(
    [Parameter(Mandatory = $true)]
    [string]$RepoRoot,
    [Parameter(Mandatory = $true)]
    [string]$PythonExecutable
)

$ErrorActionPreference = 'Stop'
$exitCode = 0
$startedByThisRun = $false
$repoPath = [System.IO.Path]::GetFullPath($RepoRoot)
$pythonPath = [System.IO.Path]::GetFullPath($PythonExecutable)
$runtimePath = Join-Path $repoPath '.tmp\dependencies\portable-pg\postgresql-17.11-3-windows-x64'
$pgCtlPath = Join-Path $runtimePath 'bin\pg_ctl.exe'
$dataPath = $null
$envFile = Join-Path $repoPath '.env'

function Read-DotEnvValue([string]$Name) {
    if (-not (Test-Path -LiteralPath $envFile -PathType Leaf)) {
        return $null
    }

    $prefix = [System.Text.RegularExpressions.Regex]::Escape($Name)
    foreach ($line in [System.IO.File]::ReadAllLines($envFile)) {
        if ($line -match "^\s*$prefix\s*=(.*)$") {
            $value = $Matches[1].Trim()
            if ($value.Length -ge 2 -and (($value.StartsWith('"') -and $value.EndsWith('"')) -or ($value.StartsWith("'") -and $value.EndsWith("'")))) {
                $value = $value.Substring(1, $value.Length - 2)
            }
            return $value
        }
    }
    return $null
}

try {
    if (-not (Test-Path -LiteralPath $pgCtlPath -PathType Leaf)) {
        throw 'The PostgreSQL runtime is missing from .tmp/dependencies/portable-pg.'
    }
    $configuredDataPath = Read-DotEnvValue 'POSTGRES_DATA_DIR'
    if (-not [string]::IsNullOrWhiteSpace($configuredDataPath)) {
        if (-not [IO.Path]::IsPathRooted($configuredDataPath)) {
            throw 'POSTGRES_DATA_DIR 必须是绝对路径。'
        }
        $dataPath = [IO.Path]::GetFullPath($configuredDataPath)
    } else {
        if ([string]::IsNullOrWhiteSpace($env:LOCALAPPDATA)) {
            throw '当前进程未设置 LOCALAPPDATA，无法定位现有 PostgreSQL 数据目录。'
        }
        $standardDataPath = Join-Path $env:LOCALAPPDATA 'ai-goofish-monitor-QB\postgresql\17\data'
        $dataPath = $standardDataPath
        if (-not [IO.Directory]::Exists($standardDataPath)) {
            $packagesRoot = Join-Path $env:LOCALAPPDATA 'Packages'
            $packageDataCandidates = @()
            if ([IO.Directory]::Exists($packagesRoot)) {
                foreach ($packageDirectory in [IO.Directory]::EnumerateDirectories($packagesRoot, 'OpenAI.Codex_*')) {
                    $candidate = Join-Path $packageDirectory 'LocalCache\Local\ai-goofish-monitor-QB\postgresql\17\data'
                    $candidateVersionPath = Join-Path $candidate 'PG_VERSION'
                    if ([IO.Directory]::Exists($candidate) -and [IO.File]::Exists($candidateVersionPath) -and
                        ([IO.File]::ReadAllText($candidateVersionPath, [Text.Encoding]::ASCII).Trim() -eq '17')) {
                        $packageDataCandidates += $candidate
                    }
                }
            }

            if ($packageDataCandidates.Count -eq 1) {
                $dataPath = $packageDataCandidates[0]
                Write-Host "已从 Codex 应用缓存定位到 PostgreSQL 17 数据目录：$dataPath"
            } elseif ($packageDataCandidates.Count -gt 1) {
                throw "Codex 应用缓存中发现多个 PostgreSQL 17 数据目录，拒绝自动选择：$($packageDataCandidates -join '; ')"
            } else {
                throw "未找到 PostgreSQL 17 数据目录。已检查标准路径 $standardDataPath 及 Codex 应用缓存；不会自动初始化。"
            }
        }
    }
    $runAs = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    try {
        $dataAttributes = [IO.File]::GetAttributes($dataPath)
    } catch {
        $reason = $_.Exception.GetBaseException()
        throw "无法核验现有 PostgreSQL 数据目录：$dataPath（运行账号：$runAs；原因：$($reason.GetType().Name)：$($reason.Message)）。不会自动初始化。"
    }
    if (($dataAttributes -band [IO.FileAttributes]::Directory) -eq 0) {
        throw "PostgreSQL 数据路径不是目录：$dataPath。不会自动初始化。"
    }
    $versionPath = Join-Path $dataPath 'PG_VERSION'
    try {
        $pgMajor = [IO.File]::ReadAllText($versionPath, [Text.Encoding]::ASCII).Trim()
    } catch {
        $reason = $_.Exception.GetBaseException()
        throw "无法读取现有 PostgreSQL 版本文件：$versionPath（原因：$($reason.GetType().Name)：$($reason.Message)）。已保留数据目录。"
    }
    if ($pgMajor -ne '17') {
        throw 'The existing PostgreSQL data directory is not PostgreSQL 17.'
    }
    if (-not (Test-Path -LiteralPath $pythonPath -PathType Leaf)) {
        throw 'The project virtual-environment Python executable was not found.'
    }

    $databaseUrl = Read-DotEnvValue 'DATABASE_URL'
    $databaseUri = $null
    if ([string]::IsNullOrWhiteSpace($databaseUrl) -or -not [System.Uri]::TryCreate($databaseUrl, [System.UriKind]::Absolute, [ref]$databaseUri)) {
        throw 'DATABASE_URL is missing or invalid.'
    }
    if ($databaseUri.Scheme -notmatch '^postgres(?:ql)?(?:\+[a-z0-9_]+)?$' -or $databaseUri.Host -notin @('localhost', '127.0.0.1', '::1')) {
        throw 'DATABASE_URL must point to a local PostgreSQL server for this startup mode.'
    }
    $databasePort = $databaseUri.Port
    if ($databasePort -lt 1 -or $databasePort -gt 65535) {
        $databasePort = 5432
    }

    $previousErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $statusOutput = & $pgCtlPath status -D $dataPath 2>&1
        $statusCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousErrorActionPreference
    }
    if ($statusCode -eq 0) {
        Write-Host 'PostgreSQL is already running; this script will leave it running when Web stops.'
    } else {
        Write-Host "Starting the existing PostgreSQL data directory on 127.0.0.1:$databasePort..."
        try {
            $ErrorActionPreference = 'Continue'
            & $pgCtlPath start -D $dataPath -w -t 60 -o "-h 127.0.0.1 -p $databasePort"
            $startCode = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $previousErrorActionPreference
        }
        if ($startCode -ne 0) {
            throw "PostgreSQL 启动失败（pg_ctl 退出码 $startCode）。数据目录未初始化或替换。"
        }
        $startedByThisRun = $true
        Write-Host 'PostgreSQL started.'
    }

    Write-Host 'Checking the PostgreSQL application connection...'
    & $pythonPath -c "from src.config import STORAGE_BACKEND; from src.storage import get_storage; s=get_storage(); exit(0 if STORAGE_BACKEND().lower()=='postgres' and s.__class__.__name__=='PostgresAdapter' else 1)" *> $null
    if ($LASTEXITCODE -ne 0) {
        Write-Host 'Initializing database tables if needed...'
        & $pythonPath -m src.storage.migration --create-tables-only *> $null
        if ($LASTEXITCODE -eq 0) {
            Write-Host 'Database table initialization completed.'
        } else {
            Write-Host 'Database initialization failed; check the configuration and retry from the Web interface.'
        }
    } else {
        Write-Host 'PostgreSQL connection is ready.'
    }

    Push-Location $repoPath
    try {
        & $pythonPath -u (Join-Path $repoPath 'web_server.py')
        $exitCode = $LASTEXITCODE
    } finally {
        Pop-Location
    }
} catch {
    Write-Host "[Error] $($_.Exception.Message)"
    $exitCode = 1
} finally {
    if ($startedByThisRun) {
        Write-Host 'Stopping PostgreSQL started by this script...'
        $previousErrorActionPreference = $ErrorActionPreference
        try {
            $ErrorActionPreference = 'Continue'
            $stopOutput = @(& $pgCtlPath stop -D $dataPath -m fast -w -t 60 2>&1)
            $stopCode = $LASTEXITCODE
        } finally {
            $ErrorActionPreference = $previousErrorActionPreference
        }
        if ($stopCode -ne 0) {
            $stopOutput | ForEach-Object { Write-Host $_ }
            Write-Host '[Warning] PostgreSQL did not report a clean stop; inspect its log before starting again.'
            if ($exitCode -eq 0) {
                $exitCode = 1
            }
        } else {
            Write-Host 'PostgreSQL stopped.'
        }
    }
}

exit $exitCode
