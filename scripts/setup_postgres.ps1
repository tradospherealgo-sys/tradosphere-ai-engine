<#
.SYNOPSIS
    Securely provisions the local PostgreSQL 16 database and non-superuser application role for Tradosphere AI.
.DESCRIPTION
    Prompts interactively for PostgreSQL admin credentials and a dedicated application role password
    using SecureString (no secrets are echoed or logged). Creates/updates the non-superuser role,
    creates/claims ownership of the target database, grants schema permissions, updates .env
    without overwriting unrelated settings, runs Alembic migrations, and verifies connectivity.
#>
[CmdletBinding()]
param(
    [string]$PgBinDir = "C:\Program Files\PostgreSQL\16\bin",
    [string]$PgHost = "127.0.0.1",
    [int]$PgPort = 5432,
    [string]$AdminUser = "postgres",
    [string]$AppUser = "tradosphere",
    [string]$DatabaseName = "tradosphere"
)

$ErrorActionPreference = "Stop"

if ($AppUser -notmatch '^[a-zA-Z_][a-zA-Z0-9_]*$') {
    throw "Invalid AppUser identifier '$AppUser'. Use only letters, digits, and underscores."
}
if ($DatabaseName -notmatch '^[a-zA-Z_][a-zA-Z0-9_]*$') {
    throw "Invalid DatabaseName identifier '$DatabaseName'. Use only letters, digits, and underscores."
}

$psql = Join-Path $PgBinDir "psql.exe"
if (-not (Test-Path $psql)) {
    throw "psql.exe not found at $psql. Install PostgreSQL 16 or pass -PgBinDir."
}

$repoRoot = Split-Path -Parent $PSScriptRoot
$pyExe = Join-Path $repoRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $pyExe)) {
    throw "Python virtual environment not found at $pyExe"
}

$adminSecure = Read-Host -Prompt "Enter PostgreSQL superuser ($AdminUser) password" -AsSecureString
$appSecure = Read-Host -Prompt "Enter password for dedicated non-superuser app role ($AppUser)" -AsSecureString

$adminPtr = [IntPtr]::Zero
$appPtr = [IntPtr]::Zero
$adminPlain = $null
$appPlain = $null

try {
    $adminPtr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($adminSecure)
    $appPtr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($appSecure)
    $adminPlain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($adminPtr)
    $appPlain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($appPtr)

    if ([string]::IsNullOrEmpty($adminPlain)) {
        throw "PostgreSQL superuser password cannot be empty."
    }
    if ([string]::IsNullOrEmpty($appPlain)) {
        throw "Application role password cannot be empty."
    }

    $env:PGPASSWORD = $adminPlain
    $escapedAppPass = $appPlain.Replace("'", "''")
    # Pick a distinct dollar-quote delimiter that never collides with characters inside the password
    $dollarTag = "trado_setup_" + ([guid]::NewGuid().ToString("N").Substring(0, 12))
    while ($appPlain.Contains("`$$dollarTag`$")) {
        $dollarTag = "trado_setup_" + ([guid]::NewGuid().ToString("N").Substring(0, 12))
    }

    Write-Host "Ensuring non-superuser role '$AppUser'..." -ForegroundColor Cyan
    $roleSql = @"
DO `$$dollarTag`$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '$AppUser') THEN
        EXECUTE format('CREATE ROLE %I WITH LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT', '$AppUser', '$escapedAppPass');
    ELSE
        EXECUTE format('ALTER ROLE %I WITH LOGIN PASSWORD %L NOSUPERUSER NOCREATEDB NOCREATEROLE', '$AppUser', '$escapedAppPass');
    END IF;
END
`$$dollarTag`$;
"@
    $roleSql | & $psql -h $PgHost -p $PgPort -U $AdminUser -d postgres -v ON_ERROR_STOP=1
    if ($LASTEXITCODE -ne 0) {
        throw "Failed creating/updating role '$AppUser'. Verify superuser password and PostgreSQL service status."
    }

    Write-Host "Checking database '$DatabaseName'..." -ForegroundColor Cyan
    $dbExistsRaw = & $psql -h $PgHost -p $PgPort -U $AdminUser -d postgres -v ON_ERROR_STOP=1 -tAc "SELECT 1 FROM pg_database WHERE datname = '$DatabaseName';"
    if ($LASTEXITCODE -ne 0) {
        throw "Failed querying pg_database for '$DatabaseName'."
    }
    $dbExists = ("$dbExistsRaw").Trim()

    if ($dbExists -ne "1") {
        Write-Host "Creating database '$DatabaseName' owned by '$AppUser'..." -ForegroundColor Cyan
        & $psql -h $PgHost -p $PgPort -U $AdminUser -d postgres -v ON_ERROR_STOP=1 -c "CREATE DATABASE `"$DatabaseName`" OWNER `"$AppUser`";"
        if ($LASTEXITCODE -ne 0) {
            throw "Failed creating database '$DatabaseName'."
        }
    } else {
        Write-Host "Database '$DatabaseName' already exists; verifying ownership..." -ForegroundColor Cyan
        & $psql -h $PgHost -p $PgPort -U $AdminUser -d postgres -v ON_ERROR_STOP=1 -c "ALTER DATABASE `"$DatabaseName`" OWNER TO `"$AppUser`";"
        if ($LASTEXITCODE -ne 0) {
            throw "Failed setting owner '$AppUser' on existing database '$DatabaseName'."
        }
    }

    Write-Host "Granting public schema and default privileges to '$AppUser'..." -ForegroundColor Cyan
    $permSql = @"
