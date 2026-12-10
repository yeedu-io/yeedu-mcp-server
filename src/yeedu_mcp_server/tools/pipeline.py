"""Pipeline orchestration tools for the Yeedu MCP Server.

Pipelines arrived in 2.11.0. A pipeline is a DAG of tasks -- notebooks, Spark
jobs, SQL, conditions, switches, for-each fan-out, sleeps and nested
pipelines -- scheduled by Airflow behind the platform's own API.

Three things about that backing make the tools here shaped the way they are:

* **Identifiers multiply.** `pipeline_id` is the definition; `dag_id` is the
  composite string ``"<workspace_id>_<pipeline_id>"`` the scheduler knows it
  by; `dag_run_id` is one execution, a string like
  ``"manual__2026-02-27T14:33:52.124746+00:00"``, not a number; `task_id` is a
  task's key within the DAG. None is interchangeable with a job's `job_id` or
  `run_id`, and the pipeline run endpoints take the string, so an agent that
  substitutes an integer run id gets a 404 that looks like a missing pipeline.

* **Some responses are the scheduler's own objects**, carrying the worker's
  hostname, pid and unix user. `SYSTEM_PROMPT` forbids returning
  infrastructure detail, so task instances are requested with ``view=grid``,
  which the API documents as leaving out exactly those scheduler-internal
  fields, and anything that slips through is dropped on the way out.

* **The scheduler can be down while the API is up.** A listing then answers
  200 with ``airflow_unavailable: true`` and no schedule detail at all, which
  reads as "every pipeline is unscheduled" unless it is called out.
"""
import json
import re
from typing import Any, Dict, List, Optional

from pydantic import Field

from yeedu_mcp_server.client import YeeduClient
from yeedu_mcp_server.mcp_server import mcp
from yeedu_mcp_server.utils.confirm import confirmation_required, confirmed
from yeedu_mcp_server.utils.formatting import serialize_table
from yeedu_mcp_server.utils.listing import is_empty_listing
from yeedu_mcp_server.utils.params import opt
from yeedu_mcp_server.utils.redact import scrub_log_secrets

# ---------------------------------------------------------------------------
# Shape facts
# ---------------------------------------------------------------------------

#: The task-type keys a task object may carry. Exactly one is allowed: the
#: platform derives the task's type from which one is present, so a task with
#: two is ambiguous and a task with none has nothing to run.
_TASK_TYPES = (
    "notebook_task", "spark_scala_task", "spark_jar_task", "spark_python_task",
    "sql_task", "run_job_task", "condition_task", "switch_case_task",
    "for_each_task", "sleep_task",
)

#: Task types that decide what runs rather than running Spark themselves. The
#: fallback cluster list is rejected on these, because there is no Spark
#: submission to retry elsewhere.
_CONTROL_FLOW_TASKS = (
    "condition_task", "switch_case_task", "for_each_task", "sleep_task",
    "run_job_task",
)

#: Accepted values of a task's `run_if`, which is how the write side spells
#: the condition. A read spells the same thing `task_run_condition.name`.
_RUN_IF = (
    "All Succeeded", "At Least One Succeeded", "None Failed", "All Done",
    "At Least One Failed", "All Failed",
)

#: Every field EditPipeline declares required. The endpoint REPLACES the
#: pipeline rather than patching it, so a body missing `tasks` does not leave
#: the tasks alone -- it deletes all of them.
_EDIT_REQUIRED = (
    "name", "tasks", "tags", "params", "max_active_runs", "is_paused",
    "schedule_cron", "email_notifications",
)

#: Fields carried by the scheduler's raw objects that must not be returned.
#: `view=grid` already omits them; this is the belt to that braces, since the
#: parameter has a `full` mode and a future caller may reach for it.
_SCHEDULER_INTERNALS = frozenset({
    "hostname", "unixname", "pid", "executor", "executor_config",
    "queued_by_job_id", "pool", "pool_slots", "queue", "external_executor_id",
    "dag_version", "scheduler_delay", "triggerer_job", "trigger",
    # Observed on a live 2.11 get_pipeline_run. These describe how the
    # scheduler ran the task, not what the task did: the Airflow operator
    # class, its queueing bookkeeping, and the code bundle it came from.
    "operator", "priority_weight", "queued_when", "scheduled_when",
    "rendered_fields", "rendered_map_index", "dag_versions",
    "bundle_version", "bundle_name", "bundle_url",
    "data_interval_start", "data_interval_end", "last_scheduling_decision",
    "max_tries", "task_display_name", "run_after",
})

# A run of a large pipeline has one task instance per task, and pipelines of a
# thousand tasks exist. Dumping them all is what the task-instance listing is
# for, so the run report names only the tasks that did not succeed, capped.
_RUN_TASK_CAP = 15

# A task that has not started yet reports no state at all, which must not read
# as "unknown" (sounds broken) or as "did not succeed" (it has not been given
# the chance). Only these states mean the task is finished and went wrong.
_TASK_FAILED = frozenset({"failed", "upstream_failed", "removed"})
_TASK_FINISHED = _TASK_FAILED | {"success", "skipped"}

# Values a caller may use to clear a schedule. "null" is listed for callers
# that reach the tool directly, but an MCP client parses it to a JSON null
# first, so it cannot be relied on over the wire.
_CLEAR = frozenset({"null", "none", "clear", ""})

# "create" + "ing" is "createing". Spell the verbs out instead.
_VERB = {
    "create": "creating", "edit": "editing", "delete": "deleting",
    "get": "reading", "list": "listing",
}

_RUN_FIELDS = (
    ("pipeline_id", "Pipeline ID"),
    ("workspace_id", "Workspace ID"),
    ("dag_run_id", "Run ID (dag_run_id)"),
    ("dag_id", "Scheduler DAG ID"),
    ("run_type", "Run type"),
    ("state", "State"),
    ("triggered_by", "Triggered by"),
    ("logical_date", "Logical date"),
    ("queued_at", "Queued at"),
    ("start_date", "Started"),
    ("end_date", "Ended"),
)

_PIPELINE_LOOKUPS = {
    "task_types": ("/api/v1/lookup_pipeline_task_type", "pipeline task type"),
    "notification_event_types": (
        "/api/v1/lookup_notification_event_type", "notification event type"),
    "task_run_conditions": (
        "/api/v1/lookup_task_run_condition", "task run condition"),
}


def _scrub(value):
    """Drop scheduler-internal fields from a response, at any depth."""
    if isinstance(value, dict):
        return {k: _scrub(v) for k, v in value.items()
                if k not in _SCHEDULER_INTERNALS}
    if isinstance(value, list):
        return [_scrub(v) for v in value]
    return value


