---
name: improve-codebase-architecture
description: Review one assigned module for unnecessary caller complexity. Explicit invocation only.
disable-model-invocation: true
---

Use only within an explicitly assigned Senior SWE task under [AGENTS.md](../../../AGENTS.md). Preserve Superpowers and all approval gates. Invocation grants no additional authority.

Read the applicable design and trace a real caller through the module and its tests. List what callers must know, including ordering, privacy rules and errors. Imagine removing the module. Would complexity disappear or spread to callers?

Compare leaving it alone with one smaller interface that keeps related rules together. Identify a concrete benefit, evidence against changing it, compatibility risk and a public behavior test. Avoid new abstractions for hypothetical variation. Return a text recommendation only, without editing files, launching helpers or loading remote assets.
