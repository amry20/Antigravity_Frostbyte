# Workflow

- When other agents/engineers are actively editing the repo, prefers the assistant to observe, monitor logs/runtime state, and report anomalies first — explicitly says "jangan edit file dulu" before authorizing any file changes. Confidence: 0.85
- Wants a root-cause explanation of a misbehaving behavior delivered first (state/log/code evidence, then proposed fix options), and only then approves edits — e.g. "Jelaskan padaku dulu" before any code change; also explicitly asks "apa rencana perbaikanmu?" expecting a written plan (files, logic, tests, verification) before implementation starts. Confidence: 0.8
- Handles deploying/restarting the running service himself — after fixes he restarts and reports "sudah saya restart", then expects a fresh live audit; the assistant should say which changes need a restart rather than restarting the server itself. Confidence: 0.6
