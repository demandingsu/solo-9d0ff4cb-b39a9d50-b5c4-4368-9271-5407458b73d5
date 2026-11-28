"""Application service: validation hand-off, solving and result shaping."""

from __future__ import annotations

from typing import Any

from . import solver
from .schemas import EventIn, SubmissionCreate
from .solver import Event, Pair, SolveInput


def events_to_records(events: list[EventIn]) -> list[dict[str, Any]]:
    """Convert request events to the persisted representation.

    ``selected_option`` is always ``None`` on creation: nothing is confirmed yet.
    """
    records: list[dict[str, Any]] = []
    for event in events:
        records.append(
            {
                "kind": event.kind,
                "time": event.time,
                "scorer": event.scorer,
                "selected_option": None,
                "pairs": [
                    {"option": option, "off_player": pair.off_player, "on_player": pair.on_player}
                    for option, pair in enumerate(event.pairs, start=1)
                ],
            }
        )
    return records


def records_to_events(records: list[dict[str, Any]]) -> list[Event]:
    events: list[Event] = []
    for index, record in enumerate(records):
        pairs = tuple(
            Pair(
                off_player=pair["off_player"],
                on_player=pair["on_player"],
                option=pair.get("option", position + 1),
            )
            for position, pair in enumerate(record.get("pairs", []))
        )
        events.append(
            Event(
                index=index,
                time=record["time"],
                kind=record["kind"],
                pairs=pairs,
                scorer=record.get("scorer"),
                selected_option=record.get("selected_option"),
            )
        )
    return events


def records_to_out(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        {
            "index": index,
            "kind": record["kind"],
            "time": record["time"],
            "scorer": record.get("scorer"),
            "selected_option": record.get("selected_option"),
            "pairs": record.get("pairs", []),
        }
        for index, record in enumerate(records)
    ]


def build_solve_input(
    *,
    roster: list[str],
    starters: list[str],
    total_seconds: int,
    target_player: str,
    required_seconds: int,
    records: list[dict[str, Any]],
) -> SolveInput:
    return SolveInput(
        roster=tuple(roster),
        starters=tuple(starters),
        total_seconds=total_seconds,
        target_player=target_player,
        required_seconds=required_seconds,
        events=tuple(records_to_events(records)),
    )


def solve_records(
    *,
    roster: list[str],
    starters: list[str],
    total_seconds: int,
    target_player: str,
    required_seconds: int,
    records: list[dict[str, Any]],
) -> tuple[solver.Analysis, dict[str, Any]]:
    """Run the solver and render the API result payload.

    Raises :class:`solver.InfeasibleError` when the sheet has no feasible record.
    """
    data = build_solve_input(
        roster=roster,
        starters=starters,
        total_seconds=total_seconds,
        target_player=target_player,
        required_seconds=required_seconds,
        records=records,
    )
    analysis = solver.analyze(data)
    return analysis, render_result(analysis, target_player, required_seconds)


