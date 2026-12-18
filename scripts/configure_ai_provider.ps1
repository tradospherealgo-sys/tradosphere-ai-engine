<#
.SYNOPSIS
    Securely configures an AI provider key and active provider selection in .env without echoing secrets.
.DESCRIPTION
    Prompts interactively via SecureString for the selected provider's API key (if required),
    updates .env (preserving all unrelated settings including DATABASE_URL), and verifies
    provider status through Tradosphere's sanitized AiProviderRegistry without printing keys.
#>
[CmdletBinding()]
param(
    [ValidateSet("disabled", "openai", "gemini", "anthropic", "groq", "openrouter", "openai_compatible", "local_openai")]
    [string]$Provider = "gemini",
    [string]$Model = "",
    [string]$BaseUrl = "",
    [switch]$RunLiveHealthCheck
)

$ErrorActionPreference = "Stop"
$repoRoot = Split-Path -Parent $PSScriptRoot
$envPath = Join-Path $repoRoot ".env"
$examplePath = Join-Path $repoRoot ".env.example"
$pyExe = Join-Path $repoRoot ".venv\Scripts\python.exe"

if (-not (Test-Path $envPath)) {
    if (Test-Path $examplePath) {
        Copy-Item $examplePath $envPath
    } else {
        throw ".env and .env.example not found in $repoRoot"
    }
}

$keyVarMap = @{
    "openai"            = "OPENAI_API_KEY"
    "gemini"            = "GEMINI_API_KEY"
    "anthropic"         = "ANTHROPIC_API_KEY"
    "groq"              = "GROQ_API_KEY"
    "openrouter"        = "OPENROUTER_API_KEY"
    "openai_compatible" = "AI_API_KEY"
    "local_openai"      = "LOCAL_AI_API_KEY"
}
$modelVarMap = @{
    "openai"            = "OPENAI_MODEL"
    "gemini"            = "GEMINI_MODEL"
    "anthropic"         = "ANTHROPIC_MODEL"
    "groq"              = "GROQ_MODEL"
    "openrouter"        = "OPENROUTER_MODEL"
    "openai_compatible" = "AI_MODEL"
    "local_openai"      = "LOCAL_AI_MODEL"
}
$baseUrlVarMap = @{
    "openai"            = "OPENAI_BASE_URL"
    "gemini"            = "GEMINI_BASE_URL"
    "anthropic"         = "ANTHROPIC_BASE_URL"
    "groq"              = "GROQ_BASE_URL"
    "openrouter"        = "OPENROUTER_BASE_URL"
    "openai_compatible" = "AI_API_BASE_URL"
    "local_openai"      = "LOCAL_AI_BASE_URL"
}

$apiPtr = [IntPtr]::Zero
$apiPlain = $null
try {
    $updates = @{}
    if ($Provider -eq "disabled") {
        $updates["AI_ENABLED"] = "false"
        $updates["AI_PROVIDER"] = "disabled"
    } else {
        $updates["AI_ENABLED"] = "true"
        $updates["AI_PROVIDER"] = $Provider
        if ($Provider -eq "local_openai") {
            $updates["LOCAL_AI_ENABLED"] = "true"
            $secureKey = Read-Host -Prompt "Enter API key for local_openai (press Enter if none required)" -AsSecureString
        } else {
            $secureKey = Read-Host -Prompt "Enter API key for provider '$Provider' (input hidden)" -AsSecureString
        }
        $apiPtr = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secureKey)
        $apiPlain = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($apiPtr)
        if ($Provider -ne "local_openai" -and [string]::IsNullOrWhiteSpace($apiPlain)) {
            throw "API key cannot be empty for provider '$Provider'."
        }
        if (-not [string]::IsNullOrWhiteSpace($apiPlain)) {
            $updates[$keyVarMap[$Provider]] = $apiPlain.Trim()
        }
        if (-not [string]::IsNullOrWhiteSpace($Model)) {
            $updates[$modelVarMap[$Provider]] = $Model.Trim()
        }
        if (-not [string]::IsNullOrWhiteSpace($BaseUrl)) {
            $updates[$baseUrlVarMap[$Provider]] = $BaseUrl.Trim()
        }
    }

    $lines = Get-Content $envPath -Encoding UTF8
    $seen = @{}
    $out = New-Object System.Collections.Generic.List[string]
    foreach ($line in $lines) {
        $matched = $false
        foreach ($k in $updates.Keys) {
            if ($line -match "^\s*#?\s*$([Regex]::Escape($k))\s*=" -and -not $seen.ContainsKey($k)) {
                $out.Add("$k=$($updates[$k])")
                $seen[$k] = $true
                $matched = $true
                break
            }
        }
        if (-not $matched) {
            $out.Add($line)
        }
    }
    foreach ($k in $updates.Keys) {
        if (-not $seen.ContainsKey($k)) {
            $out.Add("$k=$($updates[$k])")
        }
    }

    $utf8NoBom = New-Object System.Text.UTF8Encoding($false)
    [System.IO.File]::WriteAllLines($envPath, $out, $utf8NoBom)
    Write-Host "Updated .env cleanly for AI provider '$Provider'." -ForegroundColor Green

    if ($RunLiveHealthCheck -and $Provider -ne "disabled") {
        Push-Location $repoRoot
        try {
            & $pyExe -c "import asyncio, json; from app.config import Settings; from app.ai.provider import AiProviderRegistry; s = Settings(); reg = AiProviderRegistry(s); st = asyncio.run(reg.check_health(s.ai_provider)); print(json.dumps(st.model_dump(mode='json'), indent=2))"
            if ($LASTEXITCODE -ne 0) { throw "AI provider health check failed." }
        } finally {
            Pop-Location
        }
    }
}
finally {
    if ($apiPtr -ne [IntPtr]::Zero) { [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($apiPtr) }
    $apiPlain = $null
}
