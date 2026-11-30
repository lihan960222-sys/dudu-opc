"""Manage a team and inspect its durable jobs."""
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field, ConfigDict
from sqlalchemy import select
from app.db.models import Agent, Team, TeamEvent, AgentJob, AgentJobEvent, Approval, Thread, Turn
from app.db.transactions import begin_write
from app.services.local_access_policy import require_local_access
from app.auth.middleware import principal_of
from app.routers.threads import get_runtime
from app.team import service, jobs, setup
from app.services.engine_registry import capabilities_of
from app.core.config import settings
from app.core import app_settings

router = APIRouter(prefix='/team', tags=['Team'], dependencies=[Depends(require_local_access)])


class LeadRequest(BaseModel):
    agent_id: int
    name: str = Field(default='My team', min_length=1, max_length=80)


class MemberRequest(BaseModel):
    agent_id: int


class MemberUpdate(BaseModel):
    delegation_enabled: bool


class TeamUpdate(BaseModel):
    name: str = Field(min_length=1, max_length=80)


class SetupPlanRevision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: int = Field(ge=1)
    plan: dict


class SetupDecision(BaseModel):
    model_config = ConfigDict(extra='forbid')
    version: int = Field(ge=1)


def error(exc):
    return HTTPException(status_code=404 if exc.code.endswith('not_found') else 409,
                         detail={'error_code': exc.code, 'message': str(exc)})


def _may_set_workspace(request: Request) -> bool:
    principal = principal_of(request.scope)
    return principal is None or principal.is_admin


def _plan_shares_workspace(plan: dict) -> bool:
    if not isinstance(plan, dict):
        return False
    return any(isinstance(operation, dict) and operation.get('op') == 'create' and (operation.get('share_workspace') is True or operation.get('workspace_path'))
               for operation in plan.get('operations', []))


@router.get('')
async def get_team(rt=Depends(get_runtime)):
    workstation = bool(rt.owner_id and rt.owner_id == settings.STEWARD_STRICT_OWNER)
    async with rt.session() as db:
        team = await service.team_for(db, rt.owner_id)
        if not team:
            return {'local_workstation': workstation, 'enabled': bool(app_settings.get('TEAM_ENABLED')), 'team': None, 'agents': [], 'limits': {'max_agents': settings.TEAM_MAX_AGENTS, 'max_depth': settings.TEAM_MAX_DEPTH}, 'lead_ready': {'ok': False, 'reason': 'Choose a team lead.'}}
        rows = list((await db.execute(select(Agent).where(Agent.owner_id == rt.owner_id, Agent.team_id == team.id, Agent.archived_at.is_(None)).order_by(Agent.id))).scalars())
        output = []
        for agent in rows:
            from app.schemas.agent import AgentResponse
            data = AgentResponse.model_validate(agent).model_dump()
            running = await db.scalar(select(Turn.id).join(Thread, Thread.id == Turn.thread_id).where(Thread.agent_id == agent.id, Turn.status == 'running').limit(1))
            waiting = await db.scalar(select(Approval.id).join(Thread, Thread.id == Approval.thread_id).where(Thread.agent_id == agent.id, Approval.status == 'pending').limit(1))
            data.update(is_lead=team.lead_agent_id == agent.id, state='waiting_on_you' if waiting else 'working' if running else 'idle', instructions_reviewed=agent.created_by_agent_id is None or agent.instructions_reviewed_at is not None)
            if workstation:
                from app.services.employee_runtime import BoundaryUnavailable, native_enabled, native_shell_enabled
                try:
                    data["project_terminal_native"] = native_shell_enabled(rt.owner_id, agent.id)
                    data["project_terminal_enabled"] = native_enabled(rt.owner_id, agent.id)
                except (BoundaryUnavailable, OSError):
                    data["project_terminal_native"] = None
                    data["project_terminal_enabled"] = None
            output.append(data)
        lead = next((a for a in rows if a.id == team.lead_agent_id), None)
        available = bool(lead and lead_engine_ok(rt, lead))
        return {'local_workstation': workstation, 'enabled': bool(app_settings.get('TEAM_ENABLED')), 'team': {'id': team.id, 'name': team.name, 'lead_agent_id': team.lead_agent_id}, 'agents': output,
                'limits': {'max_agents': settings.TEAM_MAX_AGENTS, 'max_depth': settings.TEAM_MAX_DEPTH, 'max_parallel': settings.TEAM_MAX_PARALLEL},
                'lead_ready': {'ok': available, 'reason': None if available else 'This lead needs an engine with team tools (Claude or Codex).'}}


