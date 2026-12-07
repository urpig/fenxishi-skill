# 分析施 Windows installer (Gemini CLI)
$ErrorActionPreference = "Stop"
$base = "https://github.com/urpig/fenxishi-skill/archive/refs/heads/main.zip"
$tmp = Join-Path $env:TEMP "fenxishi.zip"
Invoke-WebRequest $base -OutFile $tmp
$ex = Join-Path $env:TEMP "fenxishi"
if (Test-Path $ex) { Remove-Item $ex -Recurse -Force }
Expand-Archive $tmp $ex
$src = Get-ChildItem $ex | Select-Object -First 1
New-Item -ItemType Directory -Force "$HOME\.gemini\skills","$HOME\.gemini\commands" | Out-Null
Copy-Item "$($src.FullName)\skills\chart-timemachine" "$HOME\.gemini\skills\" -Recurse -Force
Copy-Item "$($src.FullName)\commands\*.toml" "$HOME\.gemini\commands\" -Force
Write-Host "分析施 installed. In Gemini CLI run: /skills reload ; /commands reload"
