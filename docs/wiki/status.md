# Status and architecture

[Accepted baseline](https://github.com/Blecher191/workout_buddys/commit/3a6097ed416bfa74e6ffaa5d777f32566498b93a) · [Acceptance evidence](https://github.com/Blecher191/workout_buddys/issues/15#issuecomment-8272312843) · [Index](index.md)

The [project plan](../project-plan.md) describes direction. Its health-only backend statement predates the merged Sprint 1 changes.

| Area | Implemented on the accepted revision | Evidence |
| --- | --- | --- |
| Accounts | Operator invitations, FastAPI registration and sign-in, Supabase Auth and private profiles | [Account contract](../accounts.md) · [PR 23](https://github.com/Blecher191/workout_buddys/pull/23) |
| Training | PostgreSQL schema and row-level policies for private plans and logged workouts. No workout routes or screens | [Schema](../workouts.md) · [PR 27](https://github.com/Blecher191/workout_buddys/pull/27) |
| Groups | Authenticated FastAPI operations and transactional database rules for membership, invitations and ownership | [Group contract](../groups.md) · [PR 28](https://github.com/Blecher191/workout_buddys/pull/28) |

The [disposable walkthrough](https://github.com/Blecher191/workout_buddys/issues/15#issuecomment-8272299303) exercised HTTP and the Data API with synthetic users. It did not test browser flows or hosted deployment. See [local database setup](../database-dev.md).

**Future work, unassigned by this pilot.** Workout logging APIs and screens, rotation advancement, reminders and later sharing remain planned. [Prototype comparison #26](https://github.com/Blecher191/workout_buddys/issues/26) does not activate Sprint 2.
