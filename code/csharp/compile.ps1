# 编译 ChangshanWhiteDragon.dll（R1 双环境 RBM 自适应补丁 + 青釭剑护甲穿透/盾伤强化）
# 用法：
#   $env:BANNERLORD_DIR = "<Bannerlord 安装根目录>"
#   .\compile.ps1 -OutDir .\build
# 或直接传入：
#   .\compile.ps1 -BannerlordDir "<Bannerlord 安装根目录>" -ModuleDir "<Mod 模块目录>"

param(
    [string]$BannerlordDir = $env:BANNERLORD_DIR,
    [string]$ModuleDir = $env:MOD_DIR,
    [string]$OutDir = ""
)

$ErrorActionPreference = 'Stop'

if (-not $BannerlordDir) {
    throw "请通过 -BannerlordDir 参数或 BANNERLORD_DIR 环境变量指定游戏安装根目录"
}

$srcDir  = Split-Path -Parent $MyInvocation.MyCommand.Path
$src     = Join-Path $srcDir 'Grant.cs'
$gameBin = Join-Path $BannerlordDir 'bin\Win64_Shipping_Client'
if (-not (Test-Path $gameBin)) {
    throw "找不到游戏 bin 目录: $gameBin"
}

$csc = 'C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe'
if (-not (Test-Path $csc)) {
    throw "找不到 .NET Framework x64 编译器: $csc"
}

# csc 对含空格/& 的路径容易拆分参数，先把引用程序集复制到无空格临时目录
$refDir = Join-Path $env:TEMP 'cwd-build-refs'
New-Item -ItemType Directory -Force -Path $refDir | Out-Null

$refs = @(
    'TaleWorlds.MountAndBlade.dll', 'TaleWorlds.CampaignSystem.dll', 'TaleWorlds.Core.dll',
    'TaleWorlds.Library.dll', 'TaleWorlds.ObjectSystem.dll', 'TaleWorlds.SaveSystem.dll',
    'TaleWorlds.Engine.dll', 'TaleWorlds.DotNet.dll', 'System.Numerics.Vectors.dll'
)
foreach ($n in $refs) {
    Copy-Item -LiteralPath (Join-Path $gameBin $n) -Destination $refDir -Force
}

$ns = Get-ChildItem 'C:\Windows\Microsoft.NET\assembly\GAC_MSIL\netstandard' -Recurse -Filter 'netstandard.dll' -ErrorAction SilentlyContinue |
      Select-Object -First 1
if (-not $ns) {
    throw '找不到 GAC 中的 netstandard.dll'
}
Copy-Item -LiteralPath $ns.FullName -Destination $refDir -Force

# 写入 UTF-8 BOM 副本供 csc 正确解析中文字符串常量
$text = [System.IO.File]::ReadAllText($src, [System.Text.Encoding]::UTF8)
$tmpSrc = Join-Path $refDir 'Grant.cs'
[System.IO.File]::WriteAllText($tmpSrc, $text, (New-Object System.Text.UTF8Encoding($true)))

$outTmp = Join-Path $refDir 'ChangshanWhiteDragon.dll'
$cscArgs = @('/nologo', '/target:library', '/platform:x64', '/optimize+', '/warn:4', '/warnaserror+', "/out:$outTmp")
foreach ($n in $refs) { $cscArgs += "/r:$(Join-Path $refDir $n)" }
$cscArgs += "/r:$(Join-Path $refDir 'netstandard.dll')"
$cscArgs += $tmpSrc

& $csc @cscArgs
if ($LASTEXITCODE -ne 0) {
    throw "编译失败 (exit $LASTEXITCODE)"
}

$outBytes = [System.IO.File]::ReadAllBytes($outTmp)
$outputs = @()

if (-not $OutDir) {
    $OutDir = Join-Path $srcDir 'build'
}
New-Item -ItemType Directory -Force -Path $OutDir | Out-Null
$localOut = Join-Path $OutDir 'ChangshanWhiteDragon.dll'
[System.IO.File]::WriteAllBytes($localOut, $outBytes)
$outputs += $localOut

if ($ModuleDir) {
    $binDirs = @(
        'bin\Win64_Shipping_Client',
        'bin\Win64_Shipping_wEditor',
        'bin\Gaming.Desktop.x64_Shipping_Client'
    )
    foreach ($rel in $binDirs) {
        $binDir = Join-Path $ModuleDir $rel
        New-Item -ItemType Directory -Force -Path $binDir | Out-Null
        $target = Join-Path $binDir 'ChangshanWhiteDragon.dll'
        [System.IO.File]::WriteAllBytes($target, $outBytes)
        $outputs += $target
    }
}

Write-Host "编译成功 (0 errors, 0 warnings): $($outBytes.Length) bytes"
foreach ($p in $outputs) {
    $hash = (Get-FileHash -LiteralPath $p -Algorithm SHA256).Hash
    Write-Host ("  {0}`n    SHA256={1}" -f $p, $hash)
}
