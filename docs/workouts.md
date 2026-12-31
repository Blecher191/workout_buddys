# Plans and workouts: database schema

The private tables for workout plans and logged workouts. Implements issue #13. **This is the schema only:** there are no workout routes or screens yet, and it has been applied only to local and CI databases.

The [approved design](superpowers/specs/2026-11-15-sprint-1-design.md) explains the product rules. This page records how the database enforces them.

## Tables

| Table | Holds |
| --- | --- |
| `muscle_groups` | The shared list of muscles |
| `exercises` | The shared catalog (`owner_id` is null) and each person's own exercises |
| `exercise_muscle_groups` | The primary and secondary muscles of each exercise |
| `workout_plans` | A plan, its split type, and the next day in its rotation |
| `workout_plan_days` | The ordered days of a plan |
| `workout_plan_exercises` | The ordered exercises of a day, with optional targets |
| `workout_sessions` | A draft or completed workout |
| `workout_entries` | The exercises of a workout: planned, performed or skipped |
| `workout_entry_muscles` | The muscles worked by each performed exercise |
| `strength_sets` | Repetitions and weight in kilograms |

The migration also adds 10 muscles and 12 exercises, enough to build all five split types. Plan templates come later.

## Privacy

- People can read and write only their own rows, and only while their account is verified. The catalog and the muscle list are readable by every verified user and writable by none.
- Every owned row has a `user_id`, set by the database to the caller. Foreign keys include it, so a row cannot be attached to another person's record. This holds for privileged code too.
- Using someone else's record as a parent gives the same error as using one that does not exist.
- Owners and parents cannot be changed after a row is created. To move something, delete it and create it again.
- Deleting an account deletes all its plans, workouts and own exercises.

## Preserved history

The database copies these when they are first recorded, and clients cannot write the copies:

| Copied | When |
| --- | --- |
| Split type and day name | The workout is created from a plan day |
| Time zone, from the profile unless given | The workout is created |
| Exercise name and type | The exercise is added to the workout |
| Muscles | The exercise is marked performed |

Later changes to the plan, exercise or profile do not alter them. Deleting a plan or day clears the workout's link to it and keeps the rest. Clients archive their own exercises rather than delete them.

## Rules

- **Performed work:** only performed entries have muscles, sets or cardio results. Completing a workout does not mark its planned entries as performed. An entry with sets cannot go back to planned or skipped until the sets are deleted.
- **Strength and cardio:** sets and targets are for strength, duration and distance for cardio. An exercise cannot change type.
- **Numbers:** repetitions, set numbers and positions are positive. Weight is zero or more, with zero for bodyweight. Positions and set numbers are unique within their parent, and gaps are allowed.
- **Dates:** a workout has its own local date and time zone. If a start time is given, it must fall on that date.
- **Completion:** the database records the time. A completed workout can be edited but not reopened.
- **Active plan:** at most one per person. To switch, deactivate the old plan before activating the new one.
- **Next day:** always a day of the same plan. Deleting that day moves the pointer to the day after it. Null means the first day.

## Left for later tasks

- Completing a workout does not advance the rotation yet.
- Swapping two positions through the Data API takes several requests with a temporary position. One SQL statement can do it, so a backend function could offer it.
- There is no limit on how many rows a person can create.