def render_result(
    analysis: solver.Analysis, target_player: str, required_seconds: int
) -> dict[str, Any]:
    result: dict[str, Any] = {
        "status": analysis.status,
        "qualified": analysis.qualified,
        "target_player": target_player,
        "required_seconds": required_seconds,
        "target_seconds_min": analysis.target_seconds_min,
        "target_seconds_max": analysis.target_seconds_max,
        "counts": {
            "feasible_records": analysis.feasible_records,
            "qualified_records": analysis.qualified_records,
            "unqualified_records": analysis.unqualified_records,
            "ambiguous_substitutions": analysis.ambiguous_substitution_count,
            "unresolved_ambiguous_substitutions": analysis.unresolved_ambiguous_count,
        },
        "min_confirmations": analysis.min_confirmations,
        "clips": [],
        "alternative_sets": [],
        "decision_table": [],
    }

    interval = (
        f"{analysis.target_seconds_min} 秒"
        if analysis.target_seconds_min == analysis.target_seconds_max
        else f"{analysis.target_seconds_min}~{analysis.target_seconds_max} 秒"
    )

    if analysis.status == "passed":
        result["message"] = (
            f"所有 {analysis.feasible_records} 组可行记录结论一致："
            f"{target_player} 上场 {interval}，达到 {required_seconds} 秒。"
        )
        return result

    if analysis.status == "failed":
        result["message"] = (
            f"所有 {analysis.feasible_records} 组可行记录结论一致："
            f"{target_player} 上场 {interval}，未达到 {required_seconds} 秒。"
        )
        return result

    result["message"] = (
        f"可行记录结论不一致：{target_player} 上场 {interval}，"
        f"其中 {analysis.qualified_records} 组达标、"
        f"{analysis.unqualified_records} 组未达标；"
        f"至少核实 {analysis.min_confirmations} 笔换人即可判定。"
    )
    result["clips"] = [
        {
            "event_index": confirmation.event_index,
            "substitution_number": confirmation.substitution_number,
            "time": confirmation.time,
            "label": (
                f"第 {confirmation.substitution_number} 笔换人"
                f"（第 {confirmation.time} 秒）"
            ),
            "candidates": [
                {
                    "option": pair.option,
                    "off_player": pair.off_player,
                    "on_player": pair.on_player,
                }
                for pair in confirmation.candidates
            ],
        }
        for confirmation in analysis.confirmations
    ]
    canonical = frozenset(clip["event_index"] for clip in result["clips"])
    times_by_index = {
        event.event_index: event.time for event in analysis.ambiguous_events
    }
    alternatives = [
        {
            "size": len(event_indexes),
            "event_indexes": list(event_indexes),
            "times": [times_by_index[event_index] for event_index in event_indexes],
        }
        for event_indexes in analysis.minimal_sets
        if frozenset(event_indexes) != canonical
    ]
    alternatives = sorted(
        alternatives, key=lambda item: (item["size"], item["event_indexes"])
    )
    result["alternative_sets"] = alternatives
    result["decision_table"] = [
        {
            "options": [
                {"event_index": event_index, "option": option}
                for event_index, option in row.options
            ],
            "verdict": row.verdict,
        }
        for row in analysis.decision_table
    ]
    return result


def result_from_create(payload: SubmissionCreate) -> tuple[
    str, dict[str, Any], list[dict[str, Any]]
]:
    records = events_to_records(payload.events)
    analysis, result = solve_records(
        roster=payload.roster,
        starters=payload.starters,
        total_seconds=payload.total_seconds,
        target_player=payload.target_player,
        required_seconds=payload.required_seconds,
        records=records,
    )
    return analysis.status, result, records


def merge_sheets(
    store: Any,
    main_submission_id: str,
    secondary_submission_id: str,
) -> tuple[str, dict[str, Any]]:
    """Merge two stored sheets and persist the winning result.

    Returns ``(new_id, merge_row)``.  Raises :class:`app.merge.MergeError` with
    ``code == "not_found"`` when either source is missing; nothing is written
    unless a unique optimal merge exists.
    """
    from . import merge  # local import: merge imports this module

    main_id = main_submission_id.strip()
    secondary_id = secondary_submission_id.strip()
    with store.merge_lock():
        main = store.get_submission_unlocked(main_id)
        secondary = store.get_submission_unlocked(secondary_id)
        if main is None or secondary is None:
            missing = [
                entry
                for entry, row in (("主表", main), ("副表", secondary))
                if row is None
            ]
            raise merge.MergeError(
                "not_found", f"{'、'.join(missing)}不存在，无法合并。"
            )

        plan = merge.plan_merge(main, secondary)
        records = plan.records
        analysis, result = solve_records(
            roster=main["roster"],
            starters=main["starters"],
            total_seconds=main["total_seconds"],
            target_player=main["target_player"],
            required_seconds=main["required_seconds"],
            records=records,
        )
        pair_payload = merge.pair_payload(plan)
        new_id = store.insert_merge(
            main_submission_id=main["id"],
            secondary_submission_id=secondary["id"],
            pair_count=plan.pair_count,
            pairs=pair_payload,
            roster=main["roster"],
            starters=main["starters"],
            total_seconds=main["total_seconds"],
            target_player=main["target_player"],
            required_seconds=main["required_seconds"],
            events=records,
            status=analysis.status,
            result=result,
        )
        record = store.get_merge(new_id)
        if record is None:  # defensive: just written
            raise merge.MergeError("not_found", "合并结果写入后无法读取")
        return new_id, record

