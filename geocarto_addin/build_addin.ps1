<#
.SYNOPSIS
    Builds the GeoCarto HTTP Bridge Add-In for the ArcGIS Pro installed on this machine and packs it
    into an .esriAddinX package.

.DESCRIPTION
    1. Locates ArcGIS Pro through the registry (HKLM\SOFTWARE\ESRI\ArcGISPro, InstallDir); the
       standard folder "C:\Program Files\ArcGIS\Pro\" is only used when the key is missing.
    2. Reads the .NET version Pro runs on (bin\ArcGISPro.runtimeconfig.json) and targets it, because
       the Pro SDK assemblies cannot be compiled against from an older framework.
    3. Runs "dotnet build -c Release" (no NuGet packages are needed, so no network is used).
    4. Packs Config.daml and Install\GeoCartoBridge.dll into GeoCartoBridge.esriAddinX.  The ArcGIS
       SDK assemblies are never copied into the package: Pro supplies them at run time.

    The last lines of output are "key=value" pairs for scripts:
      addinx=<package path>  target=<built dll>  selfcheck=<host dll>  pro_dir=<folder>
      pro_version=<x.y.z.w>  target_framework=<tfm>  desktop_version=<x.y>

.PARAMETER Configuration
    Build configuration, default Release.

.PARAMETER ProDir
    ArcGIS Pro installation folder.  Default: the registry value, else the standard folder.

.PARAMETER DesktopVersion
    desktopVersion written into the packaged Config.daml, i.e. the oldest ArcGIS Pro the package can be
    loaded into.  Default: the major.minor version of the installed Pro (the package is compiled and
    linked against exactly that Pro).  The source Config.daml keeps 3.3 as the documented baseline.

.PARAMETER ArtifactsPath
    Folder for the bin\obj build output of both projects (dotnet --artifacts-path).
    Default: <script folder>\obj, which is ignored by git.

.PARAMETER OutDir
    Directory for GeoCartoBridge.esriAddinX.  Default: <script folder>\dist.

.PARAMETER SkipSelfCheck
    Do not build the self-check host (geocarto_addin\selfcheck), only the Add-In.

.EXAMPLE
    .\build_addin.ps1
    .\build_addin.ps1 -ArtifactsPath $env:TEMP\gc -OutDir $env:TEMP\gc\dist
#>
[CmdletBinding()]
param(
    [string]$Configuration = 'Release',
    [string]$ProDir = '',
    [string]$DesktopVersion = '',
    [string]$ArtifactsPath = '',
    [string]$OutDir = '',
    [switch]$SkipSelfCheck
)

Set-StrictMode -Version 2.0
$ErrorActionPreference = 'Stop'
$env:DOTNET_CLI_TELEMETRY_OPTOUT = '1'
$env:DOTNET_NOLOGO = '1'
$env:DOTNET_SKIP_FIRST_TIME_EXPERIENCE = '1'
$env:DOTNET_CLI_UI_LANGUAGE = 'en'

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$project = Join-Path $scriptDir 'GeoCartoBridge.csproj'
$selfCheckProject = Join-Path $scriptDir 'selfcheck\SelfCheck.csproj'
$daml = Join-Path $scriptDir 'Config.daml'
$sdkFiles = @(
    'bin\ArcGIS.Core.dll',
    'bin\ArcGIS.Desktop.Framework.dll',
    'bin\Extensions\Core\ArcGIS.Desktop.Core.dll',
    'bin\Extensions\Mapping\ArcGIS.Desktop.Mapping.dll',
    'bin\Extensions\Layout\ArcGIS.Desktop.Layouts.dll',
    'bin\Extensions\Geoprocessing\ArcGIS.Desktop.GeoProcessing.dll'
)

