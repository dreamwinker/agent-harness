# Real mock-provider crash recovery demo.
Output docs/assets/agent-harness-demo.gif
Output docs/assets/agent-harness-demo.mp4
Set Shell bash
Set FontSize 16
Set Width 1440
Set Height 960
Set TypingSpeed 35ms
Set WindowBar Colorful
Set WindowTitle "Agent Harness | Crash Recovery"
Env DATABASE_URL "postgresql://harness:harness@127.0.0.1:5432/harness"
Env HARNESS_PROVIDER "mock"
Env HARNESS_LOG_LEVEL "WARNING"
Type "python -m harness.cli demo"
Sleep 500ms
Enter
Sleep 18s
