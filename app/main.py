"""FastAPI application: substitution-sheet verification API."""

from __future__ import annotations

from contextlib import asynccontextmanager
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, status
from fastapi.responses import JSONResponse

from . import service
from .merge import MergeError
from .schemas import (
    ConfirmationIn,
    MergeCreate,
    MergeDetailOut,
    MergeOut,
    MergeSourceOut,
    SubmissionCreate,
    SubmissionOut,
    SubmissionSummary,
    TiedPairingOut,
)
from .solver import InfeasibleError
from .store import DEFAULT_DB_PATH, Store


def create_app(db_path: str | None = None) -> FastAPI:
    path = db_path or DEFAULT_DB_PATH

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        store = Store(path)
        app.state.store = store
        try:
            yield
        finally:
            store.close()

    app = FastAPI(
        title="青训换人表核对 API",
        description=(
            "录入换人表与进球，核对某名球员是否踢够指定秒数。\n\n"
            "* 同一秒事件按提交顺序处理，时间以整秒计。\n"
            "* 每笔换人可填两对候选；求解器枚举所有可行记录。\n"
            "* 结论一致时直接判定；否则给出最少需核实片段，"
            "可用 `POST /submissions/{id}/confirmations` 补记后重算。\n"
            "* 无可行记录时拒绝提交，原有记录与结果保持不变。\n"
            "* 最多 12 名球员、16 次换人、8 笔双候选换人。\n"
            "* `POST /merges` 可将同一场的两份表合并：唯一最优配对另存新表，"
            "并列时列出各组最优配对在两份原表中的事件下标。"
        ),
        version="1.0.0",
        lifespan=lifespan,
    )

    def get_store(request: Request) -> Store:
        return request.app.state.store

    def to_submission_out(row: dict[str, Any]) -> SubmissionOut:
        return SubmissionOut(
            id=row["id"],
            created_at=row["created_at"],
            updated_at=row["updated_at"],
            revision=row["revision"],
            status=row["status"],
            total_seconds=row["total_seconds"],
            roster=row["roster"],
            starters=row["starters"],
            target_player=row["target_player"],
            required_seconds=row["required_seconds"],
            events=service.records_to_out(row["events"]),
            result=row["result"],
        )

    @app.exception_handler(InfeasibleError)
    async def infeasible_handler(_: Request, exc: InfeasibleError) -> JSONResponse:
        return JSONResponse(
            status_code=422,
            content={
                "detail": {
                    "code": "infeasible",
                    "message": "没有可行的换人记录，已拒绝本次提交。",
                    "reasons": exc.reasons,
                }
            },
        )

    @app.exception_handler(MergeError)
    async def merge_handler(_: Request, exc: MergeError) -> JSONResponse:
        detail: dict[str, Any] = {"code": exc.code, "message": exc.message}
        if exc.reasons:
            detail["reasons"] = exc.reasons
        if exc.code == "ambiguous_pairing":
            pairings = [
                TiedPairingOut(**item).model_dump() for item in exc.extra["pairings"]
            ]
            detail["optimal_pair_count"] = exc.extra["optimal_pair_count"]
            detail["pairings"] = pairings
        code = 404 if exc.code == "not_found" else 422
        return JSONResponse(status_code=code, content={"detail": detail})

    @app.get("/health", tags=["运维"], summary="健康检查")
    def health(store: Store = Depends(get_store)) -> dict[str, str]:
        store.list_submissions()
        return {"status": "ok"}

    @app.post(
        "/submissions",
        response_model=SubmissionOut,
        status_code=status.HTTP_201_CREATED,
        tags=["核对"],
        summary="提交换人表并核对",
    )
    def create_submission(
        payload: SubmissionCreate, store: Store = Depends(get_store)
    ) -> SubmissionOut:
        result_status, result, records = service.result_from_create(payload)
        submission_id = store.insert_submission(
            roster=payload.roster,
            starters=payload.starters,
            total_seconds=payload.total_seconds,
            target_player=payload.target_player,
            required_seconds=payload.required_seconds,
            events=records,
            status=result_status,
            result=result,
        )
        row = store.get_submission(submission_id)
        assert row is not None
        return to_submission_out(row)

    @app.get(
        "/submissions",
        response_model=list[SubmissionSummary],
        tags=["核对"],
        summary="列出提交记录",
    )
    def list_submissions(store: Store = Depends(get_store)) -> list[SubmissionSummary]:
        return [SubmissionSummary(**item) for item in store.list_submissions()]

    @app.get(
        "/submissions/{submission_id}",
        response_model=SubmissionOut,
        tags=["核对"],
        summary="查看提交记录与核对结果",
    )
    def get_submission(
        submission_id: str, store: Store = Depends(get_store)
    ) -> SubmissionOut:
        row = store.get_submission(submission_id)
        if row is None:
            raise HTTPException(status_code=404, detail="提交记录不存在")
        return to_submission_out(row)

    @app.post(
        "/submissions/{submission_id}/confirmations",
        response_model=SubmissionOut,
        tags=["核对"],
        summary="补记某笔换人的确定选项并重算",
    )
    def add_confirmation(
        submission_id: str,
        payload: ConfirmationIn,
        store: Store = Depends(get_store),
    ) -> SubmissionOut:
        def solve(row: dict[str, Any], records: list[dict[str, Any]]):
            analysis, result = service.solve_records(
                roster=row["roster"],
                starters=row["starters"],
                total_seconds=row["total_seconds"],
                target_player=row["target_player"],
                required_seconds=row["required_seconds"],
                records=records,
            )
            return analysis.status, result

        # Validation, solving and persistence happen under the store lock, so
        # an impossible confirmation leaves the stored row untouched and two
        # concurrent confirmations cannot overwrite each other.
        outcome, value = store.prepare_confirmation(
            submission_id, payload.event_index, payload.option, solve
        )
        if outcome != "updated":
            code, message = value
            raise HTTPException(status_code=code, detail=message)
        return to_submission_out(value)

    @app.post(
        "/merges",
        response_model=MergeOut,
        status_code=status.HTTP_201_CREATED,
        tags=["合表"],
        summary="合并同一场比赛的两份换人表",
        description=(
            "由教练指定已保存的主表与副表。两表的名单、首发和比赛总秒数须一致，"
            "每表最多 6 笔换人。时刻相差不超过 3 秒且有共同候选的换人才可配对，"
            "每笔只能配一次，配对不得在两表各自的回放顺序中交叉。\n\n"
            "唯一的最优配对会另存为可查询、可补记的新表并返回编号；"
            "最优配对并列时返回 422 并列出各组方案在两份原表中的事件下标；"
            "无解时返回 422 并说明原因。两份原表保持不变。"
        ),
    )
    def create_merge(
        payload: MergeCreate, store: Store = Depends(get_store)
    ) -> MergeOut:
        new_id, row = service.merge_sheets(
            store, payload.main_submission_id, payload.secondary_submission_id
        )
        submission = store.get_submission(new_id)
        assert submission is not None
        return MergeOut(
            id=new_id,
            main_submission_id=row["main_submission_id"],
            secondary_submission_id=row["secondary_submission_id"],
            pair_count=row["pair_count"],
            pairs=row["pairs"],
            created_at=row["created_at"],
            submission=to_submission_out(submission),
        )

    @app.get(
        "/merges/{merge_id}",
        response_model=MergeDetailOut,
        tags=["合表"],
        summary="查看合并记录及两份原表",
    )
    def get_merge(merge_id: str, store: Store = Depends(get_store)) -> MergeDetailOut:
        row = store.get_merge(merge_id)
        submission = store.get_submission(merge_id) if row is not None else None
        if row is None or submission is None:
            raise HTTPException(status_code=404, detail="合并记录不存在")
        main = store.get_submission(row["main_submission_id"])
        secondary = store.get_submission(row["secondary_submission_id"])
        if main is None or secondary is None:
            raise HTTPException(status_code=404, detail="合并记录的原表不存在")

        def source(item: dict[str, Any]) -> MergeSourceOut:
            return MergeSourceOut(
                id=item["id"],
                total_seconds=item["total_seconds"],
                roster=item["roster"],
                starters=item["starters"],
                target_player=item["target_player"],
                required_seconds=item["required_seconds"],
                events=service.records_to_out(item["events"]),
            )

        return MergeDetailOut(
            id=merge_id,
            main_submission_id=row["main_submission_id"],
            secondary_submission_id=row["secondary_submission_id"],
            pair_count=row["pair_count"],
            pairs=row["pairs"],
            created_at=row["created_at"],
            submission=to_submission_out(submission),
            main=source(main),
            secondary=source(secondary),
        )

    return app


app = create_app()
