"""Focused self-checks for the two required merge edge cases.

Run directly::

    python -m tests.scenarios

Scenario A — 配对最多却无法回放:
    Every pairing of the two sheets removes C before a same-second goal by C
    is replayed.  The maximum-pair scheme therefore fails ``has_feasible`` and
    the merge must fall back to the 0-pair scheme, which does replay.

Scenario B — 最优配对并列:
    One main substitution can pair with either of two secondary entries; both
    choices give the same pair count.  The API must not save a sheet, and must
    report both optimal pairings with their indexes in the two source sheets.
"""

from __future__ import annotations

from fastapi.testclient import TestClient

from app import merge, service, solver
from app.main import create_app

ROSTER = ["A", "B", "C", "D", "E", "F", "G", "H"]
STARTERS = ["A", "B", "C", "D", "E"]


def _sub(time, *pairs):
    return {
        "kind": "substitution",
        "time": time,
        "pairs": [{"off_player": off, "on_player": on} for off, on in pairs],
    }


def _sheet(events):
    return {
        "roster": ROSTER,
        "starters": STARTERS,
        "total_seconds": 1000,
        "target_player": "B",
        "required_seconds": 500,
        "events": events,
    }


def _create(client, payload):
    response = client.post("/submissions", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def _merge(client, main_id, secondary_id):
    return client.post(
        "/merges",
        json={
            "main_submission_id": main_id,
            "secondary_submission_id": secondary_id,
        },
    )


def scenario_max_pairs_cannot_replay() -> dict:
    """Return a summary of the fallback scenario and its observed result."""
    app = create_app(":memory:")
    with TestClient(app) as client:
        main_id = _create(
            client,
            _sheet([_sub(100, ("B", "F"), ("C", "G")), {"kind": "goal", "time": 100, "scorer": "C"}]),
        )
        secondary_id = _create(client, _sheet([_sub(101, ("C", "G"))]))

        # Show that the 1-pair scheme is the raw maximum but cannot replay.
        main = client.get(f"/submissions/{main_id}").json()
        secondary = client.get(f"/submissions/{secondary_id}").json()
        pairing = merge._enum_pairings(
            merge._replay_order(merge._slots(main["events"])),
            merge._replay_order(merge._slots(secondary["events"])),
        )
        records, _ = merge._build_records(main, secondary, max(pairing, key=len))
        feasible, reasons = solver.has_feasible(
            service.build_solve_input(
                roster=ROSTER,
                starters=STARTERS,
                total_seconds=1000,
                target_player="B",
                required_seconds=500,
                records=records,
            )
        )

        response = _merge(client, main_id, secondary_id)
        assert response.status_code == 201, response.text
        body = response.json()
        assert body["pair_count"] == 0
        assert body["submission"]["result"]["status"] != "needs_confirmation"
        return {
            "raw_max_pairs": max(len(item) for item in pairing),
            "raw_max_replayable": feasible,
            "raw_max_reason": reasons[0] if reasons else None,
            "chosen_pairs": body["pair_count"],
            "merged_events": len(body["submission"]["events"]),
        }


def scenario_tied_optimum() -> dict:
    """Return a summary of the tied-pairing scenario and its observed result."""
    app = create_app(":memory:")
    with TestClient(app) as client:
        main_id = _create(
            client, _sheet([_sub(100, ("B", "F"), ("C", "G"))])
        )
        secondary_id = _create(
            client, _sheet([_sub(101, ("B", "F")), _sub(102, ("C", "G"))])
        )
        response = _merge(client, main_id, secondary_id)
        detail = response.json()["detail"]
        assert response.status_code == 422
        assert detail["code"] == "ambiguous_pairing"
        assert detail["optimal_pair_count"] == 1
        assert len(detail["pairings"]) == 2
        assert len(client.get("/submissions").json()) == 2  # no new sheet
        return {
            "status": response.status_code,
            "code": detail["code"],
            "optimal_pair_count": detail["optimal_pair_count"],
            "pairings": [
                {
                    "main_event_indexes": item["main_event_indexes"],
                    "secondary_event_indexes": item["secondary_event_indexes"],
                }
                for item in detail["pairings"]
            ],
            "stored_submissions": 2,
        }


def main() -> None:
    print("Scenario A: max pairs cannot replay")
    for key, value in scenario_max_pairs_cannot_replay().items():
        print(f"  {key}: {value}")
    print("Scenario B: tied optimal pairing")
    for key, value in scenario_tied_optimum().items():
        print(f"  {key}: {value}")


if __name__ == "__main__":
    main()