# Confirmed against a live 2.11 platform: a condition task comparing
# "{{ params.<name> }}" is rejected with
#   Task '<key>' has an invalid reference: 'params.<name>'
# so a condition cannot branch on a pipeline parameter. Only params is matched
# here, because that is the reference the platform was observed to refuse;
# anything else is left for its own validator to judge.
_CONDITION_REF = re.compile(r"\{\{\s*(params\.[A-Za-z0-9_]*)", re.I)


def _bad_condition_ref(task: dict) -> Optional[str]:
    """The first unusable reference in a task's condition, if any."""
    condition = task.get("condition_task")
    if not isinstance(condition, dict):
        return None
    for field in ("left", "right"):
        value = condition.get(field)
        if isinstance(value, str):
            found = _CONDITION_REF.search(value)
            if found:
                return found.group(1)
    return None


def _still_being_set_up(error) -> bool:
    """Is this the scheduler's registration window rather than a real 404?

    Creating a pipeline succeeds before its DAG has been parsed, and a trigger
    in that window answers 404 with "still being set up". Read as an ordinary
    not-found it sends the caller hunting for a missing pipeline or recreating
    one that already exists.
    """
    text = str(error).lower()
    return "still being set up" in text or "still being setup" in text


def _task_job_run(instance: dict):
    """The ordinary job run a task started, wherever the run reports it."""
    direct = instance.get("job_run_id")
    if direct:
        return direct
    for key in ("spark_job_run_info", "pipeline_run_info"):
        nested = instance.get(key)
        if isinstance(nested, dict):
            found = nested.get("job_run_id") or nested.get("run_id")
            if found:
                return found
    return None


def _run_report(data) -> str:
    """Render one pipeline run without growing with the pipeline's size.

    The raw response carries every task instance plus a full snapshot of the
    definition, so a thousand-task pipeline answers with a payload no agent
    can read. The states are tallied, the tasks that did not succeed are named
    up to a cap, and per-task detail is left to list_pipeline_task_instances,
    which is the tool for it and is already tabular.
    """
    if not isinstance(data, dict):
        return _as_json(_scrub(data))

    lines = [f"{label}: {data.get(key, 'N/A')}" for key, label in _RUN_FIELDS]

    conf = data.get("conf")
    if conf:
        lines.append(f"Run config: {conf}")
    if data.get("note"):
        lines.append(f"Note: {data['note']}")

    instances = data.get("task_instances")
    instances = instances if isinstance(instances, list) else []
    if instances:
        tally: dict = {}
        for i in instances:
            if isinstance(i, dict):
                state = i.get("state") or "pending"
                tally[state] = tally.get(state, 0) + 1
        summary = ", ".join(f"{n} {state}"
                            for state, n in sorted(tally.items()))
        lines.append(f"Tasks: {len(instances)} ({summary})")

        unfinished = [i for i in instances if isinstance(i, dict)
                      and (i.get("state") or "") not in _TASK_FINISHED]
        if unfinished:
            lines.append(
                f"Still to finish: {len(unfinished)} task(s) — this run is "
                "not over, so a task with no state has not started rather "
                "than failed."
            )

        unhappy = [i for i in instances if isinstance(i, dict)
                   and (i.get("state") or "") in _TASK_FAILED]
        if unhappy:
            lines.append("")
            lines.append(f"Tasks that failed ({len(unhappy)}):")
            for i in unhappy[:_RUN_TASK_CAP]:
                bits = [f"  {i.get('task_id', 'N/A')}",
                        f"state={i.get('state', 'N/A')}",
                        f"try={i.get('try_number', 'N/A')}"]
                index = i.get("map_index", -1)
                if index not in (-1, None):
                    bits.append(f"iteration={index}")
                if i.get("duration") is not None:
                    bits.append(f"duration={i['duration']}s")
                if i.get("branch_outcome"):
                    bits.append(f"branch={i['branch_outcome']}")
                job_run = _task_job_run(i)
                if job_run:
                    bits.append(f"job_run_id={job_run}")
                lines.append(" ".join(bits))
            if len(unhappy) > _RUN_TASK_CAP:
                lines.append(
                    f"  ... and {len(unhappy) - _RUN_TASK_CAP} more — see "
                    "list_pipeline_task_instances for the full list"
                )

    definition = data.get("definition")
    if isinstance(definition, dict):
        tasks = definition.get("tasks")
        count = len(tasks) if isinstance(tasks, list) else "N/A"
        lines.append("")
        source = definition.get("source") or "N/A"
        label = source if source.endswith("snapshot") else f"{source} snapshot"
        lines.append(
            f"Definition: {label} taken "
            f"{definition.get('effective_from', 'N/A')}, {count} task(s). "
            "A run keeps the definition as it was when it started, so editing "
            "the pipeline does not change what a past run did. Read the "
            "current definition with manage_pipeline(action='get')."
        )

    lines.append("")
    lines.append(
        "Per-task detail: list_pipeline_task_instances"
        f"(workspace_id={data.get('workspace_id')}, "
        f"pipeline_id={data.get('pipeline_id')}) — the platform takes "
        "dag_run_id and task_id only together, so narrowing to this one run "
        "means naming a task too. A task's own log: get_pipeline_task_logs. A "
        "task that started a job run has a second log worth reading, "
        "get_job_run_logs on its job_run_id."
    )
    return "\n".join(lines)


def _as_json(data) -> str:
    return json.dumps(_scrub(data), indent=2, default=str)


def _problems(payload) -> Optional[str]:
    """Render every validation problem a create or edit reported.

    Pipeline create and update are the only endpoints that answer with a
    `validation_errors` object: every problem found, grouped by category,
    while `error_code`/`error_message` describe only the FIRST one. Reporting
    the message alone means an agent fixes one problem per round trip and
    cannot see that six others are waiting.
    """
    if not isinstance(payload, dict):
        return None
    grouped = payload.get("validation_errors")
    message = payload.get("error_message")
    if not isinstance(grouped, dict) or not grouped:
        return f"Error: {message}" if message else None

    lines = [f"Error: {message or 'the pipeline definition was rejected'}", ""]
    total = 0
    # The API documents the order as pipeline, task, job, cluster; preserve it
    # where present rather than sorting, since it goes outermost-in.
    for category in ("pipeline", "task", "job", "cluster"):
        items = grouped.get(category)
        if not items:
            continue
        lines.append(f"{category}:")
        for item in items:
            if not isinstance(item, dict):
                lines.append(f"  - {item}")
                total += 1
                continue
            where = item.get("task_key")
            text = item.get("message") or item.get("error_message") or ""
            lines.append(f"  - {f'[{where}] ' if where else ''}{text}".rstrip())
            total += 1
    for category, items in grouped.items():
        if category in ("pipeline", "task", "job", "cluster") or not items:
            continue
        lines.append(f"{category}:")
        for item in items:
            text = (item.get("message") if isinstance(item, dict) else None) or str(item)
            lines.append(f"  - {text}")
            total += 1

    lines.append("")
    lines.append(
        f"HINT: all {total} problem(s) are listed above — fix them together. "
        "Only the first is repeated in error_message, so resubmitting after "
        "fixing one will fail again on the next."
    )
    return "\n".join(lines)


