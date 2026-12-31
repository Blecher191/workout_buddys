"""Private plans and workouts, used by two signed-in people through the real Data API.

`db` is privileged. It only prepares data, checks results, or shows that a constraint holds even
without row-level security. It is never evidence that a policy works.
"""

import uuid

import psycopg
import pytest

# The five split types, as days and their catalog exercises. Synthetic fixtures, not templates.
SPLITS = {
    "push_pull_legs": {
        "Push": ["Bench Press", "Overhead Press", "Triceps Pushdown"],
        "Pull": ["Barbell Row", "Biceps Curl"],
        "Legs": ["Back Squat", "Calf Raise"],
    },
    "upper_lower": {
        "Upper": ["Bench Press", "Pull-Up"],
        "Lower": ["Back Squat", "Romanian Deadlift"],
    },
    "full_body": {"Full Body": ["Back Squat", "Bench Press", "Barbell Row"]},
    "body_part": {
        "Chest": ["Bench Press"],
        "Back": ["Pull-Up"],
        "Shoulders": ["Overhead Press"],
        "Legs": ["Back Squat"],
        "Arms": ["Biceps Curl", "Triceps Pushdown"],
    },
    "freestyle": {"Anything": ["Running", "Hanging Leg Raise"]},
}

NOT_ALLOWED = (403, "42501")  # no permission, or refused by a policy
NO_SUCH_PARENT = (409, "23503")
DUPLICATE = (409, "23505")
INVALID = (400, "23514")


class Person:
    """One signed-in user of the Data API."""

    def __init__(self, auth, label):
        self._auth = auth
        self.session = auth.verified_user(label)
        self.id = self.session.user_id

    def request(self, method, path, body=None):
        return self._auth.rest(method, path, session=self.session, body=body)

    def add(self, table, **values):
        response = self.request("POST", table, values)
        assert response.status_code == 201, response.text
        return response.json()[0]

    def refused(self, table, **values):
        """Why an insert was refused."""
        return outcome(self.request("POST", table, values))

    def change(self, table, row, **values):
        response = self.request("PATCH", f"{table}?id=eq.{row['id']}", values)
        assert response.status_code == 200, response.text
        return response.json()[0]

    def change_refused(self, table, row, **values):
        return outcome(self.request("PATCH", f"{table}?id=eq.{row['id']}", values))

    def remove(self, table, row):
        assert len(self.request("DELETE", f"{table}?id=eq.{row['id']}").json()) == 1

    def rows(self, path):
        response = self.request("GET", path)
        assert response.status_code == 200, response.text
        return response.json()

    def exercise(self, name):
        [row] = self.rows(f"exercises?name=eq.{name}&owner_id=is.null")
        return row

    def plan(self, split_type):
        """A plan of this type, with its days by name."""
        plan = self.add("workout_plans", name=f"My {split_type}", split_type=split_type)
        days = {}
        for number, (name, exercises) in enumerate(SPLITS[split_type].items(), 1):
            day = self.add("workout_plan_days", plan_id=plan["id"], name=name, position=number)
            for position, exercise in enumerate(exercises, 1):
                self.add(
                    "workout_plan_exercises",
                    plan_day_id=day["id"],
                    exercise_id=self.exercise(exercise)["id"],
                    position=position,
                )
            days[name] = day
        return plan, days

    def workout(self, **values):
        return self.add("workout_sessions", **{"occurred_on": "2026-12-31", **values})

    def entry(self, workout, exercise="Bench Press", position=1, **values):
        exercise_id = self.exercise(exercise)["id"]
        return self.add(
            "workout_entries",
            **{
                "session_id": workout["id"],
                "exercise_id": exercise_id,
                "position": position,
                "performance_state": "performed",
                **values,
            },
        )


def outcome(response):
    assert response.status_code >= 400, response.text
    return response.status_code, response.json()["code"]


@pytest.fixture
def ada(auth):
    return Person(auth, "ada")


@pytest.fixture
def bob(auth):
    return Person(auth, "bob")


