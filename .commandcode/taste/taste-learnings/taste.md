# Taste learnings
- Prefers communication in Indonesian (Bahasa Indonesia). Confidence: 0.85
- Prefers that architecture/design claims be verified against the actual codebase before being asserted as correct. Confidence: 0.7
- Prefers keeping the FrostByte debate/collaboration design to its existing actors (Web Relay, Helper, Main IDE) and not integrating Command Code as a helper/orchestrator. Confidence: 0.8
- Prefers the Main IDE (executor/lead engineer) to be an active, independent-thinking participant in the collaboration design — producing its own reasoning, evidence, and alternative proposals — rather than a passive voter or advisory receiver. Confidence: 0.8
- Prefers that speculative/undecided changes be recorded as open considerations ("sesuatu yang perlu dipertimbangkan") in an archive doc rather than implemented right away. Confidence: 0.7
- Prefers token/cost savings in FrostByte to come from front-loading a smarter briefing (so the AI knows the target and problem at turn 1, cutting turns and uncached tokens) while output quality stays equal or improves — never by cutting capability or context quality. Confidence: 0.8
- Prefers diagnostic investigations to stay strictly read-only ("tetap read only dulu") — evidence first, no code changes, until explicitly told to proceed. Confidence: 0.75
- Prefers not adding mandatory guardrails/enforcement steps when the existing flow already produces correct results cheaply — extra validation calls that burn a turn without improving correctness ("mending seperti ini aja") are unwanted; adjust the rule wording instead of forcing the behavior. Confidence: 0.7
- Prefers that FrostByte auto-provision its own prerequisites instead of degrading to a fallback: if a capability's backing service is installed but not yet set up for the workspace (e.g. codebase-memory MCP present but no CBM DB), the system should automatically enroll/index the workspace rather than merely falling back to a weaker heuristic. Confidence: 0.65