def _check_tasks(tasks) -> Optional[str]:
    """Validate the task list far enough to give a useful refusal.

    Deliberately shallow: the platform's own validator reports every problem
    at once through `validation_errors`, which is better than anything
    reimplemented here. These are only the rules whose API error does not name
    the task it came from.
    """
    if not isinstance(tasks, list):
        return (
            "Error: tasks must be a list of task objects. HINT: each task "
            "needs task_key and exactly one task-type key, e.g. "
            "{'task_key': 'load', 'notebook_task': {'job_id': 1001}}."
        )

    seen = set()
    for position, task in enumerate(tasks):
        where = f"tasks[{position}]"
        if not isinstance(task, dict):
            return f"Error: {where} is not a task object."

        key = task.get("task_key")
        if not key:
            return (
                f"Error: {where} has no task_key. HINT: every task needs a "
                "unique task_key — it is how depends_on and task values refer "
                "to it."
            )
        if key in seen:
            return (
                f"Error: task_key {key!r} is used more than once. HINT: keys "
                "must be unique within a pipeline; depends_on resolves by key, "
                "so a duplicate makes the dependency ambiguous."
            )
        seen.add(key)

        bad_ref = _bad_condition_ref(task)
        if bad_ref:
            return (
                f"Error: task {key!r} refers to {bad_ref!r} in its condition. "
                "HINT: a condition expression cannot read pipeline params — "
                "the platform rejects it with \"invalid reference\". A "
                "condition can only compare values the scheduler resolves "
                "itself, so it cannot branch on a parameter or on a value an "
                "earlier task computed. Put the check in a task that can "
                "fail instead: a notebook that raises on a bad result fails "
                "its own task, and every task downstream of it is skipped "
                "under run_if 'All Succeeded', which is the same gate with a "
                "readable log."
            )

        present = [t for t in _TASK_TYPES if task.get(t) is not None]
        if not present:
            return (
                f"Error: task {key!r} has no task type. HINT: give exactly one "
                f"of {', '.join(_TASK_TYPES)} — "
                "list_pipeline_lookups(kind='task_types') describes them."
            )
        if len(present) > 1:
            return (
                f"Error: task {key!r} has {len(present)} task types "
                f"({', '.join(present)}). HINT: the platform reads the task's "
                "type from which key is present, so give exactly one."
            )

        run_if = task.get("run_if")
        if run_if is not None and run_if not in _RUN_IF:
            return (
                f"Error: task {key!r} has run_if {run_if!r}, which is not one "
                f"of {', '.join(_RUN_IF)}. HINT: "
                "list_pipeline_lookups(kind='task_run_conditions') lists them "
                "with descriptions."
            )

        fallbacks = task.get("cluster_ids")
        if fallbacks:
            if present[0] in _CONTROL_FLOW_TASKS:
                return (
                    f"Error: task {key!r} is a {present[0]} and cannot take "
                    "cluster_ids. HINT: the fallback list retries a Spark "
                    "submission on another cluster, and a control-flow task "
                    "makes no submission to retry."
                )
            if isinstance(fallbacks, list) and len(fallbacks) > 3:
                return (
                    f"Error: task {key!r} lists {len(fallbacks)} fallback "
                    "clusters and at most 3 are allowed. HINT: cluster_ids is "
                    "tried in order after the task's own cluster fails on "
                    "resources."
                )
    return None


def _pipeline_rows(records: List[dict]) -> str:
    """Render a pipeline listing."""
    rows = []
    for record in records:
        schedule = record.get("schedule_cron")
        if not schedule:
            interval = record.get("schedule_interval")
            if isinstance(interval, dict) and interval.get("interval"):
                schedule = f"every {interval['interval']} {interval.get('unit', '')}".strip()
        rows.append([
            record.get("pipeline_id", "N/A"),
            record.get("name", "N/A"),
            "paused" if record.get("is_paused") else "active",
            schedule or "on demand",
            record.get("schedule_timezone", ""),
            record.get("max_active_runs", ""),
            ", ".join(record.get("tags") or []),
            record.get("next_pipeline_run_after") or "",
            (record.get("created_by") or {}).get("username", ""),
        ])
    return serialize_table(rows, [
        "pipeline_id", "name", "state", "schedule", "timezone",
        "max_active_runs", "tags", "next_run", "created_by",
    ])


# ---------------------------------------------------------------------------
# Lookups
# ---------------------------------------------------------------------------

@mcp.tool(
    description=(
        "Reads the platform-seeded reference data a pipeline definition "
        "refers to. kind must be one of: task_types (the kinds of task a "
        "pipeline can run, with what each one does), task_run_conditions (the "
        "values a task's run_if accepts, with what each means for a task "
        "whose dependencies partly failed), notification_event_types (the "
        "events a pipeline or task can email on). This data is read-only. "
        "Call it before manage_pipeline(action='create') rather than guessing "
        "a task type or condition name — both are validated against these "
        "tables and reject the whole definition."
    ),
    annotations={"readOnlyHint": True},
)
async def list_pipeline_lookups(
    kind: str = Field(
        description=(
            "Which table to read: task_types, task_run_conditions or "
            "notification_event_types"
        )
    ),
) -> str:
    """Read a pipeline reference table."""
    try:
        kind = (opt(kind) or "").strip().lower()
        if kind not in _PIPELINE_LOOKUPS:
            return (
                f"Error: Invalid kind {kind!r}. HINT: use one of "
                f"{', '.join(sorted(_PIPELINE_LOOKUPS))}."
            )
        endpoint, label = _PIPELINE_LOOKUPS[kind]

        async with YeeduClient() as client:
            data = await client.get(endpoint)

        records = data if isinstance(data, list) else (
            data.get("data") if isinstance(data, dict) else None)
        if not records:
            return f"No {label}s found."

        columns: List[str] = []
        for record in records:
            if isinstance(record, dict):
                for key in record:
                    if key not in columns:
                        columns.append(key)
        if not columns:
            return _as_json(records)
        return serialize_table(
            [[r.get(c, "") for c in columns] for r in records
             if isinstance(r, dict)],
            columns,
        )
    except Exception as e:
        if is_empty_listing(e):
            return "No entries found."
        return (
            f"Error reading pipeline lookups: {e}. HINT: this is read-only "
            "reference data; confirm kind is task_types, task_run_conditions "
            "or notification_event_types."
        )


