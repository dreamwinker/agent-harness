# Real-provider interruption, safe-resume decision, and event audit.
Output "D:/AIpd/agent-harness/docs/assets/agent-harness-real-recovery.gif"
Output "D:/AIpd/agent-harness/docs/assets/agent-harness-real-recovery.mp4"
Set Shell pwsh
Set FontSize 16
Set Width 1440
Set Height 960
Set TypingSpeed 35ms
Set WindowBar Colorful
Env DATABASE_URL "postgresql://harness:harness@127.0.0.1:5433/harness_recording"
Env PYTHONUTF8 "1"

# Prepare an isolated recording database without showing setup noise.
Hide
Type "& .\.venv\Scripts\python.exe -m harness.db migrate"
Enter
Sleep 4 s
Show

Type ".\.venv\Scripts\python.exe scripts\record_real_recovery.py"
Enter
Sleep 4 s

Type "$taskId = Get-Content (Join-Path $env:TEMP 'agent-harness-real-recovery-task-id.txt')"
Enter
Sleep 4 s

Type "& .\.venv\Scripts\harness.exe resume $taskId --dry-run"
Enter
Sleep 4 s

Type "& .\.venv\Scripts\harness.exe resume $taskId"
Enter
Sleep 4 s

Type "& .\.venv\Scripts\harness.exe inspect $taskId"
Enter
Sleep 4 s