GRANT USAGE, CREATE ON SCHEMA public TO "$AppUser";
GRANT ALL PRIVILEGES ON ALL TABLES IN SCHEMA public TO "$AppUser";
GRANT ALL PRIVILEGES ON ALL SEQUENCES IN SCHEMA public TO "$AppUser";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON TABLES TO "$AppUser";
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT ALL ON SEQUENCES TO "$AppUser";
"@
    $permSql | & $psql -h $PgHost -p $PgPort -U $AdminUser -d $DatabaseName -v ON_ERROR_STOP=1
    if ($LASTEXITCODE -ne 0) {
        throw "Failed granting schema privileges on '$DatabaseName' to '$AppUser'."
    }

    $envPath = Join-Path $repoRoot ".env"
    $examplePath = Join-Path $repoRoot ".env.example"
    if (-not (Test-Path $envPath) -and (Test-Path $examplePath)) {
        Copy-Item $examplePath $envPath
    }

    $encodedPass = [Uri]::EscapeDataString($appPlain)
    $dbUrl = "postgresql+psycopg://${AppUser}:${encodedPass}@${PgHost}:${PgPort}/${DatabaseName}"

    $lines = if (Test-Path $envPath) { Get-Content $envPath -Encoding UTF8 } else { @() }
    $hasActiveUrl = $false
    foreach ($l in $lines) {
        if ($l -match '^\s*DATABASE_URL\s*=') {
            $hasActiveUrl = $true
            break
        }
    }

    $updated = New-Object System.Collections.Generic.List[string]
    $seenEnabled = $false
    $seenUrl = $false
    foreach ($line in $lines) {
        if ($line -match '^\s*DATABASE_ENABLED\s*=') {
            $updated.Add("DATABASE_ENABLED=true")
            $seenEnabled = $true
        } elseif ($line -match '^\s*DATABASE_URL\s*=') {
            if (-not $seenUrl) {
                $updated.Add("DATABASE_URL=$dbUrl")
                $seenUrl = $true
            }
        } elseif (-not $hasActiveUrl -and $line -match '^\s*#\s*DATABASE_URL\s*=') {
            if (-not $seenUrl) {
                $updated.Add("DATABASE_URL=$dbUrl")
                $seenUrl = $true
            }
        } else {
            $updated.Add($line)
        }
    }
    if (-not $seenEnabled) { $updated.Add("DATABASE_ENABLED=true") }
    if (-not $seenUrl) { $updated.Add("DATABASE_URL=$dbUrl") }

    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllLines($envPath, $updated, $utf8NoBom)

    Write-Host "Running Alembic migrations against '$DatabaseName' as '$AppUser'..." -ForegroundColor Cyan
    $env:DATABASE_URL = $dbUrl
    Push-Location $repoRoot
    try {
        & $pyExe -m alembic upgrade head
        if ($LASTEXITCODE -ne 0) { throw "Alembic migration failed." }

        & $pyExe -m alembic current
        if ($LASTEXITCODE -ne 0) { throw "Alembic current revision check failed." }

        & $pyExe -c "from app.config import Settings; from app.database.session import DatabaseManager; s = Settings(); db = DatabaseManager.from_settings(s); st = db.connect(); print('DB status:', st.status, 'dialect:', st.dialect, 'connected:', st.connected); assert st.connected; db.close()"
        if ($LASTEXITCODE -ne 0) { throw "SQLAlchemy application connection verification failed." }
    }
    finally {
        Pop-Location
    }

    Write-Host "PostgreSQL provisioning, migrations, and SQLAlchemy verification completed successfully." -ForegroundColor Green
}
finally {
    $env:PGPASSWORD = ""
    $env:DATABASE_URL = ""
    if ($adminPtr -ne [IntPtr]::Zero) { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($adminPtr) }
    if ($appPtr -ne [IntPtr]::Zero) { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($appPtr) }
    $adminPlain = $null
    $appPlain = $null
    $escapedAppPass = $null
    $dbUrl = $null
}