def lead_engine_ok(rt, agent):
    adapter = rt.adapters.get(agent.provider) if agent else None
    return bool(adapter and capabilities_of(adapter).mcp)


@router.post('/lead')
async def lead(payload: LeadRequest, rt=Depends(get_runtime)):
    try:
        async with rt.session() as db:
            candidate = await db.get(Agent, payload.agent_id)
            if candidate is not None and not lead_engine_ok(rt, candidate):
                raise service.TeamError('lead_engine', 'A lead needs an engine with team tools (Claude or Codex).')
            await service.set_lead(db, rt.owner_id, payload.agent_id, payload.name)
    except service.TeamError as exc:
        raise error(exc) from None
    return await get_team(rt)


@router.delete('/lead')
async def clear_lead(agent_id: int = Query(...), rt=Depends(get_runtime)):
    async with rt.session() as db:
        await begin_write(db)
        team = await service.team_for(db, rt.owner_id, lock=True)
        if team is None or team.lead_agent_id != agent_id:
            raise HTTPException(409, detail={'error_code': 'changed_since', 'message': 'The lead changed. Refresh the team.'})
        former = await service.member(db,rt.owner_id,agent_id,team_id=team.id)
        former.can_staff_team = False
        team.lead_agent_id = None
        team.updated_at = service.now()
        service.audit(db, team, 'lead_removed', agent_id=agent_id)
        await db.commit()
    return await get_team(rt)


@router.patch('')
async def update_team(payload: TeamUpdate, rt=Depends(get_runtime)):
    async with rt.session() as db:
        await begin_write(db)
        team = await service.team_for(db, rt.owner_id, lock=True)
        if not team:
            raise HTTPException(404, 'Team not found')
        team.name = service.clean_line(payload.name, 80, 'Name')
        await db.commit()
    return await get_team(rt)


@router.post('/members')
async def add_member(payload: MemberRequest, rt=Depends(get_runtime)):
    try:
        async with rt.session() as db:
            await service.change_member(db, rt.owner_id, payload.agent_id)
    except service.TeamError as exc:
        raise error(exc) from None
    return await get_team(rt)


@router.patch('/members/{agent_id}')
async def patch_member(agent_id: int, payload: MemberUpdate, rt=Depends(get_runtime)):
    try:
        async with rt.session() as db:
            await service.change_member(db, rt.owner_id, agent_id, delegation_enabled=payload.delegation_enabled)
    except service.TeamError as exc:
        raise error(exc) from None
    return await get_team(rt)


@router.delete('/members/{agent_id}')
async def remove_member(agent_id: int, rt=Depends(get_runtime)):
    try:
        async with rt.session() as db:
            await service.change_member(db, rt.owner_id, agent_id, remove=True)
    except service.TeamError as exc:
        raise error(exc) from None
    return await get_team(rt)


@router.post('/agents/{agent_id}/undo-create')
async def undo_create(agent_id: int, rt=Depends(get_runtime)):
    try:
        async with rt.session() as db:
            return {'removed': await service.undo_create(db, rt.owner_id, agent_id)}
    except service.TeamError as exc:
        raise error(exc) from None


@router.get('/agents/{agent_id}/undo-state')
async def undo_state(agent_id: int, rt=Depends(get_runtime)):
    async with rt.session() as db:
        return {'available': await service.undo_available(db, rt.owner_id, agent_id)}


@router.get('/setup')
async def list_setup(limit: int = Query(20, ge=1, le=100), rt=Depends(get_runtime)):
    """Recent team setup plans and changes, newest first."""
    from app.db.models import TeamSetupRequest
    async with rt.session() as db:
        rows = list((await db.execute(select(TeamSetupRequest).where(TeamSetupRequest.owner_id == rt.owner_id).order_by(TeamSetupRequest.id.desc()).limit(limit))).scalars())
        return [{'request_id': r.request_id, 'kind': r.kind, 'state': r.state, 'results': (r.result or {}).get('results', []), 'thread_id': r.thread_id,
                 'version': setup.request_version(r) if r.state == 'pending' else None,
                 'plan': setup.public_plan(r.plan) if r.state == 'pending' else None,
                 'undo_available': (await setup.undo_status(db, r))['available'], 'created_at': r.created_at} for r in rows]


