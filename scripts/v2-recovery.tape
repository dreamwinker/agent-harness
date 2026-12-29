Output "docs/assets/v2-recovery.gif"
Output "docs/assets/v2-recovery.mp4"
Set Shell pwsh
Set Width 1360
Set Height 740
Set FontSize 20
Set WindowBar Colorful
Set TypingSpeed 35ms
Env PYTHONUTF8 "1"
Hide
Type "function prompt { 'Agent Harness v2 > ' }"
Enter
Type "Clear-Host"
Enter
Sleep 500ms
Show
Type ".\.venv\Scripts\python.exe -m scripts.demo_v2"
Enter
Sleep 50s
