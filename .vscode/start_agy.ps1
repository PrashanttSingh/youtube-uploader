$hour = (Get-Date).Hour
if ($hour -ge 5 -and $hour -lt 12) {
  $salutations = @("Good morning", "Morning, systems online", "Rise and shine, good morning")
} elseif ($hour -ge 12 -and $hour -lt 17) {
  $salutations = @("Good afternoon", "Afternoon check-in", "Good afternoon, workspace ready")
} elseif ($hour -ge 17 -and $hour -lt 22) {
  $salutations = @("Good evening", "Evening session active", "Good evening, ready for review")
} else {
  $salutations = @("Working late tonight", "Late-night mode active", "Still up, systems standing by")
}
$greeting = Get-Random -InputObject $salutations
$launchTime = Get-Date

$watcher = @"
`$deadline = (Get-Date).AddSeconds(25)
while ((Get-Date) -lt `$deadline) {
  `$proc = Get-Process -ErrorAction SilentlyContinue | Where-Object {
    (`$_.ProcessName -match 'agy|antigravity') -and (`$_.StartTime -ge [datetime]'$($launchTime.ToString("o"))')
  }
  if (`$proc) {
    Start-Sleep -Milliseconds 1800
    break
  }
  Start-Sleep -Milliseconds 300
}
`$ws = New-Object -ComObject WScript.Shell
`$ws.AppActivate('Visual Studio Code') | Out-Null
Start-Sleep -Milliseconds 250
`$ws.SendKeys('/voice live~')
Start-Sleep -Milliseconds 1400
`$ws.SendKeys('$greeting. Check long_term_memory.md and yesterday in conversation_log.md, greet me like Jarvis, and recap where we left off.~')
"@

$encoded = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($watcher))
Start-Process powershell.exe -WindowStyle Hidden -ArgumentList '-NoProfile', '-EncodedCommand', $encoded

Register-EngineEvent -SourceIdentifier PowerShell.Exiting -Action {
  & ".venv\Scripts\python.exe" "sync_memory.py"
} | Out-Null

try {
  agy
} finally {
  & ".venv\Scripts\python.exe" "sync_memory.py"
}
