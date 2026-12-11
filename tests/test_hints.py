"""Hints that follow the failure instead of the call site.

Every case is an exchange observed against the live 2.11 platform where the
call site's fixed hint contradicted what the platform had just said, sending
the agent to re-verify an id that was already correct. SYSTEM_PROMPT tells the
agent to act on the hint before retrying, so a hint that names the wrong cause
costs a round trip at best and a wrong edit at worst.
"""

from yeedu_mcp_server.utils.errors import APIError
from yeedu_mcp_server.utils.hints import hint_for

_FALLBACK = "Ensure cluster_id/cluster_name is valid."


def _api(message, status):
    return APIError(f"Yeedu API error: {message} (HTTP {status})", status)


# --- 409: the call was right, the resource was busy or already there -------

def test_operation_in_progress_says_wait_not_check_ids():
    # cluster_action(start, 1220) while the platform was already building it.
    exc = _api("The operation: 'INITIATING' is currently in progress on "
               "cluster instance id: 1220. Please wait until the operation is "
               "completed before initiating further actions.", 409)
    hint = hint_for(exc, _FALLBACK)
    assert "wait" in hint.lower()
    assert "current" in hint.lower() and "state" in hint.lower()
    # The whole defect was being told to re-check correct ids.
    assert _FALLBACK not in hint


def test_already_in_state_is_not_an_id_problem():
    # cluster_action(stop, 1220) after it had idled into STOPPED on its own.
    exc = _api("Cluster instance ID: 1220 is already in the 'STOPPED' state.",
               409)
    hint = hint_for(exc, _FALLBACK)
    assert "nothing to do" in hint.lower()
    assert _FALLBACK not in hint


def test_bi_managed_job_is_not_an_id_problem():
    # edit_job on a Thrift job the platform generates from a BI connection.
    exc = _api("The Spark job 'yeedu_bi_thrift_c1220_u1' is managed by "
               "Yeedu's BI connections and cannot be edited.", 409)
    hint = hint_for(exc, "Double-check the workspace_id and job_id values.")
    assert "double-check" not in hint.lower()
    assert "state" in hint.lower()


# --- 400: understood and refused on content; a resend cannot work ---------

def test_unsupported_mechanism_does_not_suggest_another_value():
    # run_job with runtime_conf against a Thrift SQL job.
    exc = _api("The provided job ID: 1016935, with job type 'Thrift SQL' and "
               "language 'Thrift SQL', does not support runtime "
               "configurations.", 400)
    hint = hint_for(exc, "Check if the attached cluster is active and running.")
    assert "different mechanism" in hint.lower()
    assert "cluster" not in hint.lower()


def test_rejected_field_keeps_the_site_hint_as_context():
    # update_cluster with an '='-separated conf. The platform names the field
    # but not the cause, so the site's own hint still carries information.
    exc = _api("The provided conf: 'spark.driver.extraClassPath=/x' is "
               "invalid.", 400)
    hint = hint_for(exc, _FALLBACK)
    assert "ids are not the problem" in hint.lower()
    assert _FALLBACK in hint


# --- 403 is a boundary, not a bad id -------------------------------------

def test_forbidden_points_at_roles():
    exc = _api("User does not have permission to perform this action.", 403)
    hint = hint_for(exc, _FALLBACK)
    assert "permission" in hint.lower()
    assert "get_user_roles" in hint


# --- anything unclassified keeps the call site's own hint -----------------

def test_unknown_status_falls_back_so_no_site_gets_worse():
    assert hint_for(_api("Resource not found", 404), _FALLBACK) == _FALLBACK
    assert hint_for(ValueError("not an APIError"), _FALLBACK) == _FALLBACK
    assert hint_for(_api("boom", 500), _FALLBACK) == _FALLBACK
