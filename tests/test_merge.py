"""Tests for merging two substitution sheets of the same match."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import merge, service, solver
from app.main import create_app


ROSTER = ["A", "B", "C", "D", "E", "F", "G", "H"]
STARTERS = ["A", "B", "C", "D", "E"]


@pytest.fixture()
def client(tmp_path):
    app = create_app(str(tmp_path / "merge.db"))
    with TestClient(app) as c:
        yield c


def sub(time, *pairs):
    return {
        "kind": "substitution",
        "time": time,
        "pairs": [{"off_player": off, "on_player": on} for off, on in pairs],
    }


def goal(time, scorer):
    return {"kind": "goal", "time": time, "scorer": scorer}


def sheet(events, *, target="B", required=500, total=1000, roster=None, starters=None):
    return {
        "roster": roster or ROSTER,
        "starters": starters or STARTERS,
        "total_seconds": total,
        "target_player": target,
        "required_seconds": required,
        "events": events,
    }


def create(client, payload):
    response = client.post("/submissions", json=payload)
    assert response.status_code == 201, response.text
    return response.json()["id"]


def merge_request(client, main_id, secondary_id):
    return client.post(
        "/merges",
        json={
            "main_submission_id": main_id,
            "secondary_submission_id": secondary_id,
        },
    )


def pair_indexes(pairs):
    return [(item["off_player"], item["on_player"]) for item in pairs]


def merged_pair_count(client, main_id, secondary_id):
    """Best pair count, accepting a tie response whose optimum is the count."""
    response = merge_request(client, main_id, secondary_id)
    if response.status_code == 201:
        return response.json()["pair_count"]
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "ambiguous_pairing", detail
    return detail["optimal_pair_count"]


# ---------------------------------------------------------------------------
# Successful merges
# ---------------------------------------------------------------------------

def test_merge_pairs_same_substitutions_and_uses_main_data(client):
    main_id = create(
        client,
        sheet(
            [
                sub(100, ("C", "F"), ("B", "F")),
                goal(300, "A"),
                sub(500, ("B", "H"), ("E", "G")),
            ]
        ),
    )
    secondary_id = create(
        client,
        sheet(
            [
                sub(102, ("B", "F")),
                goal(900, "D"),  # secondary goals are ignored
                sub(502, ("E", "G")),
            ]
        ),
    )

    response = merge_request(client, main_id, secondary_id)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["main_submission_id"] == main_id
    assert body["secondary_submission_id"] == secondary_id
    assert body["pair_count"] == 2
    assert len(body["pairs"]) == 2

    merged = body["submission"]
    assert merged["id"] == body["id"]
    assert merged["target_player"] == "B"
    assert merged["total_seconds"] == 1000
    # Two paired substitutions use the main sheet's times; the main goal is
    # kept, the secondary goal dropped.
    assert [event["kind"] for event in merged["events"]] == [
        "substitution",
        "goal",
        "substitution",
    ]
    assert merged["events"][0]["time"] == 100
    assert pair_indexes(merged["events"][0]["pairs"]) == [("B", "F")]
    assert merged["events"][1] == {
        "index": 1,
        "kind": "goal",
        "time": 300,
        "scorer": "A",
        "selected_option": None,
        "pairs": [],
    }
    assert merged["events"][2]["time"] == 500
    assert pair_indexes(merged["events"][2]["pairs"]) == [("E", "G")]
    assert body["pairs"][0]["main_time"] == 100
    assert body["pairs"][0]["secondary_time"] == 102
    assert body["pairs"][0]["merged_event_index"] == 0

    # Sources stay untouched.
    for source_id in (main_id, secondary_id):
        original = client.get(f"/submissions/{source_id}").json()
        assert original["id"] == source_id
        assert original["revision"] == 0
        assert len(original["events"]) == 3


def test_merge_detail_lists_source_event_indexes(client):
    main_id = create(client, sheet([sub(100, ("B", "F"))]))
    secondary_id = create(client, sheet([sub(101, ("B", "F"))]))
    body = merge_request(client, main_id, secondary_id).json()

    detail = client.get(f"/merges/{body['id']}")
    assert detail.status_code == 200, detail.text
    payload = detail.json()
    assert payload["main"]["id"] == main_id
    assert payload["secondary"]["id"] == secondary_id
    assert payload["main"]["events"][0]["index"] == 0
    assert payload["secondary"]["events"][0]["index"] == 0
    assert payload["pairs"][0]["main_event_index"] == 0
    assert payload["pairs"][0]["secondary_event_index"] == 0
    assert payload["pairs"][0]["merged_event_index"] == 0
    assert client.get("/merges/nope").status_code == 404


def test_merge_is_queryable_and_confirmable(client):
    # Both sheets carry the same two candidates, so the intersection still has
    # two options and the merged sheet can be confirmed.
    main_id = create(client, sheet([sub(100, ("C", "F"), ("B", "F"))]))
    secondary_id = create(client, sheet([sub(101, ("B", "F"), ("C", "F"))]))
    merged_id = merge_request(client, main_id, secondary_id).json()["id"]

    stored = client.get(f"/submissions/{merged_id}")
    assert stored.status_code == 200
    assert merged_id in [item["id"] for item in client.get("/submissions").json()]
    assert len(stored.json()["events"][0]["pairs"]) == 2

    response = client.post(
        f"/submissions/{merged_id}/confirmations",
        json={"event_index": 0, "option": 1},
    )
    assert response.status_code == 200, response.text
    assert response.json()["events"][0]["selected_option"] == 1
    assert response.json()["revision"] == 1


def test_unpaired_substitutions_are_copied(client):
    main_id = create(client, sheet([sub(100, ("B", "F"))]))
    secondary_id = create(
        client, sheet([sub(100, ("B", "F")), sub(600, ("A", "G"))])
    )
    body = merge_request(client, main_id, secondary_id).json()
    assert body["pair_count"] == 1
    times = [event["time"] for event in body["submission"]["events"]]
    assert times == [100, 600]
    # The paired entry keeps the main sheet's time; the secondary-only entry is
    # copied verbatim.
    assert pair_indexes(body["submission"]["events"][1]["pairs"]) == [("A", "G")]


# ---------------------------------------------------------------------------
# Pairing rules
# ---------------------------------------------------------------------------

def test_pairing_requires_common_candidate(client):
    main_id = create(client, sheet([sub(100, ("B", "F"))]))
    different = create(client, sheet([sub(100, ("C", "G"))]))
    assert merged_pair_count(client, main_id, different) == 0


def test_pairing_time_gap_boundary():
    main = merge.Slot(0, 0, 100, (("B", "F"),))
    assert merge._can_pair(main, merge.Slot(0, 0, 97, (("B", "F"),)))
    assert merge._can_pair(main, merge.Slot(0, 0, 103, (("B", "F"),)))
    assert not merge._can_pair(main, merge.Slot(0, 0, 96, (("B", "F"),)))
    assert not merge._can_pair(main, merge.Slot(0, 0, 104, (("B", "F"),)))
    assert not merge._can_pair(main, merge.Slot(0, 0, 100, (("C", "F"),)))


def test_pairing_three_second_gap_merges(client):
    main_id = create(client, sheet([sub(100, ("B", "F"))]))
    close = create(client, sheet([sub(103, ("B", "F"))]))
    body = merge_request(client, main_id, close)
    assert body.status_code == 201, body.text
    assert body.json()["pair_count"] == 1


def test_pairing_gap_too_large_is_not_forced(client):
    # Same candidate four seconds apart cannot be paired; copying both leaves
    # B leaving twice, so no valid merge exists.  The API must explain rather
    # than save a sheet that cannot replay.
    main_id = create(client, sheet([sub(100, ("B", "F"))]))
    far = create(client, sheet([sub(104, ("B", "F"))]))
    response = merge_request(client, main_id, far)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "no_valid_merge"
    assert any("不在场上" in reason for reason in detail["reasons"])


def test_crossing_pairs_are_not_allowed():
    # Replay orders are (time, entry): pairing both entries would cross, so the
    # enumerator must offer no two-pair matching.
    main_slots = [
        merge.Slot(event_index=0, position=0, time=100, pairs=(("B", "F"),)),
        merge.Slot(event_index=1, position=1, time=102, pairs=(("C", "G"),)),
    ]
    secondary_slots = [
        merge.Slot(event_index=0, position=0, time=101, pairs=(("C", "G"),)),
        merge.Slot(event_index=1, position=1, time=102, pairs=(("B", "F"),)),
    ]
    pairings = merge._enum_pairings(main_slots, secondary_slots)
    assert max(len(pairing) for pairing in pairings) == 1
    assert {
        (main.event_index, secondary.event_index)
        for pairing in pairings
        for main, secondary in pairing
    } == {(0, 1), (1, 0)}


def test_non_crossing_pairs_are_allowed():
    main_slots = [
        merge.Slot(event_index=0, position=0, time=100, pairs=(("B", "F"),)),
        merge.Slot(event_index=1, position=1, time=200, pairs=(("C", "G"),)),
    ]
    secondary_slots = [
        merge.Slot(event_index=0, position=0, time=101, pairs=(("B", "F"),)),
        merge.Slot(event_index=1, position=1, time=201, pairs=(("C", "G"),)),
    ]
    pairings = merge._enum_pairings(main_slots, secondary_slots)
    assert max(len(pairing) for pairing in pairings) == 2


def test_same_second_main_events_come_first(client):
    main_id = create(client, sheet([sub(100, ("B", "F"))]))
    secondary_id = create(client, sheet([sub(100, ("A", "G"))]))
    body = merge_request(client, main_id, secondary_id).json()
    assert body["pair_count"] == 0
    assert pair_indexes(body["submission"]["events"][0]["pairs"]) == [("B", "F")]
    assert pair_indexes(body["submission"]["events"][1]["pairs"]) == [("A", "G")]


def test_confirmed_entries_only_count_with_confirmed_candidate(client):
    # Main records C->F first, B->F second; confirm C->F.
    main_id = create(client, sheet([sub(100, ("C", "F"), ("B", "F"))]))
    confirmed = client.post(
        f"/submissions/{main_id}/confirmations",
        json={"event_index": 0, "option": 1},
    )
    assert confirmed.status_code == 200

    # The secondary's B->F does not intersect the confirmed C->F: no pair, and
    # the copied secondary substitution stays feasible.
    disjoint = create(client, sheet([sub(101, ("B", "G"))]))
    body = merge_request(client, main_id, disjoint).json()
    assert body["pair_count"] == 0
    assert len(body["submission"]["events"]) == 2

    # The secondary's confirmed candidate agrees and becomes the only merge
    # candidate.
    agreeing = create(client, sheet([sub(101, ("C", "F"))]))
    body = merge_request(client, main_id, agreeing).json()
    assert body["pair_count"] == 1
    assert len(body["pairs"][0]["candidates"]) == 1
    assert body["pairs"][0]["candidates"][0]["off_player"] == "C"


# ---------------------------------------------------------------------------
# Source validation
# ---------------------------------------------------------------------------

def test_incompatible_sheets_are_rejected(client):
    main_id = create(client, sheet([sub(100, ("B", "F"))]))

    different_roster = create(
        client, sheet([sub(100, ("B", "F"))], roster=ROSTER + ["I"])
    )
    response = merge_request(client, main_id, different_roster)
    assert response.status_code == 422
    assert "名单" in " ".join(response.json()["detail"]["reasons"])

    different_starters = create(
        client, sheet([sub(100, ("B", "H"))], starters=["A", "B", "C", "D", "G"])
    )
    response = merge_request(client, main_id, different_starters)
    assert response.status_code == 422
    assert "首发" in " ".join(response.json()["detail"]["reasons"])

    different_total = create(client, sheet([sub(100, ("B", "F"))], total=1100))
    response = merge_request(client, main_id, different_total)
    assert response.status_code == 422
    assert "总秒数" in " ".join(response.json()["detail"]["reasons"])

    response = merge_request(client, main_id, main_id)
    assert response.status_code == 422
    assert "同一条" in " ".join(response.json()["detail"]["reasons"])


def test_more_than_six_substitutions_is_rejected(client):
    # Alternate B and F so every one of the seven substitutions is possible.
    seven = [
        sub(10, ("B", "F")),
        sub(20, ("F", "B")),
        sub(30, ("B", "F")),
        sub(40, ("F", "B")),
        sub(50, ("B", "F")),
        sub(60, ("F", "B")),
        sub(70, ("B", "F")),
    ]
    seven_payload = sheet(seven, required=0)
    response = client.post("/submissions", json=seven_payload)
    assert response.status_code == 201, response.text
    seven_id = response.json()["id"]

    good_id = create(client, sheet([sub(100, ("B", "F"))]))
    response = merge_request(client, good_id, seven_id)
    assert response.status_code == 422
    assert "最多 6 笔" in " ".join(response.json()["detail"]["reasons"])


def test_merge_persists_across_restart(tmp_path):
    db = str(tmp_path / "persist-merge.db")
    app1 = create_app(db)
    with TestClient(app1) as c1:
        main_id = create(c1, sheet([sub(100, ("B", "F"))]))
        secondary_id = create(c1, sheet([sub(101, ("B", "F"))]))
        merged_id = merge_request(c1, main_id, secondary_id).json()["id"]

    app2 = create_app(db)
    with TestClient(app2) as c2:
        detail = c2.get(f"/merges/{merged_id}")
        assert detail.status_code == 200
        body = detail.json()
        assert body["main"]["id"] == main_id
        assert body["secondary"]["id"] == secondary_id
        assert body["submission"]["id"] == merged_id
        assert body["pair_count"] == 1


def test_missing_sources_return_404(client):
    main_id = create(client, sheet([sub(100, ("B", "F"))]))
    response = merge_request(client, main_id, "does-not-exist")
    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "not_found"
    assert len(client.get("/submissions").json()) == 1


# ---------------------------------------------------------------------------
# Optimality: maximum pairs, ties, no solution
# ---------------------------------------------------------------------------

def test_max_pairing_that_cannot_replay_is_skipped(client):
    """The qualifying pairing count is maximised, not the raw pairing count.

    Pairing the two substitutions removes C before the same-second goal is
    replayed, so the 1-pair scheme is infeasible.  The 0-pair scheme keeps both
    events and replays fine, so the merge must succeed with zero pairs instead
    of saving the larger but impossible pairing.
    """
    main_id = create(
        client,
        sheet([sub(100, ("B", "F"), ("C", "G")), goal(100, "C")]),
    )
    secondary_id = create(client, sheet([sub(101, ("C", "G"))]))

    # Demonstrate the 1-pair scheme really is infeasible in the solver's terms.
    main_row = client.get(f"/submissions/{main_id}").json()
    secondary_row = client.get(f"/submissions/{secondary_id}").json()
    main_slots = merge._replay_order(merge._slots(main_row["events"]))
    secondary_slots = merge._replay_order(merge._slots(secondary_row["events"]))
    pairings = merge._enum_pairings(main_slots, secondary_slots)
    assert max(len(p) for p in pairings) == 1
    full_pairing = next(p for p in pairings if len(p) == 1)
    records, _ = merge._build_records(main_row, secondary_row, full_pairing)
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
    assert feasible is False
    assert any("进球者 C" in reason for reason in reasons)

    response = merge_request(client, main_id, secondary_id)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["pair_count"] == 0
    assert [event["kind"] for event in body["submission"]["events"]] == [
        "substitution",
        "goal",
        "substitution",
    ]


def test_tied_optimal_pairings_report_event_indexes(client):
    """Two different 1-pair schemes are both valid; the API lists both."""
    main_id = create(client, sheet([sub(100, ("B", "F"), ("C", "G"))]))
    secondary_id = create(
        client, sheet([sub(101, ("B", "F")), sub(102, ("C", "G"))])
    )
    response = merge_request(client, main_id, secondary_id)
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "ambiguous_pairing"
    assert detail["optimal_pair_count"] == 1
    seen = {
        (
            tuple(item["main_event_indexes"]),
            tuple(item["secondary_event_indexes"]),
        )
        for item in detail["pairings"]
    }
    assert seen == {((0,), (0,)), ((0,), (1,))}
    # The tie response points at indexes in the two original sheets and says
    # explicitly that no merged sheet was saved.
    for item in detail["pairings"]:
        assert item["pairs"][0]["main_event_index"] == 0
        assert item["pairs"][0]["secondary_event_index"] in (0, 1)
        assert item["pairs"][0]["merged_event_index"] is None
    # Both source sheets remain unchanged and no new sheet was stored.
    assert client.get(f"/submissions/{main_id}").json()["revision"] == 0
    assert client.get(f"/submissions/{secondary_id}").json()["revision"] == 0
    assert len(client.get("/submissions").json()) == 2


def test_tie_across_multiple_pairs_is_reported_fully(client):
    main_id = create(
        client,
        sheet(
            [
                sub(100, ("B", "F"), ("C", "G")),
                sub(300, ("A", "H")),
            ]
        ),
    )
    # Two equally good partners for the first main event (B->F at 99, C->G at
    # 101) plus a partner for the second (A->H at 301): two distinct 2-pair
    # schemes, both valid.
    alternative = create(
        client,
        sheet(
            [
                sub(99, ("B", "F")),
                sub(101, ("C", "G")),
                sub(301, ("A", "H")),
            ]
        ),
    )
    response = merge_request(client, main_id, alternative)
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "ambiguous_pairing"
    assert detail["optimal_pair_count"] == 2
    assert len(detail["pairings"]) == 2
    for item in detail["pairings"]:
        assert item["main_event_indexes"] == [0, 1]
        assert item["secondary_event_indexes"][1] == 2  # A->H always pairs
        assert item["secondary_event_indexes"][0] in (0, 1)


def test_no_valid_merge_explains_why(client):
    # Each sheet alone is fine, but copying the secondary C->G after the main
    # C->F leaves C off the pitch, and the two candidates are disjoint so they
    # cannot be paired away.
    main_id = create(client, sheet([sub(100, ("C", "F"))]))
    secondary_id = create(client, sheet([sub(100, ("C", "G"))]))
    response = merge_request(client, main_id, secondary_id)
    assert response.status_code == 422, response.text
    detail = response.json()["detail"]
    assert detail["code"] == "no_valid_merge"
    assert detail["reasons"]
    assert any("回放" in reason or "不在场上" in reason for reason in detail["reasons"])
    assert len(client.get("/submissions").json()) == 2


def test_all_schemes_infeasible_when_source_copy_breaks_replay(client):
    # Same shape, but with a main goal at the same second as the substitution:
    # merging in the secondary event removes its scorer.
    main_id = create(client, sheet([sub(100, ("B", "F")), goal(100, "C")]))
    secondary_id = create(client, sheet([sub(101, ("B", "G"))]))
    response = merge_request(client, main_id, secondary_id)
    assert response.status_code == 422
    detail = response.json()["detail"]
    assert detail["code"] == "no_valid_merge"
    assert any("进球者" in reason or "回放" in reason for reason in detail["reasons"])
