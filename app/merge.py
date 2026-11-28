"""Merge two assistants' substitution sheets for the same match.

Rules (see the README for the user-facing description):

* Both sheets must describe the same roster (as a set), the same starters (as a
  set) and the same ``total_seconds``; each sheet may contain at most six
  substitutions.
* A substitution from the main sheet may be paired with one from the secondary
  sheet when their times differ by at most three seconds and their effective
  candidate pairs intersect.  Each substitution is used at most once and the
  pairing may not cross in either sheet's replay order.
* For an entry that already has a confirmed option, only that option counts as
  a candidate (both when pairing and when intersecting).
* A paired substitution keeps the main sheet's time; its candidates become the
  intersection of the two effective candidate lists.  Unpaired substitutions
  are copied verbatim.  Goals, target player and required seconds come from the
  main sheet.  Events at the same second list main-sheet events first and keep
  each sheet's entry order inside that sheet.
* A merge scheme is qualified when the merged sheet respects the original
  submission limits and at least one candidate completion replays feasibly.
  Among qualified schemes the one with the most pairs wins.  A unique optimal
  result is saved as a normal submission; several genuinely different optimal
  results are reported as a tie.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from pydantic import ValidationError

from . import service, solver
from .schemas import SubmissionCreate
from .solver import SolveInput

MAX_SUBSTITUTIONS_PER_SHEET = 6
MAX_PAIR_TIME_GAP = 3


@dataclass(frozen=True)
class Slot:
    """One substitution inside a sheet, with its effective candidate pairs."""

    event_index: int  # position in the stored events list
    position: int  # entry order in the stored events list
    time: int
    pairs: tuple[tuple[str, str], ...]  # effective (off, on) candidates


@dataclass(frozen=True)
class MergePlan:
    pair_count: int
    pairing: tuple[tuple[Slot, Slot], ...]
    records: list[dict[str, Any]]
    #: main event index -> merged event index, for paired substitutions only
    merged_indexes: dict[int, int]


class MergeError(Exception):
    """A merge that cannot be decided or cannot be performed.

    ``code`` is the machine-readable reason used by the API handler; ``extra``
    carries additional fields merged into the error details (for example the
    tied optimal pairings).
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        reasons: Iterable[str] = (),
        extra: dict[str, Any] | None = None,
    ):
        self.code = code
        self.message = message
        self.reasons = list(reasons)
        self.extra = extra or {}
        super().__init__(message)


def _effective_pairs(record: dict[str, Any]) -> tuple[tuple[str, str], ...]:
    """Candidate pairs that count for pairing and intersection.

    A confirmed entry contributes only its confirmed pair.
    """
    pairs = record.get("pairs", [])
    selected = record.get("selected_option")
    if selected is None:
        return tuple((pair["off_player"], pair["on_player"]) for pair in pairs)
    chosen = [
        (pair["off_player"], pair["on_player"])
        for position, pair in enumerate(pairs)
        if pair.get("option", position + 1) == selected
    ]
    if not chosen:  # defensive: stored data is validated on creation
        raise MergeError(
            "bad_source",
            f"事件 #{record.get('position', '?')} 的补记选项 {selected} 不存在",
        )
    return tuple(chosen)


def _slots(events: list[dict[str, Any]]) -> list[Slot]:
    result: list[Slot] = []
    for position, record in enumerate(events):
        if record["kind"] != "substitution":
            continue
        result.append(
            Slot(
                event_index=position,
                position=position,
                time=record["time"],
                pairs=_effective_pairs(record),
            )
        )
    return result


def _replay_order(slots: list[Slot]) -> list[Slot]:
    # Stable sort: equal times keep the entry order, as during replay.
    return sorted(slots, key=lambda slot: (slot.time, slot.position))


def _common_pairs(main: Slot, secondary: Slot) -> tuple[tuple[str, str], ...]:
    secondary_pairs = set(secondary.pairs)
    return tuple(pair for pair in main.pairs if pair in secondary_pairs)


def _can_pair(main: Slot, secondary: Slot) -> bool:
    if abs(main.time - secondary.time) > MAX_PAIR_TIME_GAP:
        return False
    return bool(_common_pairs(main, secondary))


def _enum_pairings(
    main_slots: list[Slot], secondary_slots: list[Slot]
) -> list[tuple[tuple[Slot, Slot], ...]]:
    """Every non-crossing partial matching between the two replay orders."""
    results: list[tuple[tuple[Slot, Slot], ...]] = []

    def walk(index: int, last_secondary: int, current: list[tuple[Slot, Slot]]):
        if index == len(main_slots):
            results.append(tuple(current))
            return
        # Leave this main substitution unpaired.
        walk(index + 1, last_secondary, current)
        main = main_slots[index]
        for position in range(last_secondary + 1, len(secondary_slots)):
            secondary = secondary_slots[position]
            if _can_pair(main, secondary):
                current.append((main, secondary))
                walk(index + 1, position, current)
                current.pop()

    walk(0, -1, [])
    return results


