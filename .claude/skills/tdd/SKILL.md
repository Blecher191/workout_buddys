---
name: tdd
description: Build one approved Builder behavior test first. Explicit invocation only.
disable-model-invocation: true
---

Use only within an explicitly assigned Builder task under [AGENTS.md](../../../AGENTS.md). Preserve Superpowers and all approval gates. Invocation grants no additional authority.

Choose one observable behavior and the highest public interface that exercises it. Derive the expected value from the issue or an independent worked example. Use synthetic fixtures. Mock only external boundaries with verified contracts. Exercise actual policies in isolated integration tests.

Run one failing test. Confirm it fails for the expected reason. Make the smallest scoped change and rerun. Repeat per behavior, then run affected checks. Report exact revision, commands, failures, fixes and remaining gaps. Leave independent QA and review to their owners.