# ---------------------------------------------------------------------------
# Definitions
# ---------------------------------------------------------------------------

@mcp.tool(
    description=(
        "Manages pipelines — scheduled DAGs of notebook, Spark, SQL, "
        "condition, switch, for-each, sleep and nested-pipeline tasks. "
        "action: create, list, get, edit, delete. "
        "action='list' filters by pipeline_name, status (all, active, paused, "
        "has_failures) and tags, and reports schedule and next run. "
        "action='get' returns the full definition: the pipeline, its "
        "notifications and every task with its dependencies. "
        "action='create' needs name and usually tasks; each task needs "
        "task_key and exactly one task-type key, e.g. "
        "{'task_key':'load','notebook_task':{'job_id':1001}}. A cron schedule "
        "also needs schedule_timezone, and schedule_cron and "
        "schedule_interval are mutually exclusive. A condition_task cannot "
        "read pipeline params or an earlier task's output, so a data check "
        "belongs in a notebook that raises rather than in a condition. "
        "action='edit' REPLACES the whole definition — the platform has no "
        "partial update, so every field listed as required must be sent or "
        "its contents are lost; read the current definition with action='get' "
        "first. Changing is_paused is also a full edit. "
        "action='delete' is destructive and needs confirm=True; the first "
        "call reports what would be removed and does nothing. "
        "Task ids: pipeline_id is the definition. Use trigger_pipeline to "
        "run one and list_pipeline_runs to see executions."
    )
)
async def manage_pipeline(
    workspace_id: int = Field(description="Workspace ID holding the pipeline"),
    action: str = Field(
        description="Operation: create, list, get, edit, delete"),
    pipeline_id: Optional[int] = Field(
        default=None,
        description="Pipeline ID — required for get, edit and delete"),
    name: Optional[str] = Field(
        default=None,
        description=(
            "Pipeline name, 1-64 chars of letters, digits, dot, underscore or "
            "hyphen. Required for create and edit"
        ),
    ),
    description: Optional[str] = Field(
        default=None, description="Free-text description, up to 5000 chars"),
    tasks: Optional[Any] = Field(
        default=None,
        description=(
            "List of task objects. Each needs task_key and exactly one of "
            "notebook_task, spark_scala_task, spark_jar_task, "
            "spark_python_task, sql_task, run_job_task, condition_task, "
            "switch_case_task, for_each_task, sleep_task. Optional per task: "
            "run_if, retries (0-5), retry_delay in ms, depends_on "
            "[{task_key, outcome}], parameters, task_cluster_id, cluster_ids "
            "(up to 3 fallback clusters, not on control-flow tasks)"
        ),
    ),
    schedule_cron: Optional[str] = Field(
        default=None,
        description=(
            "Cron schedule: 5-field Unix or 6/7-field Quartz. Needs "
            "schedule_timezone. Mutually exclusive with schedule_interval; "
            "pass the string \"null\" to clear it"
        ),
    ),
    schedule_interval: Optional[Any] = Field(
        default=None,
        description=(
            "Fixed interval schedule as {interval: N, unit: MINUTES|HOURS|"
            "DAYS|WEEKS}, counted from the previous scheduled run. Mutually "
            "exclusive with schedule_cron"
        ),
    ),
    schedule_timezone: Optional[str] = Field(
        default=None,
        description=(
            "IANA timezone for schedule_cron, e.g. Asia/Kolkata. Required "
            "whenever schedule_cron is set"
        ),
    ),
    default_start_date: Optional[str] = Field(
        default=None, description="Schedule start date, YYYY-MM-DD"),
    end_date: Optional[str] = Field(
        default=None,
        description=(
            "Schedule end date, YYYY-MM-DD. Inclusive — the schedule runs "
            "through the end of this day in schedule_timezone, so it may "
            "equal default_start_date but must not precede it"
        ),
    ),
    max_active_runs: Optional[int] = Field(
        default=None, ge=1, le=1000,
        description="Maximum concurrent runs, 1-1000"),
    is_paused: Optional[bool] = Field(
        default=None,
        description="Whether the schedule is paused. Part of a full edit"),
    tags: Optional[Any] = Field(
        default=None,
        description="Tags as a list of strings, or a comma-separated string"),
    email_notifications: Optional[Any] = Field(
        default=None,
        description=(
            "Pipeline-level email notifications as "
            "{on_success: [...], on_failure: [...]}"
        ),
    ),
    params: Optional[Any] = Field(
        default=None,
        description=(
            "Key/value parameters available to every task, as an object. "
            "Values are strings and support templating, e.g. \"{{ job.id }}\""
        ),
    ),
    status: Optional[str] = Field(
        default=None,
        description=(
            "Filter for action='list': all, active, paused or has_failures "
            "(the last run failed)"
        ),
    ),
    pipeline_name: Optional[str] = Field(
        default=None, description="Filter action='list' by name"),
    limit: int = Field(
        default=100, ge=1, le=100, description="Items per page for list"),
    page: int = Field(default=1, ge=1, description="Page number for list"),
    confirm: bool = Field(
        default=False,
        description=(
            "Required for delete. Leave false on the first call to see what "
            "would be removed"
        ),
    ),
) -> str:
    """Create, read, update or delete a pipeline."""
    action = (opt(action) or "").strip().lower()
    pipeline_id = opt(pipeline_id)
    name, description = opt(name), opt(description)
    tasks, params = opt(tasks), opt(params)
    schedule_cron = opt(schedule_cron)
    schedule_interval = opt(schedule_interval)
    schedule_timezone = opt(schedule_timezone)
    default_start_date, end_date = opt(default_start_date), opt(end_date)
    max_active_runs, is_paused = opt(max_active_runs), opt(is_paused)
    tags, email_notifications = opt(tags), opt(email_notifications)
    status, pipeline_name = opt(status), opt(pipeline_name)

    if action not in ("create", "list", "get", "edit", "delete"):
        return (
            f"Error: action {action!r} is not one of create, list, get, edit, "
            "delete."
        )
    if action in ("get", "edit", "delete") and pipeline_id is None:
        return (
            f"Error: action='{action}' needs pipeline_id. HINT: "
            "manage_pipeline(action='list') reports the ids."
        )

    base = f"/api/v1/workspace/{workspace_id}/pipeline"

    # The delete gate refuses before a connection is opened, so an unreachable
    # API cannot turn a refusal into an error worth retrying past.
    if action == "delete" and not confirmed(confirm):
        record = None
        try:
            async with YeeduClient() as client:
                record = await client.get(f"{base}/{pipeline_id}")
        except Exception:
            record = None
        read_back = None
        if isinstance(record, dict):
            pipeline = record.get("pipeline") or {}
            task_list = record.get("tasks") or []
            read_back = (
                f"name: {pipeline.get('name', 'unknown')}\n"
                f"tasks: {len(task_list)}\n"
                f"schedule: {pipeline.get('schedule_cron') or 'on demand'}"
                f" ({pipeline.get('schedule_timezone', 'no timezone')})\n"
                f"state: "
                f"{'paused' if pipeline.get('is_paused') else 'active'}"
            )
        return confirmation_required(
            label="Pipeline",
            target=str(pipeline_id),
            tool="manage_pipeline",
            action="delete",
            record=read_back,
            impact=(
                "the pipeline definition and all of its tasks are removed and "
                "its schedule stops. The jobs and notebooks its tasks "
                "referenced are not deleted, but every other pipeline whose "
                "run_job_task points at this one breaks"
            ),
            retry=(
                f"workspace_id={workspace_id}, pipeline_id={pipeline_id}"
            ),
        )

    try:
        if action == "list":
            params_q: Dict[str, Any] = {"limit": limit, "pageNumber": page}
            if pipeline_name:
                params_q["pipeline_name"] = pipeline_name
            if status:
                params_q["status"] = status
            if tags:
                # `tags` is declared explode:false, so a repeated key is
                # rejected -- comma-joined, as the export id arrays are.
                listed = tags if isinstance(tags, list) else str(tags).split(",")
                cleaned = [str(t).strip() for t in listed if str(t).strip()]
                if cleaned:
                    params_q["tags"] = ",".join(cleaned)

            async with YeeduClient() as client:
                data = await client.get(
                    f"/api/v1/workspace/{workspace_id}/pipelines",
                    params=params_q)

            records = (data or {}).get("data") if isinstance(data, dict) else data
            if not records:
                return (
                    f"No pipelines found in workspace {workspace_id}"
                    + (f" matching '{pipeline_name}'." if pipeline_name else ".")
                )

            out = _pipeline_rows(
                [r for r in records if isinstance(r, dict)])
            if isinstance(data, dict) and data.get("airflow_unavailable"):
                # A healthy 200 that is missing every schedule field. Left
                # unsaid, the table reads as "nothing is scheduled".
                out += (
                    "\n\nNOTE: the pipeline scheduler did not answer, so "
                    "state, schedule, max_active_runs, tags and next_run are "
                    "blank for every row above rather than genuinely unset. "
                    "The definitions are intact. Retry shortly for the "
                    "schedule detail."
                )
            return out

        if action == "get":
            async with YeeduClient() as client:
                data = await client.get(f"{base}/{pipeline_id}")
            problem = _problems(data)
            if problem:
                return problem
            return _as_json(data)

        if action == "delete":
            async with YeeduClient() as client:
                await client.delete(f"{base}/{pipeline_id}")
            return (
                f"Pipeline {pipeline_id} deleted from workspace "
                f"{workspace_id}. Its jobs and notebooks were not deleted."
            )

        # ---- create / edit ------------------------------------------------
        if not name:
            return (
                f"Error: action='{action}' needs name. HINT: 1-64 characters "
                "of letters, digits, dot, underscore or hyphen."
            )
        if schedule_cron and schedule_cron != "null" and not schedule_timezone:
            return (
                "Error: schedule_cron needs schedule_timezone. HINT: pass an "
                "IANA zone such as Asia/Kolkata or UTC — without one the "
                "schedule's wall-clock meaning is undefined and the request "
                "is rejected."
            )
        if (schedule_cron and schedule_cron != "null") and schedule_interval:
            return (
                "Error: schedule_cron and schedule_interval are mutually "
                "exclusive. HINT: a cron schedule fires at wall-clock times; "
                "an interval counts fixed elapsed time from the previous run. "
                "Give one and omit the other."
            )
        if tasks is not None:
            invalid = _check_tasks(tasks)
            if invalid:
                return invalid

        body: Dict[str, Any] = {"name": name}
        for key, value in (
            ("description", description),
            ("schedule_timezone", schedule_timezone),
            ("default_start_date", default_start_date),
            ("end_date", end_date),
            ("max_active_runs", max_active_runs),
            ("is_paused", is_paused),
            ("email_notifications", email_notifications),
            ("params", params),
            ("tasks", tasks),
        ):
            if value is not None:
                body[key] = value
        if schedule_cron is not None:
            body["schedule_cron"] = (
                None if str(schedule_cron).strip().lower() in _CLEAR
                else schedule_cron)
        elif action == "edit":
            # An edit replaces the whole definition, so "no cron given" says
            # the pipeline runs on demand. The sentinel for clearing one also
            # cannot be relied on: an MCP client parses the string "null" into
            # a JSON null before the tool sees it, so a caller asking to clear
            # the schedule is indistinguishable from one omitting it. Both
            # mean the same thing here, so set it rather than refuse.
            body["schedule_cron"] = None
        if schedule_interval is not None:
            body["schedule_interval"] = schedule_interval
        if tags is not None:
            body["tags"] = (
                tags if isinstance(tags, list)
                else [t.strip() for t in str(tags).split(",") if t.strip()]
            )

        if action == "edit":
            # EditPipeline requires the full object: this endpoint replaces
            # the definition rather than patching it, so an absent `tasks` is
            # not "leave the tasks alone", it is "delete every task". A
            # read-and-merge is not possible either -- the read spells a task
            # `name` with a nested task_run_condition object where the write
            # wants `task_key` and a `run_if` string, and the read carries an
            # "On Start" notification the write schema cannot express -- so
            # reconstructing a body from a GET would quietly drop things.
            # Refusing with the list is the only honest option.
            missing = [f for f in _EDIT_REQUIRED
                       if f not in body and f != "schedule_cron"]
            if missing:
                return (
                    "Error: action='edit' replaces the whole pipeline "
                    f"definition, and {', '.join(missing)} "
                    f"{'is' if len(missing) == 1 else 'are'} missing. HINT: "
                    "the platform has no partial update — a field left out is "
                    "cleared, so omitting tasks would delete every task. Read "
                    "the current definition with "
                    f"manage_pipeline(action='get', workspace_id={workspace_id}"
                    f", pipeline_id={pipeline_id}), then send every one of: "
                    f"{', '.join(_EDIT_REQUIRED)}. To change one thing, resend "
                    "the rest unchanged."
                )

        async with YeeduClient() as client:
            if action == "create":
                data = await client.post(base, json=body)
            else:
                data = await client.put(f"{base}/{pipeline_id}", json=body)

        problem = _problems(data)
        if problem:
            return problem
        verb = "created" if action == "create" else "replaced"
        return f"Pipeline {verb}.\n\n{_as_json(data)}"

    except Exception as e:
        detail = getattr(e, "payload", None) or getattr(e, "body", None)
        problem = _problems(detail)
        if problem:
            return problem
        if action in ("create", "edit"):
            return (
                f"Error {_VERB.get(action, action)} pipeline: {e}. HINT: every task needs "
                "task_key and exactly one task-type key; a cron schedule "
                "needs schedule_timezone. Job and notebook ids referenced by "
                "tasks must exist in this workspace — list_job_configurations "
                "and list_notebooks have them. If the message names only one "
                "problem there may be more: the platform reports the rest in "
                "validation_errors."
            )
        return (
            f"Error managing pipeline: {e}. HINT: confirm workspace_id with "
            "list_workspaces and pipeline_id with "
            "manage_pipeline(action='list')."
        )


