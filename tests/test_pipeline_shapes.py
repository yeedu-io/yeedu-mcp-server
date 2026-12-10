"""Shape and guard tests for the pipeline tools.

Pipelines are backed by Airflow behind the platform's own API, which means two
classes of defect that offline testing can otherwise miss entirely: a response
that carries the scheduler's infrastructure detail straight through, and an
error response whose `error_message` describes only the first of several
problems. Both are pinned here.
"""
import asyncio

from yeedu_mcp_server.tools.pipeline import (
    _CLEAR,
    _RUN_TASK_CAP,
    _VERB,
    _bad_condition_ref,
    _check_tasks,
    _still_being_set_up,
    list_pipeline_task_instances,
    manage_pipeline,
    _pipeline_rows,
    _problems,
    _run_report,
    _scrub,
    _task_job_run,
)


# ---------------------------------------------------------------------------
# Scheduler internals must not reach the caller
# ---------------------------------------------------------------------------
def test_scrub_removes_worker_identity_at_any_depth():
    """A task instance is the scheduler's own object. SYSTEM_PROMPT forbids
    returning host names, pids and infrastructure detail, and `view=grid` is
    asked for precisely to omit them -- but the parameter has a `full` mode, so
    the stripping cannot rely on the request alone."""
    payload = {
        "data": [{
            "dag_run_id": "scheduled__2026-02-20T02:00:00+00:00",
            "task_instances": [{
                "task_id": "step1_notebook",
                "state": "failed",
                "hostname": "yeedu-worker-3.internal",
                "unixname": "airflow",
                "pid": 24181,
                "pool": "default_pool",
                "queue": "default",
                "job_run_id": 1015671,
            }],
        }],
    }
    out = _scrub(payload)
    instance = out["data"][0]["task_instances"][0]
    assert instance == {
        "task_id": "step1_notebook",
        "state": "failed",
        "job_run_id": 1015671,
    }


# ---------------------------------------------------------------------------
# validation_errors: every problem, not just the first
# ---------------------------------------------------------------------------
_REJECTION = {
    "error_code": "RFA-000212",
    "error_message": "Task 'load': retries cannot exceed 5 (got 7).",
    "validation_errors": {
        "task": [
            {"task_key": "load", "message": "Task 'load': retries cannot exceed 5 (got 7)."},
            {"task_key": "export", "message": "Task 'export': unknown task_key in depends_on: 'stage'."},
        ],
        "cluster": [
            {"message": "Cluster 6 is DESTROYED and cannot run task 'load'."},
        ],
    },
}


def test_every_validation_problem_is_reported():
    """error_message describes only the first problem. Reporting it alone has
    the caller fix one thing per round trip, never learning the rest exist."""
    out = _problems(_REJECTION)
    assert "retries cannot exceed 5" in out
    assert "unknown task_key in depends_on" in out
    assert "Cluster 6 is DESTROYED" in out
    assert "[load]" in out and "[export]" in out
    assert "all 3 problem(s)" in out


def test_validation_problems_keep_the_api_s_ordering():
    """The API documents the grouping order as pipeline, task, job, cluster --
    outermost cause first, which is the order worth fixing them in."""
    out = _problems({
        "error_message": "x",
        "validation_errors": {
            "cluster": [{"message": "c"}],
            "task": [{"message": "t"}],
            "pipeline": [{"message": "p"}],
        },
    })
    assert out.index("pipeline:") < out.index("task:") < out.index("cluster:")


def test_an_unknown_category_is_still_reported():
    """A category this code has not seen must not be silently dropped."""
    out = _problems({
        "error_message": "x",
        "validation_errors": {"notification": [{"message": "bad address"}]},
    })
    assert "notification:" in out
    assert "bad address" in out


def test_a_plain_error_still_reads_as_one():
    assert _problems({"error_message": "nope"}) == "Error: nope"


def test_a_success_is_not_mistaken_for_an_error():
    assert _problems({"pipeline_id": 61, "name": "demo"}) is None
    assert _problems(None) is None


# ---------------------------------------------------------------------------
# Task guards
# ---------------------------------------------------------------------------
def test_a_task_needs_exactly_one_type():
    none = _check_tasks([{"task_key": "a"}])
    assert "no task type" in none
    both = _check_tasks([{
        "task_key": "a",
        "notebook_task": {"job_id": 1},
        "sql_task": {"job_id": 2},
    }])
    assert "2 task types" in both


def test_duplicate_task_keys_are_refused():
    out = _check_tasks([
        {"task_key": "load", "sql_task": {"job_id": 1}},
        {"task_key": "load", "sql_task": {"job_id": 2}},
    ])
    assert "more than once" in out


