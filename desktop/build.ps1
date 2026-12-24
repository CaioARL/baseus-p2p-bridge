# Builds Câmeras.exe with the C# compiler that ships with Windows (.NET
# Framework 4.8): no SDK to install. The WebView2 SDK comes from NuGet once,
# is checked for Microsoft's signature, and is packed inside the .exe.
#
#   powershell -ExecutionPolicy Bypass -File desktop\build.ps1
#   powershell -ExecutionPolicy Bypass -File desktop\build.ps1 -Out "C:\caminho\Câmeras.exe"

param(
    [string]$Out = (Join-Path ([Environment]::GetFolderPath('Desktop')) 'Câmeras.exe')
)
$ErrorActionPreference = 'Stop'
$here = $PSScriptRoot
$version = '1.0.4402.50'
# A short cache path: the package's own folders overflow Windows' 260-character limit
# when they sit inside a deep project folder.
$deps = Join-Path $env:TEMP "cameras-build\webview2-$version"
$wanted = @{
    'lib/net462/Microsoft.Web.WebView2.Core.dll'     = 'Microsoft.Web.WebView2.Core.dll'
    'lib/net462/Microsoft.Web.WebView2.WinForms.dll' = 'Microsoft.Web.WebView2.WinForms.dll'
    'runtimes/win-x64/native/WebView2Loader.dll'     = 'WebView2Loader.dll'
}
$core = "$deps\Microsoft.Web.WebView2.Core.dll"
$winforms = "$deps\Microsoft.Web.WebView2.WinForms.dll"
$loader = "$deps\WebView2Loader.dll"

if (-not ((Test-Path $core) -and (Test-Path $winforms) -and (Test-Path $loader))) {
    New-Item -ItemType Directory -Force $deps | Out-Null
    $pkg = Join-Path $deps 'webview2.nupkg'
    Write-Host "Baixando o WebView2 SDK $version do NuGet..."
    Invoke-WebRequest -UseBasicParsing "https://www.nuget.org/api/v2/package/Microsoft.Web.WebView2/$version" -OutFile $pkg
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [IO.Compression.ZipFile]::OpenRead($pkg)
    try {
        foreach ($entry in $zip.Entries) {
            if ($wanted.ContainsKey($entry.FullName)) {
                [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, (Join-Path $deps $wanted[$entry.FullName]), $true)
            }
        }
    } finally { $zip.Dispose() }
    Remove-Item $pkg
}
foreach ($dll in $core, $winforms, $loader) {
    $sig = Get-AuthenticodeSignature $dll
    if ($sig.Status -ne 'Valid' -or $sig.SignerCertificate.Subject -notmatch 'O=Microsoft Corporation') {
        throw "Assinatura inválida em $dll"
    }
}

$csc = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
& $csc /nologo /codepage:65001 /target:winexe /platform:x64 /optimize+ `
    "/out:$Out" "/win32icon:$here\app.ico" "/win32manifest:$here\app.manifest" `
    /r:System.dll /r:System.Core.dll /r:System.Drawing.dll /r:System.Windows.Forms.dll /r:System.Web.Extensions.dll `
    "/r:$core" "/r:$winforms" `
    "/resource:$core,wv2.core" "/resource:$winforms,wv2.winforms" "/resource:$loader,wv2.loader" "/resource:$here\app.ico,app.ico" `
    "$here\Cameras.cs"
if ($LASTEXITCODE -ne 0) { throw "A compilação falhou." }
Write-Host "Pronto: $Out"