# ---------------------------------------------------------------------------
# Runs
# ---------------------------------------------------------------------------

@mcp.tool(
    description=(
        "Triggers one run of a pipeline now, outside its schedule. A "
        "pipeline created moments ago is not runnable until the scheduler has "
        "parsed its DAG; until then this reports that it is still being set "
        "up, which is a wait, not a failure. Returns "
        "the new run's dag_run_id — a STRING such as "
        "'manual__2026-02-27T14:33:52.124746+00:00', not a number — together "
        "with its state, which starts at 'queued'. Pass that dag_run_id to "
        "get_pipeline_run, stop_pipeline_run and get_pipeline_task_logs. A "
        "triggered run is additional to any scheduled run and counts against "
        "the pipeline's max_active_runs, so a pipeline already at its limit "
        "queues rather than starting."
    )
)
async def trigger_pipeline(
    workspace_id: int = Field(description="Workspace ID holding the pipeline"),
    pipeline_id: int = Field(
        description="Pipeline ID — the definition, from manage_pipeline"),
) -> str:
    """Trigger one run of a pipeline."""
    try:
        async with YeeduClient() as client:
            data = await client.post(
                f"/api/v1/workspace/{workspace_id}/pipeline/{pipeline_id}"
                "/trigger"
            )

        problem = _problems(data)
        if problem:
            return problem
        if isinstance(data, dict) and data.get("dag_run_id"):
            return (
                f"Pipeline {pipeline_id} triggered.\n"
                f"dag_run_id: {data['dag_run_id']}\n"
                f"state: {data.get('state', 'unknown')}\n"
                f"queued_at: {data.get('queued_at', 'N/A')}\n\n"
                "Track it with get_pipeline_run using that dag_run_id."
            )
        return _as_json(data)
    except Exception as e:
        if _still_being_set_up(e):
            return (
                f"Pipeline {pipeline_id} is not runnable yet: the scheduler "
                "has not finished registering it. HINT: this is a wait, not a "
                "failure — the pipeline exists and the definition was "
                "accepted. The platform answers 404 with 'still being set up' "
                "until the DAG has been parsed, which can take a few minutes "
                "on a busy or on-prem deployment. Retry the same call; do not "
                "recreate the pipeline, and do not go looking for a missing "
                "id or a stopped cluster, as neither is the cause. If it has "
                "not cleared after several minutes, check whether the "
                "scheduler is healthy with manage_pipeline(action='list'): a "
                "listing that reports airflow_unavailable, or that cannot "
                "resolve the paused state, means the scheduler is the problem."
            )
        return (
            f"Error triggering pipeline: {e}. HINT: a pipeline already at its "
            "max_active_runs queues the run rather than starting one. Confirm "
            "the pipeline exists with manage_pipeline(action='list'), and "
            "that the clusters its tasks use are RUNNING with list_clusters."
        )