@pytest.fixture
def everything(ada):
    """One row of Ada's in every private table."""
    custom = ada.add("exercises", name="Sled Push", exercise_type="strength")
    muscle = {"exercise_id": custom["id"], "muscle_group": "glutes", "involvement": "primary"}
    plan = ada.add("workout_plans", name="Mine", split_type="freestyle", is_active=True)
    day = ada.add("workout_plan_days", plan_id=plan["id"], name="Day", position=1)
    workout = ada.workout(plan_day_id=day["id"], notes="private")
    rows = {
        "exercises": custom,
        "exercise_muscle_groups": ada.add("exercise_muscle_groups", **muscle),
        "workout_plans": plan,
        "workout_plan_days": day,
        "workout_plan_exercises": ada.add(
            "workout_plan_exercises",
            plan_day_id=day["id"],
            exercise_id=custom["id"],
            position=1,
        ),
        "workout_sessions": workout,
        "workout_entries": ada.entry(workout, exercise_id=custom["id"]),
    }
    entry_id = rows["workout_entries"]["id"]
    [rows["workout_entry_muscles"]] = ada.rows(f"workout_entry_muscles?entry_id=eq.{entry_id}")
    rows["strength_sets"] = ada.add(
        "strength_sets", entry_id=entry_id, set_number=1, reps=5, weight_kg=100
    )
    return rows


# Splits and history


@pytest.mark.parametrize("split_type", SPLITS)
def test_every_split_type_can_be_planned_and_logged(ada, split_type):
    plan, days = ada.plan(split_type)
    for name, exercises in SPLITS[split_type].items():
        workout = ada.workout(plan_day_id=days[name]["id"])
        assert (workout["plan_id"], workout["split_type"], workout["day_name"]) == (
            *(plan["id"], split_type, name),
        )
        planned = ada.rows(
            f"workout_plan_exercises?plan_day_id=eq.{days[name]['id']}&order=position"
        )
        copies = [
            ada.add(
                "workout_entries",
                session_id=workout["id"],
                exercise_id=item["exercise_id"],
                position=item["position"],
            )
            for item in planned
        ]
        assert [copy["exercise_name"] for copy in copies] == exercises


def logged(person, workout):
    """Everything a person recorded about a workout, without its links to the plan."""
    [row] = person.rows(
        f"workout_sessions?id=eq.{workout['id']}"
        "&select=split_type,day_name,occurred_on,timezone,status,completed_at,"
        "workout_entries(exercise_name,exercise_type,position,performance_state,"
        "workout_entry_muscles(muscle_group,involvement),strength_sets(set_number,reps,weight_kg))"
    )
    return row


def test_changing_or_deleting_a_plan_leaves_logged_workouts_alone(ada):
    plan, days = ada.plan("push_pull_legs")
    custom = ada.add("exercises", name="Dip", exercise_type="strength")
    for muscle in ("chest", "triceps"):
        ada.add(
            "exercise_muscle_groups",
            exercise_id=custom["id"],
            muscle_group=muscle,
            involvement="primary",
        )
    workout = ada.workout(plan_day_id=days["Push"]["id"], status="completed")
    entry = ada.entry(workout, exercise_id=custom["id"])
    ada.add("strength_sets", entry_id=entry["id"], set_number=1, reps=8, weight_kg=12.5)
    before = logged(ada, workout)
    assert before["split_type"] == "push_pull_legs"
    assert len(before["workout_entries"][0]["workout_entry_muscles"]) == 2

    ada.change("workout_plans", plan, name="Renamed", split_type="freestyle")
    ada.change("workout_plan_days", days["Push"], name="Renamed")
    ada.change("exercises", custom, name="Renamed", archived=True)
    ada.request(
        "DELETE", f"exercise_muscle_groups?exercise_id=eq.{custom['id']}&muscle_group=eq.chest"
    )
    ada.request(
        "PATCH",
        f"exercise_muscle_groups?exercise_id=eq.{custom['id']}",
        {"involvement": "secondary"},
    )
    assert logged(ada, workout) == before

    ada.remove("workout_plan_days", days["Push"])
    assert logged(ada, workout) == before
    ada.remove("workout_plans", plan)
    assert logged(ada, workout) == before
    [session] = ada.rows("workout_sessions")
    assert session["plan_id"] is None and session["plan_day_id"] is None
    assert ada.rows("workout_plan_days") == []