def _copy_record(record: dict[str, Any]) -> dict[str, Any]:
    return {
        "kind": record["kind"],
        "time": record["time"],
        "scorer": record.get("scorer"),
        "selected_option": record.get("selected_option"),
        "pairs": [dict(pair) for pair in record.get("pairs", [])],
    }


def _build_records(
    main: dict[str, Any],
    secondary: dict[str, Any],
    pairing: tuple[tuple[Slot, Slot], ...],
) -> tuple[list[dict[str, Any]], dict[int, int]]:
    """Merge events and map paired main event indexes to merged indexes.

    Order: chronological; at the same second main-sheet events come first;
    inside a sheet the entry order is kept.  Paired substitutions keep the main
    sheet's time.  Only substitutions are copied from the secondary sheet, and
    any paired secondary entry is already represented by its main partner.
    """
    paired_by_main = {slot.event_index: (slot, other) for slot, other in pairing}
    used_secondary = {other.event_index for _, other in pairing}

    merged_indexes: dict[int, int] = {}
    entries: list[tuple[tuple[int, int, int], dict[str, Any], int | None]] = []
    for position, record in enumerate(main["events"]):
        is_replacement = (
            record["kind"] == "substitution" and position in paired_by_main
        )
        if is_replacement:
            slot, other = paired_by_main[position]
            merged = {
                "kind": "substitution",
                "time": record["time"],
                "scorer": None,
                "selected_option": None,
                "pairs": [
                    {"option": option, "off_player": off, "on_player": on}
                    for option, (off, on) in enumerate(_common_pairs(slot, other), 1)
                ],
            }
            merged_indexes[position] = -1
        else:
            merged = _copy_record(record)
        entries.append(
            ((merged["time"], 0, position), merged, position if is_replacement else None)
        )

    for position, record in enumerate(secondary["events"]):
        if record["kind"] != "substitution" or position in used_secondary:
            continue  # goals come from the main sheet; paired ones are merged
        entries.append(
            ((record["time"], 1, position), _copy_record(record), None)
        )

    entries.sort(key=lambda item: item[0])
    records = [item[1] for item in entries]
    for merged_index, (_, _, main_position) in enumerate(entries):
        if main_position is not None:
            merged_indexes[main_position] = merged_index
    return records, merged_indexes