@mcp.tool(
    description=(
        "Lists the runs of one pipeline, most recent first. Each row is one "
        "execution: dag_run_id (a string, not a number), run_type (manual or "
        "scheduled), state, and when it queued, started and ended. "
        "run_type filters to manual or scheduled runs; started_before pages "
        "back through history by timestamp. Use get_pipeline_run for one "
        "run's detail and list_pipeline_task_instances to see how its "
        "individual tasks fared."
    ),
    annotations={"readOnlyHint": True},
)
async def list_pipeline_runs(
    workspace_id: int = Field(description="Workspace ID holding the pipeline"),
    pipeline_id: int = Field(description="Pipeline ID — the definition"),
    run_type: Optional[List[str]] = Field(
        default=None,
        description="Filter by how runs started: manual, scheduled, or both"),
    started_before: Optional[str] = Field(
        default=None,
        description=(
            "Only runs that started before this ISO-8601 timestamp — how to "
            "page back through history"
        ),
    ),
    order_by: Optional[str] = Field(
        default=None,
        description=(
            "Sort field, default '-logical_date' (newest first). Prefix with "
            "'-' to reverse"
        ),
    ),
) -> str:
    """List the runs of a pipeline."""
    try:
        params: Dict[str, Any] = {}
        kinds = opt(run_type)
        if kinds:
            params["run_type"] = kinds
        if opt(started_before):
            params["started_before"] = started_before
        if opt(order_by):
            params["order_by"] = order_by

        async with YeeduClient() as client:
            data = await client.get(
                f"/api/v1/workspace/{workspace_id}/pipeline/{pipeline_id}"
                "/runs",
                params=params or None,
            )

        records = (data or {}).get("data") if isinstance(data, dict) else data
        if not records:
            return (
                f"No runs found for pipeline {pipeline_id}. HINT: a pipeline "
                "that has never run has no history — start one with "
                f"trigger_pipeline(workspace_id={workspace_id}, "
                f"pipeline_id={pipeline_id})."
            )

        rows = [[
            r.get("dag_run_id", "N/A"),
            r.get("run_type", ""),
            r.get("state", ""),
            r.get("queued_at", ""),
            r.get("start_date") or "",
            r.get("end_date") or "",
        ] for r in records if isinstance(r, dict)]
        return serialize_table(rows, [
            "dag_run_id", "run_type", "state", "queued_at", "start_date",
            "end_date",
        ])
    except Exception as e:
        if is_empty_listing(e):
            return f"No runs found for pipeline {pipeline_id}."
        return (
            f"Error listing pipeline runs: {e}. HINT: pipeline_id is the "
            "definition's id from manage_pipeline(action='list'), not a "
            "dag_run_id and not a job run_id."
        )