def test_fallback_clusters_are_refused_on_control_flow_tasks():
    """cluster_ids retries a Spark submission elsewhere; a control-flow task
    makes no submission, and the API rejects the combination."""
    out = _check_tasks([{
        "task_key": "branch",
        "condition_task": {"op": "EQUAL_TO", "left": "a", "right": "b"},
        "cluster_ids": [4],
    }])
    assert "cannot take cluster_ids" in out


def test_at_most_three_fallback_clusters():
    out = _check_tasks([{
        "task_key": "load",
        "sql_task": {"job_id": 1},
        "cluster_ids": [1, 2, 3, 4],
    }])
    assert "at most 3" in out


def test_a_bad_run_if_names_the_accepted_values():
    out = _check_tasks([{
        "task_key": "load", "sql_task": {"job_id": 1}, "run_if": "ALL_SUCCESS",
    }])
    assert "All Succeeded" in out


def test_a_valid_task_list_passes():
    assert _check_tasks([
        {"task_key": "prep", "notebook_task": {"job_id": 1001}},
        {
            "task_key": "load",
            "sql_task": {"job_id": 20},
            "run_if": "All Succeeded",
            "depends_on": [{"task_key": "prep"}],
            "cluster_ids": [7, 8],
        },
    ]) is None


# ---------------------------------------------------------------------------
# Listing
# ---------------------------------------------------------------------------
def test_a_pipeline_with_no_schedule_reads_as_on_demand():
    """A null schedule_cron means the pipeline only runs when triggered, which
    is a fact about it -- not missing data."""
    out = _pipeline_rows([{
        "pipeline_id": 1, "name": "demo", "is_paused": False,
        "schedule_cron": None, "created_by": {"username": "ysu@yeedu.com"},
    }])
    assert "on demand" in out
    assert "N/A" not in out


def test_an_interval_schedule_is_described_not_blank():
    """schedule_interval is the other way to schedule, and a pipeline using it
    has no schedule_cron at all."""
    out = _pipeline_rows([{
        "pipeline_id": 2, "name": "every15", "is_paused": False,
        "schedule_cron": None,
        "schedule_interval": {"interval": 15, "unit": "MINUTES"},
    }])
    assert "every 15 MINUTES" in out


def test_a_paused_pipeline_says_so():
    out = _pipeline_rows([{
        "pipeline_id": 3, "name": "held", "is_paused": True,
        "schedule_cron": "15 6 * * *",
    }])
    assert "paused" in out


# ---------------------------------------------------------------------------
# One run's report must not grow with the pipeline's size
#
# Captured from a live 2.11 get_pipeline_run. The raw response carries one
# task instance per task plus a complete snapshot of the definition, and
# pipelines of a thousand tasks exist on the platform, so dumping the payload
# exhausts an agent's context in a single call. It also carries the Airflow
# operator class and the scheduler's queueing bookkeeping, which describe how
# the task was run rather than what it did.

def _live_instance(task_id, state, **over):
    """One task instance exactly as the live run reported it."""
    base = {
        "pipeline_task_id": 50970,
        "id": "01a228af-600f-78f2-af76-c584dcd03416",
        "task_id": task_id,
        "dag_id": "1294_1259",
        "dag_run_id": "manual__2026-11-29T19:01:51.719577+00:00",
        "map_index": -1,
        "state": state,
        "try_number": 1,
        "max_tries": 0,
        "duration": 1.512145,
        "task_display_name": task_id,
        "priority_weight": 1,
        "operator": "PythonSensor",
        "queued_when": "2026-11-29T19:01:52.518553Z",
        "scheduled_when": "2026-11-29T19:01:52.383303Z",
        "rendered_fields": {},
        "rendered_map_index": None,
        "pipeline_task_type": {"pipeline_task_type_id": 10, "name": "Sleep"},
        "task_run_condition": {"task_run_condition_id": 1,
                               "name": "All Succeeded"},
        "pipeline_run_info": None,
        "spark_job_run_info": None,
        "task_position": 0,
    }
    base.update(over)
    return base


def _live_run(n_tasks=2, failed=1):
    return {
        "pipeline_id": 1259,
        "workspace_id": 1294,
        "dag_run_id": "manual__2026-11-29T19:01:51.719577+00:00",
        "dag_id": "1294_1259",
        "run_type": "manual",
        "state": "failed",
        "triggered_by": "rest_api",
        "logical_date": "2026-11-29T19:01:51.691000Z",
        "queued_at": "2026-11-29T19:01:51.729980Z",
        "start_date": "2026-11-29T19:01:52.351113Z",
        "end_date": "2026-11-29T19:01:58.014813Z",
        "data_interval_start": "2026-11-29T19:01:51.691000Z",
        "last_scheduling_decision": "2026-11-29T19:01:57.926278Z",
        "conf": {},
        "note": None,
        "dag_versions": [{"id": "01a228a2-e1f6-7904-8dbb-827215e70e19",
                          "bundle_name": "dags-folder",
                          "bundle_url": None}],
        "task_instances": [
            _live_instance(f"wait_{i}",
                           "failed" if i < failed else "skipped")
            for i in range(n_tasks)
        ],
        "definition": {
            "source": "snapshot",
            "effective_from": "2026-11-29T18:48:06.522975+00:00",
            "tasks": [{"name": f"wait_{i}", "sleep_task": {"seconds": 900}}
                      for i in range(n_tasks)],
        },
    }