def _event_payload(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    payload = []
    for record in records:
        if record["kind"] == "goal":
            payload.append(
                {"kind": "goal", "time": record["time"], "scorer": record.get("scorer")}
            )
        else:
            payload.append(
                {
                    "kind": "substitution",
                    "time": record["time"],
                    "pairs": [
                        {
                            "off_player": pair["off_player"],
                            "on_player": pair["on_player"],
                        }
                        for pair in record["pairs"]
                    ],
                }
            )
    return payload


def _validate_limits(main: dict[str, Any], records: list[dict[str, Any]]) -> str | None:
    """Return a human-readable reason if the merged sheet breaks sheet limits."""
    try:
        SubmissionCreate(
            roster=main["roster"],
            starters=main["starters"],
            total_seconds=main["total_seconds"],
            target_player=main["target_player"],
            required_seconds=main["required_seconds"],
            events=_event_payload(records),
        )
    except ValidationError as exc:
        messages: list[str] = []
        for error in exc.errors():
            message = str(error.get("msg", "")).removeprefix("Value error, ")
            if message and message not in messages:
                messages.append(message)
        return "；".join(messages) or "合并结果不符合原表单限制"
    return None


def _solve_input(main: dict[str, Any], records: list[dict[str, Any]]) -> SolveInput:
    return service.build_solve_input(
        roster=main["roster"],
        starters=main["starters"],
        total_seconds=main["total_seconds"],
        target_player=main["target_player"],
        required_seconds=main["required_seconds"],
        records=records,
    )


def _signature(records: list[dict[str, Any]]) -> tuple[tuple[Any, ...], ...]:
    """Canonical identity of a merged sheet.

    Pairings that produce exactly the same sheet (for example two secondary
    copies of the same substitution) are not a genuine tie.
    """
    return tuple(
        (
            record["kind"],
            record["time"],
            record.get("scorer"),
            record.get("selected_option"),
            tuple(
                (pair.get("option"), pair["off_player"], pair["on_player"])
                for pair in record.get("pairs", [])
            ),
        )
        for record in records
    )


def _pair_detail(
    pairing: tuple[tuple[Slot, Slot], ...],
    merged_indexes: dict[int, int] | None = None,
) -> list[dict[str, Any]]:
    return [
        {
            "main_event_index": main.event_index,
            "secondary_event_index": secondary.event_index,
            "merged_event_index": (merged_indexes or {}).get(main.event_index),
            "main_time": main.time,
            "secondary_time": secondary.time,
            "time": main.time,
            "candidates": [
                {"option": option, "off_player": off, "on_player": on}
                for option, (off, on) in enumerate(
                    _common_pairs(main, secondary), start=1
                )
            ],
        }
        for main, secondary in pairing
    ]


def _check_sources(main: dict[str, Any], secondary: dict[str, Any]) -> None:
    reasons: list[str] = []
    if main["id"] == secondary["id"]:
        reasons.append("主表与副表不能是同一条记录")
    if main["total_seconds"] != secondary["total_seconds"]:
        reasons.append(
            f"比赛总秒数不一致：主表 {main['total_seconds']} 秒，"
            f"副表 {secondary['total_seconds']} 秒"
        )
    if set(main["roster"]) != set(secondary["roster"]):
        reasons.append("两表的球员名单不一致")
    if set(main["starters"]) != set(secondary["starters"]):
        reasons.append("两表的首发名单不一致")

    for label, sheet in (("主表", main), ("副表", secondary)):
        substitutions = [e for e in sheet["events"] if e["kind"] == "substitution"]
        if len(substitutions) > MAX_SUBSTITUTIONS_PER_SHEET:
            reasons.append(
                f"{label}有 {len(substitutions)} 笔换人，"
                f"合表要求每表最多 {MAX_SUBSTITUTIONS_PER_SHEET} 笔"
            )

    if reasons:
        raise MergeError(
            "incompatible_sheets",
            "两份表不能合并：基本资料或换人笔数不符合合表要求。",
            reasons=reasons,
        )


def plan_merge(main: dict[str, Any], secondary: dict[str, Any]) -> MergePlan:
    """Choose the best valid merge, or raise :class:`MergeError`.

    ``main`` and ``secondary`` are stored submission rows (as returned by
    :meth:`app.store.Store.get_submission`).  Neither is modified.
    """
    _check_sources(main, secondary)

    main_slots = _replay_order(_slots(main["events"]))
    secondary_slots = _replay_order(_slots(secondary["events"]))
    pairings = _enum_pairings(main_slots, secondary_slots)

    def pairing_key(pairing: tuple[tuple[Slot, Slot], ...]):
        return (
            -len(pairing),
            tuple(
                (main_slot.event_index, other.event_index)
                for main_slot, other in pairing
            ),
        )

    # Examine the largest pairings first: once a pair count has a qualified
    # result, smaller schemes cannot beat it, so we can stop.
    pairings.sort(key=pairing_key)

    # A merge scheme is qualified when the merged sheet respects the original
    # submission limits and at least one candidate completion replays feasibly.
    # Among qualified schemes the one with the most pairs wins.  Uniqueness is
    # judged on the pairing itself (which event indexes pair up); anything else
    # with the same pair count but a different pairing is reported as a tie.
    # Feasibility is cached per merged sheet because several pairings can build
    # the same one.
    valid: dict[tuple[tuple[int, int], ...], MergePlan] = {}
    failures: list[str] = []
    feasibility: dict[tuple[tuple[Any, ...], ...], bool] = {}
    best_score: int | None = None

    for pairing in pairings:
        if best_score is not None and len(pairing) < best_score:
            break
        records, merged_indexes = _build_records(main, secondary, pairing)
        key = _signature(records)

        feasible = feasibility.get(key)
        if feasible is None:
            reason = _validate_limits(main, records)
            if reason is None:
                feasible, infeasible_reasons = solver.has_feasible(
                    _solve_input(main, records)
                )
                if not feasible:
                    reason = "合并后无法按原规则回放：" + "；".join(
                        infeasible_reasons
                    )
            else:
                feasible = False
            if reason is not None:
                if reason not in failures and len(failures) < 5:
                    failures.append(reason)
            feasibility[key] = feasible
        if not feasible:
            continue

        index_key = tuple(
            (main_slot.event_index, other.event_index)
            for main_slot, other in pairing
        )
        valid[index_key] = MergePlan(
            pair_count=len(pairing),
            pairing=pairing,
            records=records,
            merged_indexes=merged_indexes,
        )
        best_score = len(pairing)

    if not valid:
        reasons = failures or ["没有可用的合表方案"]
        raise MergeError(
            "no_valid_merge",
            "找不到符合原表单限制且能回放的合并方案。",
            reasons=reasons,
        )

    optimal = sorted(valid.values(), key=lambda plan: pairing_key(plan.pairing))
    assert best_score is not None
    if len(optimal) == 1:
        return optimal[0]

    pairings_payload = [
        {
            "main_event_indexes": [
                main_slot.event_index for main_slot, _ in plan.pairing
            ],
            "secondary_event_indexes": [
                other.event_index for _, other in plan.pairing
            ],
            # Nothing is saved on a tie, so no merged index exists yet.
            "pairs": _pair_detail(plan.pairing),
        }
        for plan in optimal
    ]
    raise MergeError(
        "ambiguous_pairing",
        f"最优配对不唯一：共有 {len(optimal)} 组合格方案都能配对 "
        f"{best_score} 笔，未另存新表。",
        extra={
            "optimal_pair_count": best_score,
            "pairings": pairings_payload,
        },
    )


def pair_payload(plan: MergePlan) -> list[dict[str, Any]]:
    return _pair_detail(plan.pairing, plan.merged_indexes)