function Get-ProInstallDir([string]$override) {
    if ($override -ne '') {
        return @{ Path = $override.TrimEnd('\'); Source = 'parameter' }
    }
    try {
        $base = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::LocalMachine, [Microsoft.Win32.RegistryView]::Registry64)
        try {
            $key = $base.OpenSubKey('SOFTWARE\ESRI\ArcGISPro')
            if ($key -ne $null) {
                $value = $key.GetValue('InstallDir')
                if ($value -ne $null -and "$value".Trim() -ne '') {
                    return @{ Path = "$value".Trim().TrimEnd('\'); Source = 'registry' }
                }
            }
        }
        finally { $base.Close() }
    }
    catch {
        Write-Verbose "registry lookup failed: $_"
    }
    if (Test-Path -LiteralPath 'C:\Program Files\ArcGIS\Pro\bin\ArcGIS.Core.dll') {
        return @{ Path = 'C:\Program Files\ArcGIS\Pro'; Source = 'standard folder' }
    }
    throw 'ArcGIS Pro was not found: the registry key HKLM\SOFTWARE\ESRI\ArcGISPro has no InstallDir and the standard folder is missing. Pass -ProDir <folder>.'
}

$pro = Get-ProInstallDir $ProDir
$proDir = $pro.Path
$missing = @($sdkFiles | Where-Object { -not (Test-Path -LiteralPath (Join-Path $proDir $_) -PathType Leaf) })
if ($missing.Count -gt 0) {
    throw ("ArcGIS Pro SDK assemblies are missing under '{0}':" -f $proDir + [Environment]::NewLine + ($missing -join [Environment]::NewLine))
}
$proVersion = (Get-Item -LiteralPath (Join-Path $proDir 'bin\ArcGISPro.exe')).VersionInfo.FileVersion.Trim()
if ($proVersion -eq '') { $proVersion = 'unknown' }

# The .NET version Pro runs on decides the target framework (Pro 3.7: net10.0; Pro 3.3-3.5: net8.0).
$targetFramework = 'net8.0-windows'
$runtimeConfig = Join-Path $proDir 'bin\ArcGISPro.runtimeconfig.json'
if (Test-Path -LiteralPath $runtimeConfig -PathType Leaf) {
    $match = [regex]::Match((Get-Content -LiteralPath $runtimeConfig -Raw), '"tfm"\s*:\s*"(net[0-9.]+)"')
    if ($match.Success) { $targetFramework = $match.Groups[1].Value + '-windows' }
}

$damlText = Get-Content -LiteralPath $daml -Raw -Encoding UTF8
$declared = [regex]::Match($damlText, 'desktopVersion="([^"]+)"')
if (-not $declared.Success) { throw 'Config.daml has no desktopVersion attribute.' }
if ($DesktopVersion -ne '') {
    $desktopVersion = $DesktopVersion
}
else {
    # The package is compiled against the installed Pro and targets the .NET version that Pro runs on,
    # so that Pro is the oldest version it can be loaded into.
    $desktopVersion = '{0}.{1}' -f $proVersion.Split('.')[0], $proVersion.Split('.')[1]
}

$dotnet = Get-Command -Name dotnet -ErrorAction SilentlyContinue
if ($dotnet -eq $null) { throw 'The .NET SDK (dotnet) is not on PATH; install it and retry.' }

$common = @('-c', $Configuration, '--nologo', '-v', 'minimal', "-p:ProDir=$proDir", "-p:ProTargetFramework=$targetFramework")
# Both projects always write into one artifacts folder (bin\ and obj\ below it), so the Add-In and the
# self-check host share it and the source tree only ever sees the git-ignored obj\ and dist\ folders.
if ($ArtifactsPath -eq '') { $ArtifactsPath = Join-Path $scriptDir 'obj' }
$resolvedArtifacts = [System.IO.Path]::GetFullPath($ArtifactsPath)
$common += @('--artifacts-path', $resolvedArtifacts)
$binRoot = Join-Path $resolvedArtifacts 'bin'

function Invoke-DotNet([string[]]$dotnetArgs) {
    & $dotnet.Source @dotnetArgs
    if ($LASTEXITCODE -ne 0) { throw ("dotnet " + $dotnetArgs[0] + " failed with exit code " + $LASTEXITCODE + ".") }
}

# The newest built copy of one assembly below the bin root (reference assemblies excluded).
function Find-BuiltAssembly([string]$root, [string]$assemblyName) {
    if (-not (Test-Path -LiteralPath $root -PathType Container)) { return $null }
    $found = Get-ChildItem -LiteralPath $root -Recurse -Filter ($assemblyName + '.dll') -File |
        Where-Object { $_.FullName -notmatch '\\ref\\|\\refint\\' } |
        Sort-Object -Property LastWriteTimeUtc -Descending | Select-Object -First 1
    if ($found -eq $null) { return $null }
    return $found.FullName
}

Write-Host ("ArcGIS Pro {0} ({1})" -f $proVersion, $pro.Source)
Write-Host ("Pro folder      {0}" -f $proDir)
Write-Host ("Target          {0}" -f $targetFramework)
Write-Host ("desktopVersion  {0}" -f $desktopVersion)

Invoke-DotNet (@('build', $project) + $common)
$targetPath = Find-BuiltAssembly $binRoot 'GeoCartoBridge'
if ($targetPath -eq $null -or -not (Test-Path -LiteralPath $targetPath -PathType Leaf)) {
    throw 'The compiled GeoCartoBridge.dll was not found; the build output above explains why.'
}

$selfCheckPath = ''
if (-not $SkipSelfCheck) {
    Invoke-DotNet (@('build', $selfCheckProject) + $common)
    $built = Find-BuiltAssembly $binRoot 'GeoCartoBridge.SelfCheck'
    if ($built -ne $null) { $selfCheckPath = $built }
}

# ---- package ------------------------------------------------------------------------------------
if ($OutDir -eq '') { $OutDir = Join-Path $scriptDir 'dist' }
$OutDir = [System.IO.Path]::GetFullPath($OutDir)
$package = Join-Path $OutDir 'GeoCartoBridge.esriAddinX'
$stage = Join-Path ([System.IO.Path]::GetTempPath()) ('GeoCartoBridge_' + [Guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path (Join-Path $stage 'Install') -Force | Out-Null
try {
    $packagedDaml = Join-Path $stage 'Config.daml'
    [System.IO.File]::WriteAllText($packagedDaml, $damlText.Replace($declared.Value, ('desktopVersion="{0}"' -f $desktopVersion)), (New-Object System.Text.UTF8Encoding($false)))
    Copy-Item -LiteralPath $targetPath -Destination (Join-Path $stage 'Install\GeoCartoBridge.dll') -Force
    $unexpected = @(Get-ChildItem -LiteralPath $stage -Recurse -File | Where-Object { $_.Name -like 'ArcGIS.*' })
    if ($unexpected.Count -gt 0) { throw ('ArcGIS SDK assemblies must never be packaged: ' + (($unexpected | ForEach-Object { $_.Name }) -join ', ')) }
    New-Item -ItemType Directory -Path $OutDir -Force | Out-Null
    if (Test-Path -LiteralPath $package) { Remove-Item -LiteralPath $package -Force }
    Add-Type -AssemblyName System.IO.Compression | Out-Null
    Add-Type -AssemblyName System.IO.Compression.FileSystem | Out-Null
    $zip = [System.IO.Compression.ZipFile]::Open($package, [System.IO.Compression.ZipArchiveMode]::Create)
    try {
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, $packagedDaml, 'Config.daml', [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
        [System.IO.Compression.ZipFileExtensions]::CreateEntryFromFile($zip, (Join-Path $stage 'Install\GeoCartoBridge.dll'), 'Install/GeoCartoBridge.dll', [System.IO.Compression.CompressionLevel]::Optimal) | Out-Null
    }
    finally { $zip.Dispose() }
}
finally {
    if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
}

Write-Host ("Package         {0} ({1} bytes)" -f $package, (Get-Item -LiteralPath $package).Length)
Write-Output ("addinx=" + $package)
Write-Output ("target=" + $targetPath)
Write-Output ("selfcheck=" + $selfCheckPath)
Write-Output ("pro_dir=" + $proDir)
Write-Output ("pro_version=" + $proVersion)
Write-Output ("target_framework=" + $targetFramework)
Write-Output ("desktop_version=" + $desktopVersion)
