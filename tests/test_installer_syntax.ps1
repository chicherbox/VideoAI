#Requires -Version 5.1
$ErrorActionPreference='Stop'
$root=Split-Path $PSScriptRoot -Parent
$text=[IO.File]::ReadAllText((Join-Path $root 'dist\VideoAI_install.cmd'),[Text.Encoding]::UTF8)
$match=[regex]::Match($text,'(?ms)^#<VIDEOAI_PS>\r?\n(.*?)^#</VIDEOAI_PS>')
if (!$match.Success) {throw 'Embedded installer script not found'}
$scripts=@{Installer=$match.Groups[1].Value;CoolerBoost=[IO.File]::ReadAllText((Join-Path $root 'cooler_boost_control.ps1'),[Text.Encoding]::UTF8)}
$bootstrap=[regex]::Match($text,'(?m)^start .* -Command "(.*)"\r?$')
if (!$bootstrap.Success) {throw 'CMD PowerShell bootstrap not found'}
$scripts['Bootstrap']=$bootstrap.Groups[1].Value
foreach ($name in $scripts.Keys) {
    $tokens=$null;$errors=$null
    [Management.Automation.Language.Parser]::ParseInput($scripts[$name],[ref]$tokens,[ref]$errors) | Out-Null
    if ($errors.Count -gt 0) {throw ($name+': '+($errors | Out-String))}
    Write-Host "PASS Windows PowerShell syntax: $name"
}