def test_a_workout_keeps_its_date_and_time_zone(ada):
    ada.add("profiles", id=ada.id)
    ada.request("PATCH", f"profiles?id=eq.{ada.id}", {"timezone": "Asia/Tokyo"})
    workout = ada.workout(occurred_on="2026-12-31", started_at="2026-12-30T22:00:00Z")
    ada.request("PATCH", f"profiles?id=eq.{ada.id}", {"timezone": "America/New_York"})
    [stored] = ada.rows("workout_sessions")
    assert (stored["timezone"], stored["occurred_on"]) == ("Asia/Tokyo", "2026-12-31")
    # The start must fall on the workout's own local date.
    assert ada.change_refused("workout_sessions", workout, occurred_on="2026-12-30") == INVALID
    assert ada.change_refused("workout_sessions", workout, timezone="Mars/Olympus") == INVALID


def test_the_database_records_completion_once(ada):
    workout = ada.workout()
    assert workout["completed_at"] is None
    assert (workout["split_type"], workout["day_name"], workout["plan_id"]) == (None, None, None)
    done = ada.change("workout_sessions", workout, status="completed")
    assert done["completed_at"]
    edited = ada.change("workout_sessions", workout, notes="Felt good", status="completed")
    assert edited["completed_at"] == done["completed_at"]
    assert ada.change_refused("workout_sessions", workout, status="draft") == INVALID
    assert ada.workout(occurred_on="2026-01-01", status="completed")["completed_at"]


# Muscle history


def test_only_performed_exercises_reach_the_muscle_history(ada):
    workout = ada.workout()
    squat = ada.entry(workout, "Back Squat", 1, performance_state="planned")
    ada.entry(workout, "Pull-Up", 2, performance_state="skipped")
    # Completing the workout does not turn preloaded exercises into work.
    ada.change("workout_sessions", workout, status="completed")
    assert ada.rows("workout_entry_muscles") == []

    ada.change("workout_entries", squat, performance_state="performed")
    muscles = {row["muscle_group"]: row["involvement"] for row in ada.rows("workout_entry_muscles")}
    assert muscles == {
        "quadriceps": "primary",
        "glutes": "primary",
        "hamstrings": "secondary",
        "core": "secondary",
    }
    ada.change("workout_entries", squat, performance_state="skipped")
    assert ada.rows("workout_entry_muscles") == []


def test_nobody_can_write_the_muscle_history(ada, everything):
    row = everything["workout_entry_muscles"]
    entry = f"workout_entry_muscles?entry_id=eq.{row['entry_id']}"
    assert ada.refused("workout_entry_muscles", **{**row, "muscle_group": "core"}) == NOT_ALLOWED
    assert outcome(ada.request("PATCH", entry, {"involvement": "secondary"})) == NOT_ALLOWED
    assert outcome(ada.request("DELETE", entry)) == NOT_ALLOWED


# Strength and cardio


def test_sets_belong_only_to_performed_strength_entries(ada):
    workout = ada.workout()
    run = ada.entry(workout, "Running", 1, duration_seconds=1800, distance_meters=5000.5)
    planned = ada.entry(workout, "Bench Press", 2, performance_state="planned")
    for entry in (run, planned):
        values = {"entry_id": entry["id"], "set_number": 1, "reps": 5, "weight_kg": 0}
        assert ada.refused("strength_sets", **values) == NO_SUCH_PARENT
    ada.change("workout_entries", planned, performance_state="performed")
    first = ada.add("strength_sets", **values)
    # An entry with sets cannot go back to being unperformed.
    refused = ada.change_refused("workout_entries", planned, performance_state="skipped")
    assert refused == NO_SUCH_PARENT
    ada.remove("strength_sets", first)
    ada.change("workout_entries", planned, performance_state="skipped")