@mcp.tool(
    description=(
        "Returns one pipeline run's detail by its dag_run_id — the STRING "
        "that trigger_pipeline and list_pipeline_runs report, such as "
        "'manual__2026-02-27T14:33:52.124746+00:00' or "
        "'scheduled__2026-02-20T02:00:00+00:00'. Passing a numeric job run id "
        "here returns not-found. For why a particular task inside the run "
        "behaved as it did, use list_pipeline_task_instances and "
        "get_pipeline_task_logs."
    ),
    annotations={"readOnlyHint": True},
)
async def get_pipeline_run(
    workspace_id: int = Field(description="Workspace ID holding the pipeline"),
    pipeline_id: int = Field(description="Pipeline ID — the definition"),
    run_id: str = Field(
        description=(
            "dag_run_id of the run — a string, not a number. From "
            "list_pipeline_runs or trigger_pipeline"
        )
    ),
) -> str:
    """Read one pipeline run."""
    try:
        async with YeeduClient() as client:
            data = await client.get(
                f"/api/v1/workspace/{workspace_id}/pipeline/{pipeline_id}"
                f"/run/{run_id}"
            )
        problem = _problems(data)
        if problem:
            return problem
        return _run_report(_scrub(data))
    except Exception as e:
        return (
            f"Error reading pipeline run: {e}. HINT: run_id here is the "
            "dag_run_id string from list_pipeline_runs, not a job run_id — a "
            "numeric id will not match. Confirm the run exists with "
            f"list_pipeline_runs(workspace_id={workspace_id}, "
            f"pipeline_id={pipeline_id})."
        )


@mcp.tool(
    description=(
        "Stops a pipeline run that is queued or running. Needs confirm=True: "
        "the first call reports which run would stop and does nothing, so ask "
        "the user before repeating it. Stopping marks the run failed; tasks "
        "already running are killed, tasks not yet started never run, and "
        "work a completed task already wrote is not rolled back. The run "
        "cannot be resumed — a later run starts from the beginning."
    )
)
async def stop_pipeline_run(
    workspace_id: int = Field(description="Workspace ID holding the pipeline"),
    pipeline_id: int = Field(description="Pipeline ID — the definition"),
    run_id: str = Field(
        description="dag_run_id of the run to stop — a string, not a number"),
    confirm: bool = Field(
        default=False,
        description=(
            "Leave false on the first call to see which run would stop"
        ),
    ),
) -> str:
    """Stop a running pipeline run."""
    if not confirmed(confirm):
        state = None
        try:
            async with YeeduClient() as client:
                record = await client.get(
                    f"/api/v1/workspace/{workspace_id}/pipeline/{pipeline_id}"
                    f"/run/{run_id}"
                )
            if isinstance(record, dict):
                state = (
                    f"state: {record.get('state', 'unknown')}\n"
                    f"run_type: {record.get('run_type', 'unknown')}\n"
                    f"started: {record.get('start_date') or 'not yet'}"
                )
        except Exception:
            state = None
        return confirmation_required(
            label="Pipeline run",
            target=f"{run_id} of pipeline {pipeline_id}",
            tool="stop_pipeline_run",
            action="stop",
            record=state,
            include_action=False,
            impact=(
                "the run is marked failed; running tasks are killed, pending "
                "tasks never run, and anything an already-completed task "
                "wrote stays written. The run cannot be resumed"
            ),
            retry=(
                f"workspace_id={workspace_id}, pipeline_id={pipeline_id}, "
                f"run_id='{run_id}'"
            ),
        )

    try:
        async with YeeduClient() as client:
            data = await client.post(
                f"/api/v1/workspace/{workspace_id}/pipeline/{pipeline_id}"
                f"/run/{run_id}/stop"
            )
        return (
            f"Pipeline run {run_id} stopped.\n{_as_json(data)}"
            if data else f"Pipeline run {run_id} stopped."
        )
    except Exception as e:
        return (
            f"Error stopping pipeline run: {e}. HINT: only a queued or "
            "running run can be stopped — one that already finished returns "
            "an error. Check its state with get_pipeline_run."
        )


# ---------------------------------------------------------------------------
# Task instances and logs
# ---------------------------------------------------------------------------

