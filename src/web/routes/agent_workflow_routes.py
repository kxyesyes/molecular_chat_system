from __future__ import annotations

from typing import Any, Callable

from fastapi import FastAPI, Request

from src.agent.supervisor import SupervisorAgent
from src.task_runtime import get_task_manager
from src.web.api_response import api_error, api_success


def setup_agent_workflow_routes(
    app: FastAPI,
    supervisor_factory: Callable[[], SupervisorAgent] | None = None,
    model_request_gate=None,
    *,
    application=None,
) -> None:
    """A worker factory supplies execution only. Every HTTP request needs a model host."""

    @app.post("/api/agent/workflows/plan")
    async def plan_workflow(request: Request):
        return await prepare(request, "plan")

    @app.post("/api/agent/workflows/run")
    async def run_workflow(request: Request):
        return await prepare(request, "run")

    async def prepare(request, endpoint):
        session_id = request.scope.get("agent_session_id")
        if endpoint == "run" and (not isinstance(session_id, str) or not session_id):
            return api_error("SESSION_UNAVAILABLE", "Session service unavailable", status_code=503)
        payload = await request.json()
        query = payload.get("query") if isinstance(payload, dict) else None
        if not isinstance(query, str) or not query.strip():
            return api_error("QUERY_REQUIRED", "请输入任务目标", status_code=422)
        if payload.get("enable_tools", True) is not True:
            return api_error("TOOLS_DISABLED", "本次请求未启用工具，未提交任务。", status_code=422)
        metadata = payload.get("metadata", {})
        if not isinstance(metadata, dict):
            return api_error("INVALID_METADATA", "metadata must be an object", status_code=422)
        metadata = {key: value for key, value in metadata.items()
                    if key not in {"session_id", "user_id", "owner_session_id", "reviewed_plan", "approved_plan"}}
        skill_name = payload.get("skill_name")
        if application is None:
            return api_error("MODEL_UNAVAILABLE", "缺少工作流复核服务，未提交任务。", status_code=503)
        from src.web.workflow_scope import review_workflow, WorkflowReviewError

        supervisor = application._create_supervisor_agent()
        try:
            plan = await review_workflow(application, supervisor, endpoint, query, skill_name, metadata)
        except WorkflowReviewError as exc:
            return api_error(exc.code, exc.message, status_code=exc.status)
        skill_name = plan.workflow_name
        if endpoint == "plan":
            result = supervisor.plan(query=query, skill_name=skill_name, metadata=metadata, reviewed_plan=plan)
            return api_success(result, message="工作流计划已生成")

        def handler(task_payload: dict[str, Any]) -> dict[str, Any]:
            # Authority lives in this request's closure. Persisted client data
            # can never inject a plan, change its inputs or authorize a new step.
            # Initialize an injected worker under task ownership so an accepted
            # task remains cancellable while that worker starts.
            worker = supervisor if supervisor_factory is None else supervisor_factory()
            return worker.run(query=query, skill_name=skill_name, metadata=metadata,
                              session_id=session_id, reviewed_plan=plan)

        submission = dict(
            task_type="agent_workflow",
            payload={"query": query, "skill_name": skill_name, "metadata": metadata},
            handler=handler,
            owner_session_id=session_id,
        )
        manager = get_task_manager()
        if model_request_gate is None:
            record = manager.submit(**submission)
        else:
            record = await model_request_gate.submit_background(manager, **submission)
        return api_success(record.to_public_dict(), message="Agent 工作流任务已提交")
