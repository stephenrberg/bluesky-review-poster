$ErrorActionPreference = "Stop"
$baseDir = $PSScriptRoot
$composeFile = Join-Path $baseDir "source-compose.yml"
$composeArgs = @("compose", "--project-directory", $baseDir, "-f", $composeFile)
$oldContainer = "bluesky-review-poster"
$newContainer = "letterboxd-bluesky-poster"
$volume = "letterboxd-bluesky-poster_letterboxd-bluesky-poster-data"
$lockFile = Join-Path (Join-Path $baseDir "backups") ".rebuild-in-progress"
$ownsLock = $false
$stopAttempted = $false

function Invoke-Docker {
    param([string[]]$DockerArguments, [switch]$AllowMissingFile)

    $previousPreference = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        $output = @(& docker @DockerArguments 2>&1)
        $exitCode = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $previousPreference
    }

    if ($exitCode -ne 0) {
        $message = ($output | Out-String).Trim()
        if ($AllowMissingFile -and $message -match 'Could not find the file .+ in container') {
            return $false
        }
        throw "Docker command failed: docker $($DockerArguments -join ' ')`n$message"
    }
    if ($AllowMissingFile) {
        return $true
    }
    return $output
}

function Test-Container {
    param([string]$Name)
    $names = @(Invoke-Docker -DockerArguments @("ps", "-a", "--filter", "name=^/${Name}$", "--format", "{{.Names}}"))
    return $names -contains $Name
}

try {
    if (Test-Path -LiteralPath $lockFile) {
        throw "An earlier rebuild did not finish. Inspect $lockFile and the backup, recover the correct state, and remove the marker before retrying."
    }
    if (-not (Test-Path -LiteralPath (Join-Path $baseDir "Auth.py") -PathType Leaf)) {
        throw "Auth.py is required in $baseDir; it is mounted into the container, not built into the image."
    }
    $backupDir = Join-Path (Join-Path $baseDir "backups") ("rebuild-" + (Get-Date -Format "yyyyMMdd-HHmmss") + "-" + [guid]::NewGuid().ToString("N"))
    $dataBackup = Join-Path $backupDir "Data"
    New-Item -ItemType Directory -Path $dataBackup -Force | Out-Null
    $lockStream = [System.IO.File]::Open($lockFile, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None)
    $ownsLock = $true
    $lockStream.Dispose()
    Set-Content -LiteralPath $lockFile -Value "Backup: $backupDir"

    $hasOld = Test-Container $oldContainer
    $hasNew = Test-Container $newContainer
    if (-not $hasOld -and -not $hasNew) {
        throw "Neither $oldContainer nor $newContainer exists. No state was changed."
    }
    if ($hasNew) {
        $labels = (Invoke-Docker -DockerArguments @("inspect", "--format", "{{json .Config.Labels}}", $newContainer) | Out-String) | ConvertFrom-Json
        if ($labels.'com.docker.compose.project' -ne "letterboxd-bluesky-poster" -or
            $labels.'com.docker.compose.service' -ne "letterboxd-bluesky-poster") {
            throw "$newContainer exists but does not belong to this Compose service."
        }
    }
    if ($hasOld -and $hasNew) {
        $oldRunning = (Invoke-Docker -DockerArguments @("inspect", "--format", "{{.State.Running}}", $oldContainer) | Out-String).Trim()
        if ($oldRunning -eq "true") {
            throw "Both containers exist and $oldContainer is running. Resolve which container owns the current state before rebuilding."
        }
    }

    if ($hasNew) {
        $source = $newContainer
    } else {
        $source = $oldContainer
        $volumes = @(Invoke-Docker -DockerArguments @("volume", "ls", "--filter", "name=^${volume}$", "--format", "{{.Name}}"))
        if ($volumes -contains $volume) {
            throw "The destination volume $volume already exists. Inspect it before migrating to avoid overwriting existing state."
        }
    }
    Set-Content -LiteralPath $lockFile -Value "Source: $source`r`nBackup: $backupDir"

    Write-Host "Building the source image before stopping $source..."
    Invoke-Docker -DockerArguments ($composeArgs + @("build")) | ForEach-Object { Write-Host $_ }

    Write-Host "Stopping $source and backing up its state to $backupDir..."
    $stopAttempted = $true
    Invoke-Docker -DockerArguments @("stop", $source) | ForEach-Object { Write-Host $_ }
    Invoke-Docker -DockerArguments @("cp", "${source}:/app/Data/.", $dataBackup) | ForEach-Object { Write-Host $_ }

    $registryDir = Join-Path $dataBackup "Configs"
    $registries = @(Get-ChildItem -LiteralPath $registryDir -Filter "*-registry.json" -File)
    if ($registries.Count -eq 0) {
        throw "No registry files found in $registryDir. The replacement will not be started."
    }

    $optionalFiles = @("pending_posts_queue.pkl", ".alert_cooldowns.json")
    $savedFiles = @()
    foreach ($file in $optionalFiles) {
        if (Invoke-Docker -DockerArguments @("cp", "${source}:/app/$file", (Join-Path $backupDir $file)) -AllowMissingFile) {
            $savedFiles += $file
        }
    }

    Write-Host "Creating the replacement without starting it..."
    Invoke-Docker -DockerArguments ($composeArgs + @("up", "--no-start", "--no-build")) | ForEach-Object { Write-Host $_ }
    Invoke-Docker -DockerArguments @("cp", "$dataBackup\.", "${newContainer}:/app/Data/") | ForEach-Object { Write-Host $_ }
    foreach ($file in $savedFiles) {
        Invoke-Docker -DockerArguments @("cp", (Join-Path $backupDir $file), "${newContainer}:/app/$file") | ForEach-Object { Write-Host $_ }
    }

    Write-Host "Starting the replacement..."
    Invoke-Docker -DockerArguments ($composeArgs + @("start")) | ForEach-Object { Write-Host $_ }
    Start-Sleep -Seconds 2
    $running = (Invoke-Docker -DockerArguments @("inspect", "--format", "{{.State.Running}}", $newContainer) | Out-String).Trim()
    if ($running -ne "true") {
        throw "$newContainer did not stay running. Inspect its logs and the backup before restarting."
    }
    Remove-Item -LiteralPath $lockFile
    $ownsLock = $false
    Write-Host "Rebuild complete. State backup: $backupDir"
    if ($source -eq $oldContainer) {
        Write-Host "The original $oldContainer container remains stopped."
    }
} catch {
    if ($ownsLock -and -not $stopAttempted) {
        Remove-Item -LiteralPath $lockFile
    }
    Write-Error "Rebuild failed: $_`nIf a container was stopped, it has not been restarted automatically. Check the backup and container state before restarting anything."
    exit 1
}