@mcp.tool(
    description=(
        "Lists the task instances of a pipeline's runs — one row per task per "
        "run — with each task's state, try_number, branch_outcome and the "
        "job_run_id it started, if any. This is the tool that answers 'which "
        "task failed and why did the pipeline take that branch'. "
        "dag_run_id and task_id are a pair: the platform rejects one "
        "without the other, so pass both to narrow to a single task instance "
        "or neither to list recent runs. Filter to one run and task with "
        "task_id. map_index is -1 for an ordinary task and 0, 1, 2... for the "
        "iterations of a for-each task. branch_outcome appears only on "
        "condition and switch tasks and is null when the task did not "
        "succeed. Then read get_pipeline_task_logs for the task's output."
    ),
    annotations={"readOnlyHint": True},
)
async def list_pipeline_task_instances(
    workspace_id: int = Field(description="Workspace ID holding the pipeline"),
    pipeline_id: int = Field(description="Pipeline ID — the definition"),
    dag_run_id: Optional[str] = Field(
        default=None,
        description=(
            "Limit to one run, by its dag_run_id string. Must be given "
            "together with task_id — the platform refuses one alone. Omit "
            "both for recent runs"
        ),
    ),
    task_id: Optional[str] = Field(
        default=None,
        description=(
            "Limit to one task, by its task_key as the definition spells "
            "it. Must be given together with dag_run_id"
        ),
    ),
    run_type: Optional[List[str]] = Field(
        default=None, description="Filter by run type: manual, scheduled"),
    started_before: Optional[str] = Field(
        default=None,
        description="Only runs started before this ISO-8601 timestamp"),
) -> str:
    """List task instances across a pipeline's runs."""
    run_filter, task_filter = opt(dag_run_id), opt(task_id)
    if bool(run_filter) != bool(task_filter):
        given, missing = (
            ("dag_run_id", "task_id") if run_filter
            else ("task_id", "dag_run_id")
        )
        return (
            f"Error: {given} was given without {missing}. HINT: the platform "
            "takes these two only as a pair and rejects one alone with "
            "'Provide dag_run_id and task_id together'. Either pass both, to "
            "read one task of one run, or neither, to list the recent runs "
            "and pick from them — this tool returns every task of every "
            "recent run when both are omitted, which is usually what is "
            "wanted after a failure. To see one run's tasks and nothing else, "
            "read get_pipeline_run instead."
        )
    try:
        params: Dict[str, Any] = {
            # `grid` omits the scheduler-internal fields the pipeline pages do
            # not show -- which is also where the worker's hostname, pid and
            # unix user live. `full` is never requested from here.
            "view": "grid",
        }
        if opt(dag_run_id):
            params["dag_run_id"] = dag_run_id
        if opt(task_id):
            params["task_id"] = task_id
        if opt(run_type):
            params["run_type"] = run_type
        if opt(started_before):
            params["started_before"] = started_before

        async with YeeduClient() as client:
            data = await client.get(
                f"/api/v1/workspace/{workspace_id}/pipeline/{pipeline_id}"
                "/runs/taskInstances",
                params=params,
            )

        runs = (data or {}).get("data") if isinstance(data, dict) else data
        if not runs:
            return (
                f"No task instances found for pipeline {pipeline_id}"
                + (f" in run {dag_run_id}." if dag_run_id else ".")
                + " HINT: a run that is still queued has not created its task "
                "instances yet; check its state with list_pipeline_runs."
            )

        rows = []
        for run in runs:
            if not isinstance(run, dict):
                continue
            run_key = run.get("dag_run_id", "N/A")
            for instance in run.get("task_instances") or []:
                if not isinstance(instance, dict):
                    continue
                index = instance.get("map_index", -1)
                rows.append([
                    run_key,
                    instance.get("task_id", "N/A"),
                    "" if index in (-1, None) else index,
                    instance.get("state", ""),
                    instance.get("try_number", ""),
                    instance.get("branch_outcome") or "",
                    instance.get("job_run_id") or "",
                    instance.get("start_date") or "",
                    instance.get("end_date") or "",
                ])

        if not rows:
            return (
                f"The runs of pipeline {pipeline_id} report no task "
                "instances. HINT: this happens while a run is queued but has "
                "not been scheduled onto workers yet."
            )

        return serialize_table(rows, [
            "dag_run_id", "task_id", "map_index", "state", "try_number",
            "branch_outcome", "job_run_id", "start_date", "end_date",
        ])
    except Exception as e:
        if is_empty_listing(e):
            return f"No task instances found for pipeline {pipeline_id}."
        return (
            f"Error listing task instances: {e}. HINT: dag_run_id is the run's "
            "string id from list_pipeline_runs, and task_id is a task_key from "
            "manage_pipeline(action='get') — neither is numeric."
        )


@mcp.tool(
    description=(
        "Returns the log of one task instance in one pipeline run: timestamped "
        "lines with level and error_code, plus the job_run_id the task "
        "started if it started one, and branch_result for a condition or "
        "switch task showing the expression, its resolved values and the "
        "outcome taken. "
        "try_number is required and selects which attempt to read — attempt 1 "
        "is the first, and a retried task has a separate log per attempt, so "
        "reading try_number=1 on a task that succeeded on its third shows the "
        "failure, not the success. map_index selects one iteration of a "
        "for-each task and defaults to -1, meaning an ordinary task. "
        "errors_only=True returns just the error and critical lines, which is "
        "the fastest way to the cause of a failure."
    ),
    annotations={"readOnlyHint": True},
)
async def get_pipeline_task_logs(
    workspace_id: int = Field(description="Workspace ID holding the pipeline"),
    pipeline_id: int = Field(description="Pipeline ID — the definition"),
    run_id: str = Field(
        description="dag_run_id of the run — a string, not a number"),
    task_id: str = Field(
        description="task_key of the task, as the definition spells it"),
    try_number: int = Field(
        default=1, ge=1,
        description=(
            "Which attempt to read, from 1. Required by the platform; a "
            "retried task has one log per attempt. "
            "list_pipeline_task_instances reports the task's try_number"
        ),
    ),
    map_index: int = Field(
        default=-1,
        description=(
            "Iteration of a for-each task, from 0. Leave at -1 for an "
            "ordinary task"
        ),
    ),
    errors_only: bool = Field(
        default=False,
        description="Return only error and critical lines"),
    max_lines: int = Field(
        default=500, ge=1,
        description="Maximum log lines to return"),
) -> str:
    """Read one pipeline task instance's log."""
    try:
        params: Dict[str, Any] = {
            "try_number": try_number,
            "map_index": map_index,
            "errors_only": str(bool(errors_only)).lower(),
            "max_lines": max_lines,
        }

        async with YeeduClient() as client:
            data = await client.get(
                f"/api/v1/workspace/{workspace_id}/pipeline/{pipeline_id}"
                f"/run/{run_id}/task/{task_id}/logs",
                params=params,
            )

        if not isinstance(data, dict):
            return _as_json(data)

        header = [f"Task {task_id} of run {run_id} (attempt {try_number})"]
        if data.get("map_index", -1) not in (-1, None):
            header.append(f"iteration {data['map_index']}")
        started = data.get("job_run_id")
        if started:
            header.append(
                f"started job run {started} — read it with "
                f"get_job_run_logs(run_id={started})"
            )

        lines = data.get("logs") or []
        rendered = []
        for entry in lines:
            if not isinstance(entry, dict):
                rendered.append(str(entry))
                continue
            code = entry.get("error_code")
            rendered.append(
                f"{entry.get('timestamp', '')} "
                f"[{entry.get('level', 'info')}] "
                f"{f'{code} ' if code else ''}"
                f"{entry.get('message', '')}".strip()
            )

        body = "\n".join(rendered) if rendered else (
            "No log lines."
            + (" HINT: errors_only=True returned nothing, which means the "
               "task logged no errors — call it again without errors_only to "
               "see the whole log." if errors_only else
               " HINT: a task that has not started yet has no log; check its "
               "state with list_pipeline_task_instances.")
        )

        out = "\n".join(header) + "\n\n" + body
        if data.get("truncated"):
            out += (
                f"\n\n[truncated at {max_lines} lines — raise max_lines, or "
                "use errors_only=True to go straight to the failures]"
            )

        branch = data.get("branch_result")
        if branch:
            out += "\n\nBranch decision:\n" + _as_json(branch)
        return scrub_log_secrets(out)

    except Exception as e:
        return (
            f"Error reading task logs: {e}. HINT: try_number is required and "
            "starts at 1 — list_pipeline_task_instances reports which attempt "
            "a task reached. run_id is the dag_run_id string, task_id is the "
            "task_key, and a for-each iteration needs its map_index."
        )
