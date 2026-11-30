"""Recorded policy decisions for team tools; execution rechecks membership."""
from dataclasses import dataclass


# Origins that no person is watching: they may not create agents or rooms.
UNATTENDED = ('outside', 'webhook', 'routine', 'harness', 'restricted')
FEISHU_READ_TOOLS = frozenset({"feishu_list_sources", "feishu_read_inbox", "feishu_read_history",
                              "feishu_read_message", "feishu_read_document"})
# Least to most trusted-away; a room turn takes the strictest origin it read.
_RANK = ('person', 'restricted', 'harness', 'routine', 'webhook', 'outside')


def strictest(origins):
    known = [o for o in origins if o in _RANK]
    return max(known, key=_RANK.index) if known else 'person'


@dataclass(frozen=True)
class TurnTeam:
    team_id: int
    agent_id: int
    is_lead: bool
    lead_auto: bool
    origin: str = 'person'
    depth: int = 0
    delegation_enabled: bool = True
    configuration_allowed: bool = True
    setup_allowed: bool = False
    strict_hierarchy: bool = False
    feature_consult: bool = False
    feishu_tools: tuple[str, ...] = ()
    scheduled_knowledge: bool = False


def automatic(tool, mode, team, arguments):
    if not tool.startswith('mcp__team__'):
        return None
    if team is None:
        return 'denied', 'no_team'
    name = tool.removeprefix('mcp__team__')
    if getattr(team, "scheduled_knowledge", False):
        if team.origin == "routine" and name in team.feishu_tools and not team.is_lead:
            return "allowed", "bound_weekly_knowledge"
        return "denied", "weekly_tool_not_granted"
    if name in ("read_task_reference", "download_task_reference", "deliver_project_file"):
        if not team.feature_consult or not team.strict_hierarchy or team.is_lead or team.origin != "person":
            return "denied", "outside_employee_resources"
        if name == "read_task_reference":
            return "allowed", "owner_reference"
        if mode == "plan":
            return "denied", "readonly_employee_resources"
        if name == "download_task_reference":
            return "allowed", "owner_reference_to_task"
        return None  # Review the exact artifact, destination and optional replacement digest.
    if name in ("list_peer_files", "read_peer_text"):
        if team.feature_consult and team.strict_hierarchy and not team.is_lead and team.origin == "person":
            return "allowed", "read_only_peer_workspace"
        return "denied", "outside_peer_workspace"
    if name in ('run_project_command','list_project_files','read_project_text','replace_project_text'):
        if not team.feature_consult or not team.strict_hierarchy or team.is_lead or team.origin!='person':
            return 'denied','outside_project_command'
        if name in ('list_project_files','read_project_text'):
            return 'allowed','read_only_employee_project'
        if mode != 'ask' and not (mode == 'accept_edits' and name == 'run_project_command'):
            return 'denied','outside_project_command'
        return None  # Each complete command needs a one-use review, including repeated tests.
    if name == "employee_capabilities":
        return "allowed","own_capabilities"
    if name == "use_project_release":
        if team.feature_consult and team.strict_hierarchy and not team.is_lead and team.origin == "person" and mode != "plan":
            return "allowed", "project_release"
        return "denied", "outside_project_release"
    if name == "publish_shared_release":
        if team.is_lead and team.strict_hierarchy and team.configuration_allowed and team.origin == "person" and mode != "plan":
            return "allowed", "trusted_release"
        return "denied", "outside_shared_library"
    if name == "enable_local_skill":
        template = arguments.get("template_id")
        if template in ("employee", "project", "shared") or isinstance(template, str) and template.startswith("shared@"):
            return "allowed", "read_enabled_skill"
        if mode=="plan" or team.origin!="person":
            return "denied","outside_skill_scope"
        return "allowed","vetted_local_skill"
    if name.startswith('feishu_'):
        if name in team.feishu_tools and not team.is_lead and (mode != 'plan' or name in FEISHU_READ_TOOLS):
            return 'allowed', 'owner_feishu_assignment'
        return 'denied', 'outside_feishu_assignment'
    if name == 'propose_direct_report':
        if team.feature_consult and team.strict_hierarchy and team.delegation_enabled and mode != 'plan' and team.origin == 'person':
            return 'allowed','staff_proposal'
        return 'denied','outside_staff_scope'
    if name == 'review_direct_report':
        if team.is_lead and team.strict_hierarchy and team.delegation_enabled and mode != 'plan' and team.origin == 'person':
            return 'allowed','staff_review'
        return 'denied','outside_staff_scope'
    if team.feature_consult:
        if name == 'answer_job_question' and team.delegation_enabled and mode != 'plan':
            return 'allowed', 'direct_report_clarification'
        if name == 'delegate' and team.delegation_enabled and mode != 'plan' and arguments.get('mode','work') == 'work':
            return 'allowed', 'direct_report_assignment'
        if team.delegation_enabled and (name == 'list_agents' or
                (name == 'ask_agent' and arguments.get('mode') == 'consult')):
            return 'allowed', 'project_consult'
        return 'denied', 'outside_consult_scope'
    if team.strict_hierarchy and not team.is_lead and name in ('ask_agent', 'delegate', 'say_in_room'):
        return 'denied', 'steward_only'
    if name == 'manage_job':
        if team.strict_hierarchy and team.is_lead and team.origin == 'person' and team.delegation_enabled and mode != 'plan':
            return 'allowed', 'owner_task_management'
        return 'denied', 'outside_task_management'
    if name in ('review_employee_write', 'review_employee_action'):
        if team.strict_hierarchy and team.is_lead and team.delegation_enabled and team.origin == 'person' and mode != 'plan':
            return 'allowed', 'steward_review'
        return 'denied', 'outside_review_scope'
    if name == 'answer_job_question':
        if not team.is_lead or not team.delegation_enabled:
            return 'denied', 'lead_only'
        if mode == 'plan' or team.origin in ('outside', 'webhook', 'routine'):
            return 'denied', 'outside_scope'
        return 'allowed', 'team_clarification'
    if name == 'refresh_today':
        if not team.is_lead:
            return 'denied', 'lead_only'
        if team.origin != 'person':
            return 'denied', 'outside_origin'
        return 'allowed', 'team_read'
    if (not team.configuration_allowed and name in ('create_agent', 'create_room', 'propose_team_setup', 'propose_bot_deletion',
                                                    'propose_profile', 'propose_model', 'create_routine', 'manage_routine', 'skill_manage', 'close_thread')
            and not (team.setup_allowed and name in ('create_agent', 'propose_team_setup'))):
        return 'denied', 'admin_scope_required'
    if name in ('list_agents', 'list_rooms', 'list_team_setup', 'suggest_workers', 'list_threads', 'job_status', 'list_management_capabilities', 'list_routines', 'preview_schedule', 'skills_list', 'routine_report_outcome'):
        return 'allowed', 'team_read'
    if name in ('ask_agent', 'delegate'):
        if not team.delegation_enabled:
            return 'denied', 'delegation_disabled'
        if arguments.get('mode') == 'consult':
            return 'allowed', 'team_consult'
        if mode == 'plan':
            return 'denied', 'plan_mode'
        if team.origin in ('outside', 'webhook'):
            return None
    elif name in ('propose_profile', 'propose_model', 'create_routine', 'manage_routine', 'skill_manage'):
        if mode == 'plan' or team.origin in UNATTENDED:
            return 'denied', 'configuration_forbidden'
        return None  # Configuration outside the setup plan needs a person decision.
    elif name in ('create_agent', 'create_room', 'propose_team_setup', 'propose_bot_deletion', 'close_thread'):
        if mode == 'plan':
            return 'denied', 'plan_mode'
        if team.origin in UNATTENDED:
            return 'denied', 'outside_origin'
        if not team.is_lead and name != 'close_thread':
            return 'denied', 'lead_only'
        if name in ('create_agent', 'propose_team_setup'):
            # These calls only prepare a pending plan; the person applies it from
            # the versioned review card after the server rechecks current state.
            return 'allowed', 'team_setup_proposal'
        if name == 'propose_bot_deletion':
            return None  # Removing an agent is always the person's card, never automatic.
        if name == 'close_thread':
            return 'allowed', 'team_housekeeping'
    elif name == 'retry_thread':
        # Resumes work the person already started; allowed to the lead even in an
        # unattended notices turn, where no one could answer a card.
        if mode == 'plan':
            return 'denied', 'plan_mode'
        if team.origin in ('outside', 'webhook', 'routine'):
            return 'denied', 'outside_origin'
        if not team.is_lead:
            return 'denied', 'lead_only'
        return 'allowed', 'team_retry'
    elif name == 'raise_escalation':
        return 'allowed', 'team_escalation'  # a lead's own flag goes to the person
    elif name == 'say_in_room':
        return 'allowed', 'team_room_post'
    else:
        return 'denied', 'unknown_team_tool'
    if team.is_lead and team.lead_auto:
        return 'allowed', 'team_policy'
    return None
