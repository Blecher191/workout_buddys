# Decisions and release gates

[Index](index.md) · [Approved Sprint 1 design](../superpowers/specs/2026-11-15-sprint-1-design.md)

- **Admission.** An [app invitation](../accounts.md) permits registration within the 100-account cap. A [group invitation](../groups.md) admits an existing user to one group. Code and link secret share the same redemption budget.
- **Membership.** Voluntary leavers can reuse a still-valid redeemed invitation for fresh membership without spending another use. Removal requires an invitation issued afterward. Before account deletion, an owner must explicitly transfer each group to a chosen existing member or delete it. See [issue 14](https://github.com/Blecher191/workout_buddys/issues/14).
- **Privacy.** Group membership never exposes [private workout rows](../workouts.md). The [planned sharing model](../project-plan.md) requires separate user choices. Sharing is outside the accepted implementation.

## Before real users, including trials

[Acceptance](https://github.com/Blecher191/workout_buddys/issues/15#issuecomment-8273180301) leaves two blockers. Direct Auth responses can disclose account existence ([#22](https://github.com/Blecher191/workout_buddys/issues/22)). A complete erasure procedure is also missing. Deactivation retains private rows and even hard deletion retains an invitation email. See [account lifecycle](../accounts.md).

## Operational follow-up

[DevOps](https://github.com/Blecher191/workout_buddys/issues/15#issuecomment-8272299303) found only backend checks required by branch protection. Requiring database CI too remains a proposal. Verify both independently. The [migration and recovery checklist](https://github.com/Blecher191/workout_buddys/issues/15#issuecomment-8272286471) is a proposal for later approval. Backup availability and restore rehearsal remain unverified. Hosted writes, deployment and protection changes each require separate authorization.