@router.get('/setup/{request_id}')
async def setup_receipt(request_id: str, rt=Depends(get_runtime)):
    async with rt.session() as db:
        row = await setup.existing(db, rt.owner_id, request_id)
        if row is None:
            raise HTTPException(404, 'Team change not found')
        status = await setup.undo_status(db, row)
        result = {**(row.result or {}), 'request_id': row.request_id, 'state': row.state,
                  'undo_available': status['available'], 'undo_reason': status['reason']}
        if row.state == 'pending':
            result.update(version=setup.request_version(row), plan=setup.public_plan(row.plan))
        return result


@router.patch('/setup/{request_id}')
async def revise_setup(request_id: str, payload: SetupPlanRevision, request: Request, rt=Depends(get_runtime)):
    if not _may_set_workspace(request) and _plan_shares_workspace(payload.plan):
        raise HTTPException(403, detail={'error_code': 'field_requires_admin', 'message': 'Sharing the lead’s workspace requires an admin.'})
    try:
        async with rt.session() as db:
            result = await setup.revise_pending(db, rt.owner_id, request_id, payload.version, payload.plan,
                                                check_engine=setup._checker(rt))
    except service.TeamError as exc:
        raise error(exc) from None
    rt.hub.notify(result['thread_id'])
    return {key: value for key, value in result.items() if key != 'thread_id'}


@router.post('/setup/{request_id}/approve')
async def approve_setup(request_id: str, payload: SetupDecision, request: Request, rt=Depends(get_runtime)):
    if not _may_set_workspace(request):
        async with rt.session() as db:
            pending = await setup.existing(db, rt.owner_id, request_id)
            if pending is not None and pending.state == 'pending' and _plan_shares_workspace(setup.public_plan(pending.plan)):
                raise HTTPException(403, detail={'error_code': 'field_requires_admin', 'message': 'Sharing the lead’s workspace requires an admin.'})
    try:
        async with rt.session() as db:
            result = await setup.decide_pending(db, rt.owner_id, request_id, payload.version, approve=True,
                                                check_engine=setup._checker(rt))
    except service.TeamError as exc:
        raise error(exc) from None
    rt.hub.notify(result['thread_id'])
    return {key: value for key, value in result.items() if key != 'thread_id'}


@router.post('/setup/{request_id}/decline')
async def decline_setup(request_id: str, payload: SetupDecision, rt=Depends(get_runtime)):
    try:
        async with rt.session() as db:
            result = await setup.decide_pending(db, rt.owner_id, request_id, payload.version, approve=False,
                                                check_engine=setup._checker(rt))
    except service.TeamError as exc:
        raise error(exc) from None
    rt.hub.notify(result['thread_id'])
    return {key: value for key, value in result.items() if key != 'thread_id'}


@router.post('/setup/{request_id}/undo')
async def undo_setup(request_id: str, rt=Depends(get_runtime)):
    try:
        async with rt.session() as db:
            return await setup.undo(db, rt.owner_id, request_id)
    except service.TeamError as exc:
        raise error(exc) from None


async def owned_job(rt, db, job_id):
    job = await db.get(AgentJob, job_id)
    if job is None or job.owner_id != rt.owner_id:
        raise HTTPException(404, 'Job not found')
    return job


class ProtocolUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    revision: int = Field(ge=1)
    priority: str | None = None
    dependencies: list[int] | None = Field(default=None,max_length=32)
    deliverables: list[str] | None = Field(default=None,max_length=32)
    acceptance_criteria: list[str] | None = Field(default=None,max_length=32)


def _is_owner(request):
    principal = principal_of(request.scope)
    return principal is None or (principal.is_admin and principal.kind != "device"
                                 and principal.role in (None,"owner"))


@router.patch('/tasks/{task_id}/protocol')
async def revise_protocol(task_id: int, payload: ProtocolUpdate, request: Request, rt=Depends(get_runtime)):
    from app.services.feature_tasks import update_protocol
    if not _is_owner(request):
        raise HTTPException(403, 'Only the workspace owner may revise task requirements.')
    async with rt.session() as db:
        try:
            return await update_protocol(db, rt.owner_id, task_id, payload.revision,
                                         payload.model_dump(exclude_none=True,exclude={'revision'}))
        except service.TeamError as exc:
            raise error(exc)
        except ValueError as exc:
            raise HTTPException(422, str(exc))