def test_run_report_states_the_run():
    out = _run_report(_scrub(_live_run()))
    assert "manual__2026-11-29T19:01:51.719577+00:00" in out
    assert "1294_1259" in out
    assert "State: failed" in out
    assert "Run type: manual" in out


def test_run_report_drops_the_scheduler_s_own_bookkeeping():
    out = _run_report(_scrub(_live_run()))
    for leaked in ("PythonSensor", "priority_weight", "rendered_fields",
                   "dags-folder", "queued_when", "scheduled_when",
                   "last_scheduling_decision", "data_interval_start"):
        assert leaked not in out, leaked


def test_run_report_does_not_grow_with_the_pipeline():
    """A thousand-task run must not answer with a thousand rows."""
    small = _run_report(_scrub(_live_run(n_tasks=20, failed=12)))
    huge = _run_report(_scrub(_live_run(n_tasks=1000, failed=900)))
    assert len(huge) < 2 * len(small)
    assert huge.count("\n") < 40


def test_run_report_tallies_every_task_state():
    out = _run_report(_scrub(_live_run(n_tasks=20, failed=12)))
    assert "Tasks: 20" in out
    assert "12 failed" in out
    assert "8 skipped" in out


def test_run_report_names_the_failures_up_to_the_cap():
    out = _run_report(_scrub(_live_run(n_tasks=1000, failed=900)))
    assert "wait_0" in out
    assert f"and {900 - _RUN_TASK_CAP} more" in out
    assert "list_pipeline_task_instances" in out


def test_run_report_summarises_the_definition_snapshot():
    """A run keeps the definition as it was, which is worth saying but not
    worth reprinting once per task."""
    out = _run_report(_scrub(_live_run(n_tasks=1000)))
    assert "snapshot" in out
    assert "1000 task(s)" in out
    assert "sleep_task" not in out


def test_run_report_survives_a_run_with_no_tasks():
    run = _live_run()
    run["task_instances"] = []
    run["definition"] = None
    assert "State: failed" in _run_report(_scrub(run))


def test_task_job_run_is_found_wherever_the_run_reports_it():
    assert _task_job_run({"job_run_id": 77}) == 77
    assert _task_job_run({"spark_job_run_info": {"job_run_id": 88}}) == 88
    assert _task_job_run({"pipeline_run_info": {"run_id": 99}}) == 99
    assert _task_job_run(_live_instance("wait_0", "failed")) is None


# ---------------------------------------------------------------------------
# Problems met while building a real pipeline on a live 2.11 platform

def test_a_new_pipeline_s_setup_window_is_not_a_missing_pipeline():
    """Creating a pipeline succeeds before its DAG is parsed, and a trigger in
    that window answers 404. Read as an ordinary not-found it sends the caller
    hunting for a missing id or recreating what already exists."""
    live = ("Yeedu API error: Pipeline 1393 is still being set up. "
            "Try again in a minute. (HTTP 404)")
    assert _still_being_set_up(Exception(live))
    assert _still_being_set_up(Exception(live.upper()))
    assert _still_being_set_up(Exception("pipeline is still being setup"))


def test_a_real_not_found_is_still_a_real_not_found():
    assert not _still_being_set_up(Exception("Pipeline 999 not found (HTTP 404)"))
    assert not _still_being_set_up(Exception("connection refused"))


def test_a_condition_cannot_read_pipeline_params():
    """Live 2.11 refused this with: Task 'gate_load' has an invalid
    reference: 'params.load_gold'."""
    task = {
        "task_key": "gate_load",
        "condition_task": {"op": "EQUAL_TO",
                           "left": "{{ params.load_gold }}",
                           "right": "yes"},
    }
    assert _bad_condition_ref(task) == "params.load_gold"
    out = _check_tasks([task])
    assert out is not None
    assert "params.load_gold" in out
    # It must say what to do instead, not merely refuse.
    assert "raises" in out


