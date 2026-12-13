#requires -Version 5.1
[CmdletBinding()]
param()

$ErrorActionPreference = "Stop"
$repoRoot = (Resolve-Path (Join-Path $PSScriptRoot "..")).Path
Push-Location $repoRoot

try {
    if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
        throw "Docker CLI 未找到。请先安装 Docker Desktop。"
    }
    & docker info *> $null
    if ($LASTEXITCODE -ne 0) {
        throw "Docker Desktop 尚未就绪。请先启动 Docker Desktop，等引擎运行后重试。"
    }

    $py = Get-Command py -ErrorAction SilentlyContinue
    if (-not $py) {
        throw "未找到 Python Launcher。请安装 Python 3.12 后重试。"
    }

    $python = Join-Path $repoRoot ".venv\Scripts\python.exe"
    if (-not (Test-Path $python)) {
        & $py.Source -3.12 -m venv .venv
        if ($LASTEXITCODE -ne 0) {
            throw "创建 Python 3.12 虚拟环境失败。"
        }
    }

    & $python -m pip install --disable-pip-version-check -e ".[dev]"
    if ($LASTEXITCODE -ne 0) {
        throw "安装依赖失败；检查网络连接后重试。"
    }

    & docker compose up -d db
    if ($LASTEXITCODE -ne 0) {
        throw "启动项目数据库失败。现有卷未删除；检查 Docker Desktop 状态后重试。"
    }

    $deadline = [DateTime]::UtcNow.AddSeconds(90)
    $health = ""
    while ([DateTime]::UtcNow -lt $deadline) {
        $health = (& docker inspect --format '{{.State.Health.Status}}' harness-db 2>$null | Out-String).Trim()
        if ($LASTEXITCODE -eq 0 -and $health -eq "healthy") {
            break
        }
        if ($health -eq "unhealthy") {
            throw "PostgreSQL healthcheck 返回 unhealthy。"
        }
        Start-Sleep -Seconds 2
    }
    if ($health -ne "healthy") {
        throw "PostgreSQL 在 90 秒内未就绪；没有删除或重建数据库卷。"
    }

    $oldDatabaseUrl = $env:DATABASE_URL
    $oldProvider = $env:HARNESS_PROVIDER
    $oldPythonUtf8 = $env:PYTHONUTF8
    try {
        # 使用项目自己的 compose 数据库，不会误写到用户配置的远程数据库。
        $env:DATABASE_URL = "postgresql://harness:harness@127.0.0.1:5433/harness"
        $env:HARNESS_PROVIDER = "mock"
        # Windows PowerShell 5.1 的默认代码页可能让 Python 的中文输出变成乱码。
        $env:PYTHONUTF8 = "1"

        & $python -m harness.db migrate
        if ($LASTEXITCODE -ne 0) {
            throw "数据库迁移失败。"
        }

        $harness = Join-Path $repoRoot ".venv\Scripts\harness.exe"
        & $harness demo
        if ($LASTEXITCODE -ne 0) {
            throw "Demo 运行失败。"
        }
    }
    finally {
        $env:DATABASE_URL = $oldDatabaseUrl
        $env:HARNESS_PROVIDER = $oldProvider
        $env:PYTHONUTF8 = $oldPythonUtf8
    }
}
finally {
    Pop-Location
}
