# Taste

## Communication
- Writes and expects replies in Indonesian; keep tone direct, technical, and finding-oriented (impact + root cause + what was fixed). Confidence: 0.7

## Design / architecture
- Rejects hard iteration caps on multi-agent debate/negotiation loops (e.g. "max 1 round"); prefers loops that run until a convergence criterion is met, with safety fuses on progress/timeout/budget rather than a fixed round limit. Confidence: 0.6
- Dislikes reviewer/helper agents reduced to monotone yes/no votes; expects each participant in a multi-agent review to supply reasoning, evidence, assumptions, and counter-arguments so agents genuinely argue like engineers — and is critical of design contracts (rigid output formats, truncated reasoning) that flatten them into voters. Confidence: 0.65

## Web Relay / model policy
- Web Relay tier ceiling is Hydrogen Thinking High: never select models above it (pro/thinking/ultra get clamped down to fast + effort high); when a non-auto model fails or the h5-hour/weekly quota is exhausted, fall back to the `auto` model. Confidence: 0.8
