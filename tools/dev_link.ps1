param(
    [switch]$Unlink,
    [string]$BlenderVersion = '5.2'
)

# Points Blender's user add-on folder at this repository's source folder with
# a directory junction, so a normal Blender launch always loads the current
# code. Junctions need no administrator rights or Developer Mode.

$ErrorActionPreference = 'Stop'

try {
    $repoRoot = Split-Path -Parent $PSScriptRoot
    $addonName = 'tf2-workshop-toolkit'
    $sourceRoot = (Resolve-Path -LiteralPath (Join-Path $repoRoot $addonName)).Path
    if (-not (Test-Path -LiteralPath (Join-Path $sourceRoot '__init__.py'))) {
        throw "Add-on entry point is missing from $sourceRoot"
    }

    $scriptsDir = Join-Path $env:APPDATA "Blender Foundation\Blender\$BlenderVersion\scripts"
    $addonsDir = Join-Path $scriptsDir 'addons'
    $linkPath = Join-Path $addonsDir $addonName
    $existing = Get-Item -LiteralPath $linkPath -Force -ErrorAction SilentlyContinue
    $isLink = $existing -and ($existing.Attributes -band [IO.FileAttributes]::ReparsePoint)

    if ($Unlink) {
        if (-not $existing) {
            Write-Host "Nothing to remove: $linkPath does not exist."
        }
        elseif (-not $isLink) {
            throw "$linkPath is a real folder, not a dev link. Left it untouched."
        }
        else {
            # rmdir without /s removes only the link; the source stays intact.
            cmd /c rmdir "$linkPath"
            if ($LASTEXITCODE -ne 0) { throw "Could not remove $linkPath" }
            Write-Host "Removed the dev link. Install the ZIP from dist to go back to a release copy."
        }
        exit 0
    }

    if ($isLink) {
        $target = @($existing.Target)[0]
        if ($target -and ([IO.Path]::GetFullPath($target).TrimEnd('\') -ieq $sourceRoot.TrimEnd('\'))) {
            Write-Host "Already linked: $linkPath -> $sourceRoot"
            Write-Host 'Just start Blender to load the current code.'
            exit 0
        }
        cmd /c rmdir "$linkPath"
        if ($LASTEXITCODE -ne 0) { throw "Could not remove the old link at $linkPath" }
        Write-Host "Removed an old link that pointed to $target"
    }
    elseif ($existing) {
        # An installed release copy lives here. Move it aside rather than delete it.
        $backupDir = Join-Path $scriptsDir 'addon_backups'
        New-Item -ItemType Directory -Path $backupDir -Force | Out-Null
        $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
        $backupPath = Join-Path $backupDir "$addonName-$stamp"
        Move-Item -LiteralPath $linkPath -Destination $backupPath
        Write-Host "Moved the installed copy to $backupPath"
    }

    New-Item -ItemType Directory -Path $addonsDir -Force | Out-Null
    New-Item -ItemType Junction -Path $linkPath -Target $sourceRoot | Out-Null
    Write-Host "Linked: $linkPath -> $sourceRoot"
    Write-Host ''
    Write-Host "Blender $BlenderVersion now loads Workshop Toolkit straight from this folder."
    Write-Host 'Restart Blender once. After that, just open Blender to see your latest edits,'
    Write-Host 'or use F3 > Reload Scripts in an open session.'
    Write-Host 'If the add-on is not ticked in Preferences > Add-ons, enable it once.'

    if (Get-Process -Name blender -ErrorAction SilentlyContinue) {
        Write-Host ''
        Write-Host 'Blender is running right now. Save your work and restart it to pick up the link.'
    }
}
catch {
    Write-Error $_
    exit 1
}