def test_the_params_reference_is_caught_on_either_side():
    left = {"task_key": "c", "condition_task": {"left": "{{params.a}}", "right": "1"}}
    right = {"task_key": "c", "condition_task": {"left": "1", "right": "{{ params.b }}"}}
    assert _bad_condition_ref(left) == "params.a"
    assert _bad_condition_ref(right) == "params.b"


def test_other_condition_references_are_left_to_the_platform():
    """Only params was observed to be refused. Guessing at the rest would
    refuse pipelines that work."""
    ok = {"task_key": "c",
          "condition_task": {"op": "EQUAL_TO",
                             "left": "{{ job.start_time.is_weekday }}",
                             "right": "true"}}
    assert _bad_condition_ref(ok) is None
    assert _check_tasks([ok]) is None


def test_a_non_condition_task_is_not_searched_for_references():
    task = {"task_key": "n", "notebook_task": {"job_id": 1}}
    assert _bad_condition_ref(task) is None
    assert _bad_condition_ref({"task_key": "x", "condition_task": None}) is None


def test_error_verbs_are_spelled_not_concatenated():
    """f"{action}ing" renders createing, deleteing and geting."""
    assert _VERB["create"] == "creating"
    assert _VERB["delete"] == "deleting"
    assert _VERB["get"] == "reading"
    for verb in _VERB.values():
        assert "eing" not in verb


def test_edit_does_not_demand_a_cron_it_cannot_be_given():
    """An edit replaces everything, so the required-field guard is what stops
    a caller wiping the task list by accident. But schedule_cron could not be
    satisfied at all: the documented sentinel for clearing it is the string
    "null", and an MCP client parses that into a JSON null before the tool
    sees it, so the field arrived absent however it was passed. That made edit
    impossible for every pipeline with no cron schedule.
    """
    out = asyncio.run(manage_pipeline(
        action="edit", workspace_id=1, pipeline_id=1, name="x"))
    assert out.startswith("Error: action='edit'")
    named_missing = out.split("HINT")[0]
    assert "schedule_cron" not in named_missing
    # The fields whose loss actually destroys something are still guarded.
    for field in ("tasks", "tags", "params", "max_active_runs",
                  "is_paused", "email_notifications"):
        assert field in named_missing, field


def test_a_cron_can_be_cleared_by_any_plausible_sentinel():
    assert "null" in _CLEAR and "none" in _CLEAR and "clear" in _CLEAR


# ---------------------------------------------------------------------------
# A queued run, exactly as a live trigger reported it: the run exists, nothing
# has started, and every task instance has state None.

def _queued_run():
    run = _live_run(n_tasks=6, failed=0)
    run["state"] = "queued"
    run["start_date"] = None
    run["end_date"] = None
    for i in run["task_instances"]:
        i["state"] = None
        i["try_number"] = 0
        i["duration"] = None
    return run


def test_a_task_that_has_not_started_is_pending_not_unknown():
    out = _run_report(_scrub(_queued_run()))
    assert "6 pending" in out
    assert "unknown" not in out


def test_a_queued_run_has_no_failures_to_report():
    """Listing every unstarted task as not having succeeded reads as six
    broken tasks when in fact the run has not begun."""
    out = _run_report(_scrub(_queued_run()))
    assert "Tasks that failed" not in out
    assert "did not succeed" not in out
    assert "Still to finish: 6 task(s)" in out


def test_a_finished_run_reports_its_failures_and_nothing_pending():
    out = _run_report(_scrub(_live_run(n_tasks=20, failed=12)))
    assert "Tasks that failed (12)" in out
    assert "Still to finish" not in out


def test_the_snapshot_label_is_not_doubled():
    """definition.source is literally "snapshot", so "{source} snapshot"
    rendered as "snapshot snapshot taken"."""
    out = _run_report(_scrub(_live_run()))
    assert "snapshot snapshot" not in out
    assert "snapshot taken" in out


def test_the_run_report_does_not_recommend_a_rejected_call():
    """The platform takes dag_run_id and task_id only together, so pointing
    the caller at a dag_run_id-only listing hands them a 400."""
    out = _run_report(_scrub(_live_run()))
    assert "list_pipeline_task_instances" in out
    assert "dag_run_id='manual__" not in out


def test_task_instance_filters_must_be_given_as_a_pair():
    """Live 2.11: Provide dag_run_id and task_id together. (HTTP 400)"""
    only_run = asyncio.run(list_pipeline_task_instances(
        workspace_id=1, pipeline_id=1, dag_run_id="manual__2026-12-10T10:18:34+00:00"))
    only_task = asyncio.run(list_pipeline_task_instances(
        workspace_id=1, pipeline_id=1, task_id="extract"))
    assert "dag_run_id was given without task_id" in only_run
    assert "task_id was given without dag_run_id" in only_task
    for out in (only_run, only_task):
        assert "get_pipeline_run" in out