def test_cardio_results_belong_only_to_performed_cardio_entries(ada):
    workout = ada.workout()
    bench = ada.entry(workout, "Bench Press", 1)
    run = ada.entry(workout, "Running", 2, performance_state="planned")
    for entry in (bench, run):
        for result in ({"duration_seconds": 60}, {"distance_meters": 100}):
            assert ada.change_refused("workout_entries", entry, **result) == INVALID
    ada.change("workout_entries", run, performance_state="performed", distance_meters=0)
    for wrong in ({"duration_seconds": 0}, {"distance_meters": -1}, {"distance_meters": "NaN"}):
        assert ada.change_refused("workout_entries", run, **wrong) == INVALID


def test_targets_are_positive_and_only_for_strength(ada):
    _, days = ada.plan("freestyle")
    values = {"plan_day_id": days["Anything"]["id"], "position": 9}
    bench, run = ada.exercise("Bench Press")["id"], ada.exercise("Running")["id"]
    for wrong in (
        {"exercise_id": run, "target_sets": 3},
        {"exercise_id": run, "target_reps": 3},
        {"exercise_id": bench, "target_sets": 0},
        {"exercise_id": bench, "target_reps": -1},
    ):
        assert ada.refused("workout_plan_exercises", **values, **wrong) == INVALID
    item = ada.add("workout_plan_exercises", **values, exercise_id=bench, target_sets=3)
    assert ada.change_refused("workout_plan_exercises", item, exercise_id=run) == INVALID


def test_an_exercise_cannot_change_type(ada, everything):
    refused = ada.change_refused("exercises", everything["exercises"], exercise_type="cardio")
    assert refused == NOT_ALLOWED


# Values and order


@pytest.mark.parametrize(
    "wrong",
    [
        {"reps": 0},
        {"reps": -1},
        {"weight_kg": -0.5},
        {"weight_kg": "NaN"},
        {"set_number": 0},
    ],
)
def test_invalid_sets_are_refused(ada, everything, wrong):
    values = {"entry_id": everything["workout_entries"]["id"], "set_number": 2}
    valid = {**values, "reps": 1, "weight_kg": 0}
    assert ada.refused("strength_sets", **{**valid, **wrong}) == INVALID
    assert ada.change_refused("strength_sets", everything["strength_sets"], **wrong) == INVALID
    assert ada.add("strength_sets", **valid)["weight_kg"] == 0


def test_sets_need_reps_and_a_weight(ada, everything):
    values = {"entry_id": everything["workout_entries"]["id"], "set_number": 2}
    assert ada.refused("strength_sets", **values, weight_kg=0) == (400, "23502")
    assert ada.refused("strength_sets", **values, reps=1) == (400, "23502")


def test_positions_and_set_numbers_are_unique_and_positive(ada, everything):
    exercise_id = everything["exercises"]["id"]
    cases = {
        "workout_plan_days": {"plan_id": everything["workout_plans"]["id"], "name": "Again"},
        "workout_plan_exercises": {
            "plan_day_id": everything["workout_plan_days"]["id"],
            "exercise_id": exercise_id,
        },
        "workout_entries": {
            "session_id": everything["workout_sessions"]["id"],
            "exercise_id": exercise_id,
        },
    }
    for table, values in cases.items():
        assert ada.refused(table, **values, position=1) == DUPLICATE, table
        assert ada.refused(table, **values, position=0) == INVALID, table
        second = ada.add(table, **values, position=2)
        assert ada.change_refused(table, second, position=1) == DUPLICATE, table
    values = {"entry_id": everything["workout_entries"]["id"], "reps": 1, "weight_kg": 0}
    assert ada.refused("strength_sets", **values, set_number=1) == DUPLICATE


def test_one_statement_can_reorder_days(ada, db):
    plan, _ = ada.plan("push_pull_legs")
    db.execute(
        "update public.workout_plan_days set position = 4 - position where plan_id = %s",
        (plan["id"],),
    )
    days = ada.rows("workout_plan_days?order=position")
    assert [day["name"] for day in days] == ["Legs", "Pull", "Push"]