@router.get('/threads/{thread_id}/native-handoff')
async def native_handoff(thread_id: int, request: Request, rt=Depends(get_runtime)):
    from app.services.feature_tasks import thread_handoff
    if not _is_owner(request):
        raise HTTPException(403, 'Only the workspace owner may open the native session.')
    async with rt.session() as db:
        return await thread_handoff(db, rt.owner_id, thread_id)


@router.get('/tasks/{task_id}/protocol')
async def task_protocol(task_id: int, request: Request, rt=Depends(get_runtime)):
    from app.services.feature_tasks import protocol
    if not _is_owner(request):
        raise HTTPException(403, 'Only the workspace owner may read the task protocol.')
    async with rt.session() as db:
        record = await protocol(db, rt.owner_id, task_id, owner_handoff=True)
        if record is None:
            raise HTTPException(404, 'Project task not found')
        return record


@router.get('/jobs')
async def list_jobs(request: Request, root_id: int | None = None, thread_id: int | None = None, status: str | None = None, task_id: int | None = None,
                    limit: int = Query(100, ge=1, le=500), rt=Depends(get_runtime)):
    async with rt.session() as db:
        query = select(AgentJob).where(AgentJob.owner_id == rt.owner_id, AgentJob.kind != 'root')
        if not _is_owner(request):
            query = query.where(AgentJob.task_id.is_(None))
        if task_id is not None:
            query = query.where(AgentJob.task_id == task_id)
        if root_id is not None:
            query = query.where((AgentJob.root_id == root_id) | (AgentJob.id == root_id))
        if thread_id is not None:
            query = query.where(AgentJob.requester_thread_id == thread_id)
        if status:
            query = query.where(AgentJob.status == status)
        rows = list((await db.execute(query.order_by(AgentJob.id.desc()).limit(limit))).scalars())
        return [{**jobs.public(row), 'brief': row.brief[:400], 'result': None} for row in rows]


@router.get('/jobs/{job_id}')
async def job_detail(job_id: int, request: Request, rt=Depends(get_runtime)):
    async with rt.session() as db:
        job = await owned_job(rt, db, job_id)
        child_query = select(AgentJob).where(AgentJob.parent_id == job.id, AgentJob.owner_id == rt.owner_id)
        if not _is_owner(request):
            if job.task_id is not None:
                raise HTTPException(404, 'Job not found')
            child_query = child_query.where(AgentJob.task_id.is_(None))
        children = list(await db.scalars(child_query.order_by(AgentJob.id)))
        events = list((await db.execute(select(AgentJobEvent).where(AgentJobEvent.job_id == job_id).order_by(AgentJobEvent.id))).scalars())
        approvals = list((await db.execute(select(Approval).where(Approval.turn_id == job.assignee_turn_id, Approval.status == 'pending'))).scalars()) if job.assignee_turn_id else []
        from app.schemas.thread import ApprovalResponse
        usage = (await db.get(Turn, job.assignee_turn_id)).usage if job.assignee_turn_id else None
        return {**jobs.public(job), 'children': [jobs.public(c) for c in children],
                'events': [{'kind': e.kind, 'at': e.at, 'detail': e.detail} for e in events],
                'approvals': [ApprovalResponse.model_validate(a) for a in approvals], 'usage': usage}


@router.post('/jobs/{job_id}/cancel', status_code=202)
async def cancel_job(job_id: int, rt=Depends(get_runtime)):
    async with rt.session() as db:
        await owned_job(rt, db, job_id)
    await rt.team_jobs.cancel(job_id)
    return {'cancelled': True}


@router.get('/activity')
async def activity(limit: int = Query(100, ge=1, le=500), rt=Depends(get_runtime)):
    async with rt.session() as db:
        rows = list((await db.execute(select(TeamEvent).where(TeamEvent.owner_id == rt.owner_id).order_by(TeamEvent.id.desc()).limit(limit))).scalars())
        return [{'id': e.id, 'kind': e.kind, 'agent_id': e.agent_id, 'job_id': e.job_id, 'thread_id': e.thread_id, 'data': e.data, 'created_at': e.created_at} for e in rows]
