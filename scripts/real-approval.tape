# Real-provider tool request, human approval, write, and audit.
Output "D:/AIpd/agent-harness/docs/assets/agent-harness-real-approval.gif"
Output "D:/AIpd/agent-harness/docs/assets/agent-harness-real-approval.mp4"
Set Shell pwsh
Set FontSize 16
Set Width 1440
Set Height 960
Set TypingSpeed 35ms
Set WindowBar Colorful
Env DATABASE_URL "postgresql://harness:harness@127.0.0.1:5433/harness_recording"
Env HARNESS_WORKSPACE "D:/AIpd/agent-harness/runs/workspace/real-approval-recording"
Env PYTHONUTF8 "1"

Hide
Type "& .\.venv\Scripts\python.exe -m harness.db migrate"
Enter
Sleep 4 s
Show

Type ".\.venv\Scripts\python.exe scripts\record_real_approval.py start"
Enter
Sleep 4 s

Type ".\.venv\Scripts\python.exe scripts\record_real_approval.py pending"
Enter
Sleep 4 s

Type ".\.venv\Scripts\python.exe scripts\record_real_approval.py approve"
Enter
Sleep 4 s

Type ".\.venv\Scripts\python.exe scripts\record_real_approval.py inspect"
Enter
Sleep 4 s

Type ".\.venv\Scripts\python.exe scripts\record_real_approval.py verify"
Enter
Sleep 4 s