@pytest.mark.parametrize(
    ("table", "values"),
    [
        ("workout_plans", {"name": "Plan", "split_type": "bro_split"}),
        ("workout_plans", {"name": " padded", "split_type": "freestyle"}),
        ("exercises", {"name": "", "exercise_type": "strength"}),
        ("exercises", {"name": "Yoga", "exercise_type": "flexibility"}),
        ("workout_sessions", {"occurred_on": "2026-12-31", "duration_seconds": 0}),
        ("workout_sessions", {"occurred_on": "2026-12-31", "status": "shared"}),
        ("workout_sessions", {"occurred_on": "2026-12-31", "timezone": "Nowhere"}),
    ],
)
def test_other_invalid_values_are_refused(ada, table, values):
    assert ada.refused(table, **values) == INVALID


# Rotation pointer


def test_a_person_has_at_most_one_active_plan(ada, bob, everything):
    assert everything["workout_plans"]["is_active"]
    another = {"name": "Second", "split_type": "freestyle"}
    assert ada.refused("workout_plans", **another, is_active=True) == DUPLICATE
    second = ada.add("workout_plans", **another)
    assert ada.change_refused("workout_plans", second, is_active=True) == DUPLICATE
    assert bob.add("workout_plans", **another, is_active=True)


def test_the_next_day_belongs_to_the_plan_and_survives_deleting_days(ada):
    plan, days = ada.plan("push_pull_legs")
    _, other_days = ada.plan("full_body")
    foreign = other_days["Full Body"]["id"]
    assert ada.change_refused("workout_plans", plan, next_day_id=foreign) == NO_SUCH_PARENT

    def next_day():
        [row] = ada.rows(f"workout_plans?id=eq.{plan['id']}")
        return row["next_day_id"]

    ada.change("workout_plans", plan, next_day_id=days["Pull"]["id"])
    ada.remove("workout_plan_days", days["Pull"])
    assert next_day() == days["Legs"]["id"]
    ada.remove("workout_plan_days", days["Legs"])
    assert next_day() == days["Push"]["id"]
    ada.remove("workout_plan_days", days["Push"])
    assert next_day() is None


def test_deleting_several_days_at_once_leaves_a_valid_pointer(ada):
    plan, days = ada.plan("push_pull_legs")
    ada.change("workout_plans", plan, next_day_id=days["Push"]["id"])
    deleted = ada.request("DELETE", "workout_plan_days?name=in.(Push,Pull)")
    assert len(deleted.json()) == 2
    [row] = ada.rows(f"workout_plans?id=eq.{plan['id']}")
    assert row["next_day_id"] == days["Legs"]["id"]


# Isolation between people


PRIVATE_TABLES = {
    "exercises": {"name": "taken"},
    "exercise_muscle_groups": {"involvement": "secondary"},
    "workout_plans": {"name": "taken"},
    "workout_plan_days": {"name": "taken"},
    "workout_plan_exercises": {"position": 9},
    "workout_sessions": {"notes": "taken"},
    "workout_entries": {"position": 9},
    "workout_entry_muscles": None,
    "strength_sets": {"reps": 9},
}


def row_filter(table, row):
    if table == "exercise_muscle_groups":
        return f"{table}?exercise_id=eq.{row['exercise_id']}"
    if table == "workout_entry_muscles":
        return f"{table}?entry_id=eq.{row['entry_id']}"
    return f"{table}?id=eq.{row['id']}"


def test_another_person_cannot_read_change_or_delete_anything(ada, bob, everything):
    assert set(everything) == set(PRIVATE_TABLES)
    for table, change in PRIVATE_TABLES.items():
        path = row_filter(table, everything[table])
        assert bob.rows(path) == [], table
        if change:
            assert bob.request("PATCH", path, change).json() == [], table
        if table not in ("exercises", "workout_entry_muscles"):
            assert bob.request("DELETE", path).json() == [], table
        # Still there and unchanged, so the empty answers above are denials.
        [current] = ada.rows(path)
        assert {**current, "updated_at": 0} == {**everything[table], "updated_at": 0}, table


