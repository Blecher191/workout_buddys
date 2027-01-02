# Handoffs and evidence

[Index](index.md) · [Controlling instructions](../../AGENTS.md) · [Example acceptance record](https://github.com/Blecher191/workout_buddys/issues/15#issuecomment-8272312843)

1. Confirm the product owner’s scope and Senior SWE assignment on the issue. Check current PR comments for superseding decisions. Record owner, exclusions, acceptance and verification before implementation.
2. Builder reports changes and test evidence. Reviewer inspects independently. QA verifies independently. DevOps reports operational evidence when assigned. Senior SWE reconciles findings on the exact revision. The product owner retains merge and deployment decisions.
3. Prefix each report with the role. Link the task and PR, give the full SHA, environment, commands, observed results, missing checks, blockers and next owner. Distinguish execution from reading another role’s logs. Link the latest PR report back to the issue.
4. A new revision needs affected checks repeated. A posted request proves delivery only. Confirm acknowledgment separately. Technical readiness grants no permission to merge or deploy.
