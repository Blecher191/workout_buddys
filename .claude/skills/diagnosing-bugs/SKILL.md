---
name: diagnosing-bugs
description: Isolate an assigned Builder defect with a reproducible local test. Explicit invocation only.
disable-model-invocation: true
---

Use only within an explicitly assigned Builder task under [AGENTS.md](../../../AGENTS.md). Preserve Superpowers and all approval gates. Invocation grants no additional authority.

Start with a synthetic local reproduction. Record one command and the exact failing symptom. Minimize the case, preserving that symptom. For intermittent failures report a bounded baseline. Without a reliable signal, report the evidence gap.

Rank plausible explanations with a prediction each. Change one variable per probe. Use redacted observations only. If a fix is assigned, add a regression test through the affected interface, verify failure, apply the smallest fix and rerun both scenarios. Remove temporary probes. Report cause, revision, checks and limits. Never capture real traffic or use production instrumentation.