def test_another_persons_records_cannot_be_used_as_parents(ada, bob, everything):
    """Bob's own valid rows, each attached to one of Ada's records."""
    plan, days = bob.plan("full_body")
    day_id = days["Full Body"]["id"]
    workout = bob.workout()
    ids = {table: row.get("id") for table, row in everything.items()}
    bench = bob.exercise("Bench Press")["id"]
    attempts = [
        ("workout_plan_days", {"plan_id": ids["workout_plans"], "name": "Mine", "position": 9}),
        (
            "workout_plan_exercises",
            {"plan_day_id": ids["workout_plan_days"], "exercise_id": bench, "position": 9},
        ),
        (
            "workout_plan_exercises",
            {"plan_day_id": day_id, "exercise_id": ids["exercises"], "position": 9},
        ),
        (
            "workout_sessions",
            {"plan_day_id": ids["workout_plan_days"], "occurred_on": "2026-12-31"},
        ),
        (
            "workout_entries",
            {"session_id": ids["workout_sessions"], "exercise_id": bench, "position": 9},
        ),
        (
            "workout_entries",
            {"session_id": workout["id"], "exercise_id": ids["exercises"], "position": 9},
        ),
        (
            "strength_sets",
            {"entry_id": ids["workout_entries"], "set_number": 9, "reps": 1, "weight_kg": 0},
        ),
    ]
    for table, values in attempts:
        refused = bob.request("POST", table, values)
        assert outcome(refused) == NO_SUCH_PARENT, (table, values)
        # The answer is the same for a record that does not exist, so it reveals nothing.
        theirs = next(value for value in values.values() if value in ids.values())
        missing = str(uuid.uuid4())
        unknown = {key: missing if value == theirs else value for key, value in values.items()}
        answer = bob.request("POST", table, unknown)
        assert answer.text.replace(missing, theirs) == refused.text, table

    # Existing rows cannot be pointed at Ada's records either.
    next_day = {"next_day_id": ids["workout_plan_days"]}
    assert bob.change_refused("workout_plans", plan, **next_day) == NO_SUCH_PARENT
    [item, *_] = bob.rows("workout_plan_exercises")
    exercise = {"exercise_id": ids["exercises"]}
    assert bob.change_refused("workout_plan_exercises", item, **exercise) == NO_SUCH_PARENT


def test_exercise_muscles_follow_the_owner_of_the_exercise(ada, bob, everything):
    muscle = {"muscle_group": "core", "involvement": "primary"}
    custom = everything["exercises"]["id"]
    assert bob.refused("exercise_muscle_groups", exercise_id=custom, **muscle) == NOT_ALLOWED
    catalog = bob.exercise("Bench Press")
    refused = bob.refused("exercise_muscle_groups", exercise_id=catalog["id"], **muscle)
    assert refused == NOT_ALLOWED
    path = f"exercise_muscle_groups?exercise_id=eq.{catalog['id']}"
    assert len(bob.rows(path)) == 3
    assert bob.request("PATCH", path, {"involvement": "secondary"}).json() == []
    assert bob.request("DELETE", path).json() == []
    assert len(ada.rows(path)) == 3


def test_owners_and_parents_cannot_be_written(ada, bob, everything):
    columns = {
        "exercises": ["owner_id"],
        "exercise_muscle_groups": ["exercise_id"],
        "workout_plans": ["user_id"],
        "workout_plan_days": ["user_id", "plan_id"],
        "workout_plan_exercises": ["user_id", "plan_day_id"],
        "workout_sessions": ["user_id", "plan_id", "plan_day_id"],
        "workout_entries": ["user_id", "session_id", "exercise_id"],
        "strength_sets": ["user_id", "entry_id"],
    }
    for table, names in columns.items():
        path = row_filter(table, everything[table])
        for name in names:
            refused = ada.request("PATCH", path, {name: bob.id})
            assert outcome(refused) == NOT_ALLOWED, (table, name)
    plan = {"name": "Spoofed", "split_type": "freestyle", "user_id": ada.id}
    assert bob.refused("workout_plans", **plan) == NOT_ALLOWED
    exercise = {"name": "Spoofed", "exercise_type": "strength", "owner_id": None}
    assert bob.refused("exercises", **exercise) == NOT_ALLOWED


def test_copies_and_timestamps_cannot_be_written(ada, everything):
    columns = {
        "workout_plans": ["id", "created_at", "updated_at"],
        "workout_sessions": ["split_type", "day_name", "completed_at", "created_at"],
        "workout_entries": ["exercise_name", "exercise_type"],
        "strength_sets": ["entry_type", "entry_state"],
    }
    for table, names in columns.items():
        for name in names:
            refused = ada.change_refused(table, everything[table], **{name: None})
            assert refused == NOT_ALLOWED, (table, name)


def test_the_catalog_is_shared_but_read_only(ada, bob):
    bench = ada.exercise("Bench Press")
    assert bench == bob.exercise("Bench Press")
    assert ada.request("PATCH", f"exercises?id=eq.{bench['id']}", {"name": "Mine"}).json() == []
    assert ada.change_refused("exercises", bench, owner_id=ada.id) == NOT_ALLOWED
    assert outcome(ada.request("DELETE", f"exercises?id=eq.{bench['id']}")) == NOT_ALLOWED
    muscles = {row["key"] for row in ada.rows("muscle_groups")}
    assert ada.refused("muscle_groups", key="neck", name="Neck") == NOT_ALLOWED
    used = {row["muscle_group"] for row in ada.rows("exercise_muscle_groups")}
    assert used == muscles


def test_signed_out_and_unverified_people_see_nothing(ada, auth, db, everything):
    tables = [*everything, "muscle_groups"]
    for table in tables:
        assert auth.rest("GET", table).status_code == 401, table
    # The token stays valid, so only the policies can deny these requests.
    db.execute("update auth.users set email_confirmed_at = null where id = %s", (ada.id,))
    for table in tables:
        assert ada.rows(table) == [], table
    assert ada.refused("workout_plans", name="New", split_type="freestyle") == NOT_ALLOWED


@pytest.mark.parametrize(
    ("child", "column", "parent"),
    [
        ("workout_plan_days", "plan_id", "workout_plans"),
        ("workout_plan_exercises", "plan_day_id", "workout_plan_days"),
        ("workout_plan_exercises", "exercise_id", "exercises"),
        ("workout_sessions", "plan_id", "workout_plans"),
        ("workout_sessions", "plan_day_id", "workout_plan_days"),
        ("workout_entries", "session_id", "workout_sessions"),
        ("strength_sets", "entry_id", "workout_entries"),
    ],
)
def test_ownership_holds_even_without_row_level_security(
    ada, bob, everything, db, child, column, parent
):
    """A mistake in privileged code cannot attach one person's row to another's either."""
    _, days = bob.plan("full_body")
    workout = bob.workout(plan_day_id=days["Full Body"]["id"])
    entry = bob.entry(workout)
    bob.add("strength_sets", entry_id=entry["id"], set_number=1, reps=1, weight_kg=0)
    with pytest.raises(psycopg.errors.ForeignKeyViolation):
        db.execute(
            f"update public.{child} set {column} = %s where user_id = %s",
            (everything[parent]["id"], bob.id),
        )


# Deleting


def test_deleting_an_account_deletes_all_its_records_and_nothing_else(
    ada, bob, everything, auth, db
):
    bob.plan("full_body")
    catalog = "select count(*) from public.exercises where owner_id is null"
    seeded = db.value(catalog)
    # Through Auth, which is how a real account is deleted.
    assert auth.admin_delete(ada.id).status_code == 200
    for table in everything:
        column = {"exercises": "owner_id", "exercise_muscle_groups": "exercise_id"}
        value = everything["exercises"]["id"] if table == "exercise_muscle_groups" else ada.id
        query = f"select count(*) from public.{table} where {column.get(table, 'user_id')} = %s"
        assert db.value(query, (value,)) == 0, table
    assert db.value(catalog) == seeded
    assert len(bob.rows("workout_plan_exercises")) == 3


def test_deleting_a_workout_deletes_its_entries_and_sets(ada, everything):
    ada.remove("workout_sessions", everything["workout_sessions"])
    for table in ("workout_entries", "workout_entry_muscles", "strength_sets"):
        assert ada.rows(table) == [], table
    assert len(ada.rows("workout_plans")) == 1
