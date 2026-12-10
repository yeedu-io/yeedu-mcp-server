"""Notebook configuration, run, kernel, code execution, and log tools for Yeedu MCP Server.

create_notebook, start_notebook, and start_notebook_kernel live in spark_job.py.
"""

import asyncio
import json
import ssl
import uuid
from datetime import datetime, timezone
from typing import List, Optional
import websockets
from pydantic import Field
from yeedu_mcp_server.client import YeeduClient
from yeedu_mcp_server.config import SSL_VERIFY_YEEDU, YEEDU_API_BASE_URL
from yeedu_mcp_server.utils.formatting import serialize_table
from yeedu_mcp_server.mcp_server import mcp
from yeedu_mcp_server.utils.blast_radius import (
    TERMINAL_RUN_STATUSES,
    notebook_run_blast_radius,
)
from yeedu_mcp_server.utils.confirm import confirmation_required, confirmed
from yeedu_mcp_server.utils.export import deliver, fetch_export, id_param
from yeedu_mcp_server.utils.listing import is_empty_listing, no_rows
from yeedu_mcp_server.utils.params import opt
from yeedu_mcp_server.utils.redact import scrub_log_secrets


def _ident(notebook_id: Optional[int], notebook_name: Optional[str]) -> dict:
    """Build the notebook_id/notebook_name query params (either one identifies a notebook)."""
    params = {}
    if notebook_id is not None:
        params["notebook_id"] = notebook_id
    if notebook_name:
        params["notebook_name"] = notebook_name
    return params


def _as_json(data) -> str:
    return data if isinstance(data, str) else json.dumps(data, indent=2, default=str)


@mcp.tool(
    description="Lists or searches notebooks in a workspace with optional filters (name, enabled state, cluster IDs, language, last run status, has_run, creator/modifier). Returns a table: notebook_id, notebook_name, language, cluster, last_run_id, last_run_status, created_by, modified_by with pagination.",
    annotations={"readOnlyHint": True}
)
async def list_notebooks(
    workspace_id: int = Field(description="Workspace ID containing the notebooks"),
    notebook_name: Optional[str] = Field(
        default=None, min_length=1, description="Name of the notebook to search for"),
    enable: Optional[bool] = Field(
        default=True, description="Filter by state: True=active, False=disabled, None=all"),
    has_run: Optional[bool] = Field(
        default=None, description="True=only notebooks that have run, False=never run, None=all"),
    cluster_ids: Optional[List[int]] = Field(
        default=None, description="Set of cluster instance IDs to filter on"),
    job_type_langs: Optional[List[str]] = Field(
        default=None, description="Filter by languages: Python3, Scala, SQL"),
    last_run_status: Optional[List[str]] = Field(
        default=None, description="Filter by run status: SUBMITTED, RUNNING, DONE, ERROR, TERMINATED, STOPPING, STOPPED"),
    created_by_ids: Optional[List[int]] = Field(
        default=None, description="Set of user IDs to filter by creator"),
    modified_by_ids: Optional[List[int]] = Field(
        default=None, description="Set of user IDs to filter by modifier"),
    limit: int = Field(default=20, ge=1, le=100, description="Number of notebooks to retrieve"),
    page: int = Field(default=1, ge=1, description="Page number to retrieve"),
) -> str:
    """List/search notebooks in a workspace"""
    try:
        params = {"pageNumber": page, "limit": limit}
        if enable is not None:
            params["enable"] = str(enable).lower()
        if isinstance(has_run, bool):
            params["has_run"] = str(has_run).lower()
        for key, value in (("cluster_ids", cluster_ids), ("job_type_langs", job_type_langs),
                           ("last_run_status", last_run_status), ("created_by_ids", created_by_ids),
                           ("modified_by_ids", modified_by_ids)):
            if value:
                params[key] = value

        async with YeeduClient() as client:
            if notebook_name:
                params["notebook_name"] = notebook_name
                data = await client.get(
                    f"/api/v1/workspace/{workspace_id}/notebooks/search", params=params)
            else:
                data = await client.get(
                    f"/api/v1/workspace/{workspace_id}/notebooks", params=params)

        if not data or "data" not in data:
            return f"No notebooks found for workspace ID {workspace_id} or error in API response."

        rows = []
        for nb in data["data"]:
            cluster = nb.get("cluster_info") or {}
            last_run = nb.get("last_notebook_run") or nb.get("last_job_run") or {}
            job_type = nb.get("spark_job_type") or {}
            rows.append([
                nb.get("notebook_id", nb.get("job_id", "N/A")),
                nb.get("notebook_name", nb.get("name", nb.get("job_name", "N/A"))),
                job_type.get("language", "N/A"),
                cluster.get("name", "N/A"),
                last_run.get("run_id", "N/A"),
                last_run.get("run_status", "N/A"),
                (nb.get("created_by") or {}).get("username", "N/A"),
                (nb.get("modified_by") or {}).get("username", "N/A"),
            ])
        table = serialize_table(rows, headers=[
            "notebook_id", "notebook_name", "language", "cluster_name",
            "last_run_id", "last_run_status", "created_by", "modified_by"])
        pagination = data.get("pagination") or {}
        if pagination:
            table += f"\n{_as_json(pagination)}"
        return table

    except Exception as e:
        return f"Error listing notebooks: {str(e)}. HINT: Ensure workspace_id is valid."


@mcp.tool(
    description="Gets the configuration of a notebook by notebook_id or notebook_name: cluster, concurrency, Spark conf/packages/jars/files, resources. Returns the notebook details as JSON.",
    annotations={"readOnlyHint": True}
)
async def get_notebook(
    workspace_id: int = Field(description="Workspace ID containing the notebook"),
    notebook_id: Optional[int] = Field(default=None, description="Notebook ID"),
    notebook_name: Optional[str] = Field(
        default=None, description="Notebook name (if notebook_id not provided)"),
) -> str:
    """Get a notebook configuration"""
    try:
        if notebook_id is None and not notebook_name:
            return "Error: Either notebook_id or notebook_name is required."
        async with YeeduClient() as client:
            data = await client.get(
                f"/api/v1/workspace/{workspace_id}/notebook",
                params=_ident(notebook_id, notebook_name))
        return _as_json(data)
    except Exception as e:
        return f"Error getting notebook: {str(e)}. HINT: Ensure the notebook exists in this workspace."


@mcp.tool(
    description="Updates a notebook configuration by notebook_id or notebook_name. Only provided fields change. Editable: notebook_name, cluster (cluster_id/cluster_name), max_concurrency, Spark conf/packages/jars/files, driver/executor resources, should_append_params. Pass detach_cluster=True to leave the notebook attached to no cluster at all. Returns the updated notebook details.",
    annotations={"idempotentHint": True}
)
async def edit_notebook(
    workspace_id: int = Field(description="Workspace ID containing the notebook"),
    notebook_id: Optional[int] = Field(default=None, description="ID of the notebook to edit"),
    current_notebook_name: Optional[str] = Field(
        default=None, description="Current notebook name (if notebook_id not provided)"),
    notebook_name: Optional[str] = Field(default=None, description="New notebook name"),
    cluster_id: Optional[int] = Field(default=None, description="Cluster ID to attach"),
    cluster_name: Optional[str] = Field(default=None, description="Cluster name to attach"),
    max_concurrency: Optional[int] = Field(default=None, ge=0, description="Maximum concurrent runs"),
    conf: Optional[List[str]] = Field(default=None, description="Spark conf key-value pairs"),
    packages: Optional[List[str]] = Field(default=None, description="List of Spark packages"),
    jars: Optional[List[str]] = Field(default=None, description="List of jar files"),
    files: Optional[List[str]] = Field(default=None, description="List of file paths"),
    driver_memory: Optional[str] = Field(default=None, description="Driver memory"),
    executor_memory: Optional[str] = Field(default=None, description="Executor memory"),
    driver_cores: Optional[int] = Field(default=None, ge=1, description="Driver cores"),
    executor_cores: Optional[int] = Field(default=None, ge=1, description="Cores per executor"),
    num_executors: Optional[int] = Field(default=None, ge=1, description="Number of executors"),
    total_executor_cores: Optional[int] = Field(default=None, ge=1, description="Total executor cores"),
    should_append_params: Optional[bool] = Field(
        default=None, description="Append notebook Spark configuration to the cluster-level configuration"),
    detach_cluster: bool = Field(
        default=False,
        description=(
            "Set True to detach the notebook from its cluster, leaving it unattached. "
            "Cannot be combined with cluster_id or cluster_name; to move a notebook to "
            "a different cluster, just pass the new one."
        ),
    ),
) -> str:
    """Edit a notebook configuration"""
    try:
        if notebook_id is None and not current_notebook_name:
            return "Error: Either notebook_id or current_notebook_name is required."
        # `confirmed` rather than a truth test: an unset Field default arrives as
        # a FieldInfo on a direct Python call, and a client may send the string
        # "false" — both are truthy, and either would detach a cluster nobody
        # asked to detach.
        detach = confirmed(detach_cluster)
        # Normalised because the conflict check has to hold on a direct Python
        # call too, where an unset Field arrives as a truthy FieldInfo and would
        # read as "a cluster was passed".
        cluster_id, cluster_name = opt(cluster_id), opt(cluster_name)
        if detach and (cluster_id is not None or cluster_name):
            return (
                "Error: detach_cluster cannot be combined with cluster_id or "
                "cluster_name. HINT: pass detach_cluster=True alone to unattach the "
                "notebook, or pass only the new cluster to move it."
            )
        body = {
            "notebook_name": notebook_name, "cluster_id": cluster_id,
            "cluster_name": cluster_name, "max_concurrency": max_concurrency,
            "conf": conf, "packages": packages, "jars": jars, "files": files,
            "driver_memory": driver_memory, "executor_memory": executor_memory,
            "driver_cores": driver_cores, "executor_cores": executor_cores,
            "num_executors": num_executors, "total_executor_cores": total_executor_cores,
            "should_append_params": should_append_params,
        }
        body = {k: v for k, v in body.items() if v is not None}
        # Detaching is the one edit whose value *is* null, so it has to be put
        # back after the None filter strips it.
        if detach:
            body["cluster_id"] = None
        if not body:
            return "Error: Provide at least one field to update."
        async with YeeduClient() as client:
            data = await client.put(
                f"/api/v1/workspace/{workspace_id}/notebook",
                params=_ident(notebook_id, current_notebook_name), json=body)
        if detach:
            return (
                "Notebook detached from its cluster. It cannot be started until a "
                f"cluster is attached again.\n{_as_json(data)}"
            )
        return f"Notebook updated successfully: {_as_json(data)}"
    except Exception as e:
        return f"Error editing notebook: {str(e)}. HINT: Ensure the notebook exists and cluster details are valid."


@mcp.tool(
    description="Enables or disables a notebook by notebook_id or notebook_name. action must be 'enable' or 'disable'. Disabling hides the notebook from active listings.",
    annotations={"idempotentHint": True}
)
async def set_notebook_state(
    workspace_id: int = Field(description="Workspace ID containing the notebook"),
    action: str = Field(description="Action: enable or disable"),
    notebook_id: Optional[int] = Field(default=None, description="Notebook ID"),
    notebook_name: Optional[str] = Field(
        default=None, description="Notebook name (if notebook_id not provided)"),
) -> str:
    """Enable or disable a notebook"""
    try:
        action = action.lower()
        if action not in ("enable", "disable"):
            return f"Error: Invalid action '{action}'. Must be: enable, disable."
        if notebook_id is None and not notebook_name:
            return "Error: Either notebook_id or notebook_name is required."
        async with YeeduClient() as client:
            data = await client.put(
                f"/api/v1/workspace/{workspace_id}/notebook/{action}",
                params=_ident(notebook_id, notebook_name))
        return f"Notebook {action}d successfully: {_as_json(data)}"
    except Exception as e:
        return f"Error trying to {action} notebook: {str(e)}. HINT: Ensure the notebook exists in this workspace."


@mcp.tool(
    description="Clones a notebook into a new notebook (same configuration and content) by notebook_id or notebook_name. Optional clone_file_path sets the directory of the new notebook file. Returns the new notebook details."
)
async def clone_notebook(
    workspace_id: int = Field(description="Workspace ID containing the notebook"),
    new_notebook_name: str = Field(min_length=1, description="Name of the cloned notebook"),
    notebook_id: Optional[int] = Field(default=None, description="ID of the notebook to clone"),
    notebook_name: Optional[str] = Field(
        default=None, description="Name of the notebook to clone (if notebook_id not provided)"),
    clone_file_path: Optional[str] = Field(
        default=None, description="Directory path for the cloned notebook file"),
) -> str:
    """Clone a notebook"""
    try:
        if notebook_id is None and not notebook_name:
            return "Error: Either notebook_id or notebook_name is required."
        params = _ident(notebook_id, notebook_name)
        params["new_notebook_name"] = new_notebook_name
        if clone_file_path:
            params["clone_file_path"] = clone_file_path
        async with YeeduClient() as client:
            data = await client.post(
                f"/api/v1/workspace/{workspace_id}/notebook/clone", params=params)
        return f"Notebook cloned successfully: {_as_json(data)}"
    except Exception as e:
        return f"Error cloning notebook: {str(e)}. HINT: Ensure new_notebook_name is unique in the workspace."


@mcp.tool(
    description="Lists or searches notebook runs in a workspace with optional filters (notebook name/IDs, run status, cluster IDs, language, background runs, active only). Returns a table: run_id, notebook_id, notebook_name, status, cluster, created_by with pagination.",
    annotations={"readOnlyHint": True}
)
async def list_notebook_runs(
    workspace_id: int = Field(description="Workspace ID containing the notebook runs"),
    notebook_name: Optional[str] = Field(
        default=None, min_length=1, description="Name of the notebook to search runs for"),
    notebook_ids: Optional[List[int]] = Field(
        default=None, description="Set of notebook IDs to filter on"),
    run_status: Optional[str] = Field(
        default=None, description="Filter by run status: SUBMITTED, RUNNING, DONE, ERROR, TERMINATED, STOPPING, STOPPED"),
    cluster_ids: Optional[List[int]] = Field(
        default=None, description="Set of cluster instance IDs to filter on"),
    job_type_langs: Optional[List[str]] = Field(
        default=None, description="Filter by languages: Python3, Scala, SQL"),
    is_background: Optional[bool] = Field(
        default=None, description="Filter background runs"),
    is_active: Optional[bool] = Field(
        default=None, description="True=only active (not finished) runs"),
    limit: int = Field(default=20, ge=1, le=100, description="Number of runs to retrieve"),
    page: int = Field(default=1, ge=1, description="Page number to retrieve"),
) -> str:
    """List/search notebook runs"""
    try:
        params = {"pageNumber": page, "limit": limit}
        if notebook_ids:
            params["notebook_ids"] = notebook_ids
        if run_status:
            params["run_status"] = run_status
        if cluster_ids:
            params["cluster_ids"] = cluster_ids
        if job_type_langs:
            params["job_type_langs"] = job_type_langs
        if isinstance(is_background, bool):
            params["is_background"] = str(is_background).lower()
        if isinstance(is_active, bool):
            params["isActive"] = str(is_active).lower()

        async with YeeduClient() as client:
            if notebook_name:
                params["notebook_name"] = notebook_name
                data = await client.get(
                    f"/api/v1/workspace/{workspace_id}/notebook/runs/search", params=params)
            else:
                data = await client.get(
                    f"/api/v1/workspace/{workspace_id}/notebook/runs", params=params)

        if not data or "data" not in data:
            return f"No notebook runs found for workspace ID {workspace_id} or error in API response."

        rows = []
        for run in data["data"]:
            # Run rows nest the notebook and cluster details under notebook_conf
            conf = run.get("notebook_conf") or {}
            cluster = conf.get("cluster_info") or run.get("cluster_info") or {}
            rows.append([
                run.get("run_id", "N/A"),
                conf.get("notebook_id", run.get("notebook_id", "N/A")),
                conf.get("notebook_name", run.get("notebook_name", "N/A")),
                run.get("run_status", run.get("status", "N/A")),
                cluster.get("name", run.get("cluster_name", "N/A")),
                (run.get("created_by") or {}).get("username", "N/A"),
            ])
        table = serialize_table(rows, headers=[
            "run_id", "notebook_id", "notebook_name", "status", "cluster_name", "created_by"])
        pagination = data.get("pagination") or {}
        if pagination:
            table += f"\n{_as_json(pagination)}"
        return table

    except Exception as e:
        return f"Error listing notebook runs: {str(e)}. HINT: Ensure workspace_id is valid."


@mcp.tool(
    description="Gets the details and status of a specific notebook run by run_id (not notebook_id). Returns the run details as JSON.",
    annotations={"readOnlyHint": True}
)
async def get_notebook_run(
    workspace_id: int = Field(description="Workspace ID containing the notebook run"),
    run_id: int = Field(description="Notebook run ID"),
) -> str:
    """Get notebook run details/status"""
    try:
        async with YeeduClient() as client:
            data = await client.get(
                f"/api/v1/workspace/{workspace_id}/notebook/run/{run_id}")
        return _as_json(data)
    except Exception as e:
        return f"Error getting notebook run: {str(e)}. HINT: Ensure run_id is a notebook run ID in this workspace."


@mcp.tool(
    description=(
        "Stops (kills) a running notebook run by run_id (not notebook_id). This "
        "ends the notebook session and its kernel; unsaved cell state is lost. "
        "Requires confirm=True: called without it, the tool stops nothing and "
        "returns the run and the notebook it belongs to, so the user can confirm "
        "it is the right session before its in-memory state is discarded."
    ),
    annotations={"destructiveHint": True}
)
async def stop_notebook_run(
    workspace_id: int = Field(description="Workspace ID containing the notebook run"),
    run_id: int = Field(description="Notebook run ID to stop"),
    confirm: bool = Field(
        default=False,
        description=(
            "Must be True to stop the run. Set it only after the user has seen "
            "this specific notebook run."
        ),
    ),
) -> str:
    """Stop a notebook run"""
    try:
        if not confirmed(confirm):
            record, status = await notebook_run_blast_radius(workspace_id, run_id)
            if status and status in TERMINAL_RUN_STATUSES:
                return (f"Notebook run {run_id} is already {status}, so there is "
                        f"nothing to stop.")
            return confirmation_required(
                "Notebook run",
                f"run_id={run_id}",
                "stop_notebook_run",
                action="stop",
                record=record,
                impact=(
                    "This ends the notebook session and kills its kernel. Every "
                    "variable and DataFrame held in memory is lost, along with any "
                    "cell output not already saved, and a cell executing now is "
                    "cut off. The notebook file itself is untouched and can be run "
                    "again."
                ),
                retry=f"workspace_id={workspace_id}, run_id={run_id}",
                include_action=False,
            )

        async with YeeduClient() as client:
            data = await client.post(
                f"/api/v1/workspace/{workspace_id}/notebook/run/kill/{run_id}")
        return f"Notebook run stop requested: {_as_json(data)}"
    except Exception as e:
        return f"Error stopping notebook run: {str(e)}. HINT: Ensure the run exists and is not already finished."


@mcp.tool(
    description="Retrieves the last N lines of STDOUT or STDERR logs for a notebook run. Returns raw log text.",
    annotations={"readOnlyHint": True}
)
async def get_notebook_run_logs(
    workspace_id: int = Field(description="Workspace ID containing the notebook run"),
    run_id: int = Field(description="Notebook run ID"),
    log_type: str = Field(description="Type of logs to retrieve: STDOUT or STDERR"),
    last_n_lines: int = Field(
        default=100, ge=1, le=1000, description="Number of lines to retrieve from the end of the file"),
) -> str:
    """Retrieve notebook run logs"""
    try:
        async with YeeduClient() as client:
            data = await client.get(
                f"/api/v1/workspace/{workspace_id}/notebook/run/{run_id}/log/{log_type.lower()}",
                params={"last_n_lines": last_n_lines},
                headers={"Accept": "text/plain"},
            )
        if not data:
            return f"No {log_type} logs available for notebook run {run_id}."
        if isinstance(data, dict):
            for key in ("last_n_lines", "output", "logs", "log"):
                if isinstance(data.get(key), str):
                    return scrub_log_secrets(data[key])
        return scrub_log_secrets(_as_json(data))
    except Exception as e:
        return f"Error getting notebook logs: {str(e)}. HINT: Verify that log_type is STDOUT or STDERR and the run has started."


@mcp.tool(
    description="Gets the kernel status of a notebook run by run_id (not notebook_id).",
    annotations={"readOnlyHint": True}
)
async def get_notebook_kernel_status(
    workspace_id: int = Field(description="Workspace ID containing the notebook run"),
    run_id: int = Field(description="Notebook run ID"),
) -> str:
    """Get notebook kernel status"""
    try:
        async with YeeduClient() as client:
            data = await client.get(
                f"/api/v1/workspace/{workspace_id}/notebook/run/{run_id}/kernel/status")
        return f"Notebook kernel status: {_as_json(data)}"
    except Exception as e:
        return f"Error getting notebook kernel status: {str(e)}. HINT: The kernel must have been started for this run (start_notebook_kernel)."


@mcp.tool(
    description=(
        "Interrupts or restarts the kernel of a notebook run by run_id (not "
        "notebook_id). action must be 'interrupt' (stop the currently executing "
        "cell) or 'restart' (restart the kernel; in-memory variables are lost). "
        "restart requires confirm=True and returns the run for review when called "
        "without it; interrupt is not gated, because stopping one cell is the "
        "ordinary way to recover a stuck notebook and keeps all session state."
    )
)
async def notebook_kernel_action(
    workspace_id: int = Field(description="Workspace ID containing the notebook run"),
    run_id: int = Field(description="Notebook run ID"),
    action: str = Field(description="Action: interrupt or restart"),
    confirm: bool = Field(
        default=False,
        description=(
            "Must be True for action='restart'. Set it only after the user has "
            "seen this specific notebook run. Not needed for interrupt."
        ),
    ),
) -> str:
    """Interrupt or restart a notebook kernel"""
    try:
        action = action.lower()
        if action not in ("interrupt", "restart"):
            return f"Error: Invalid action '{action}'. Must be: interrupt, restart."

        # Only restart is gated. Interrupt stops the running cell and leaves
        # every variable in place, so requiring confirmation for it would add
        # friction to the standard remedy for a wedged notebook.
        if action == "restart" and not confirmed(confirm):
            record, status = await notebook_run_blast_radius(workspace_id, run_id)
            # A run that is over has no kernel. Asking someone to approve the
            # loss of session state that ended when the run did invites them to
            # confirm a call whose only outcome is an error.
            if status and status in TERMINAL_RUN_STATUSES:
                return (
                    f"Notebook run {run_id} is already {status}, so there is no "
                    f"live kernel to restart and no session state left to lose."
                    + (f"\n\n{record}" if record else "")
                    + "\n\nTo work in this notebook again, start a new run "
                      "with start_notebook."
                )
            return confirmation_required(
                "Notebook kernel for",
                f"run_id={run_id}",
                "notebook_kernel_action",
                action="restart",
                record=record,
                impact=(
                    "Restarting discards every variable, DataFrame and cached "
                    "result held in the kernel, so the notebook has to be re-run "
                    "from the top to get back to its current state. Saved cell "
                    "output and the notebook file are untouched. To stop a single "
                    "stuck cell without losing session state, use "
                    "action='interrupt' instead."
                ),
                retry=f"workspace_id={workspace_id}, run_id={run_id}",
            )
        async with YeeduClient() as client:
            data = await client.post(
                f"/api/v1/workspace/{workspace_id}/notebook/run/{run_id}/kernel/{action}")
        return f"Notebook kernel {action} requested: {_as_json(data)}"
    except Exception as e:
        return f"Error trying to {action} notebook kernel: {str(e)}. HINT: The notebook run must be RUNNING with a started kernel."


_MAX_OUTPUT_CHARS = 20000
_MAX_NOTEBOOK_BYTES = 30 * 1024 * 1024


def _ws_ssl_context(ws_url: str):
    """TLS settings for the kernel websocket, honouring the server's SSL_VERIFY_YEEDU setting."""
    if not ws_url.startswith("wss://"):
        return None
    if SSL_VERIFY_YEEDU is False:
        context = ssl.create_default_context()
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        return context
    if isinstance(SSL_VERIFY_YEEDU, str):
        return ssl.create_default_context(cafile=SSL_VERIFY_YEEDU)
    return ssl.create_default_context()


_CONNECTABLE_KERNEL_STATES = ("idle", "busy", "starting")


async def _wait_for_kernel(client, workspace_id: int, run_id: int, timeout_sec: int = 90) -> str:
    """Start the kernel if needed and wait until it can be connected to. Returns the last status.

    A kernel that has been launched reports "starting" until a client connects to its
    websocket, and this server is that client - so "starting" is a state to connect in,
    not one to wait out. Waiting for "idle" first would deadlock: the status cannot leave
    "starting" while nothing connects. The kernel buffers the execute request if its Spark
    session is still coming up, and a kernel that never comes up is caught by the caller's
    own timeout instead.
    """
    base = f"/api/v1/workspace/{workspace_id}/notebook/run/{run_id}/kernel"
    await client.post(f"{base}/startOrGetStatus")
    status = "unknown"
    for _ in range(max(1, timeout_sec // 3)):
        info = await client.get(f"{base}/status")
        info = info if isinstance(info, dict) else {}
        status = str(info.get("kernel_status") or info.get("execution_state")
                     or info.get("status") or "unknown").lower()
        if status in _CONNECTABLE_KERNEL_STATES:
            return status
        await asyncio.sleep(3)
    return status


def _kernel_ws_url(token: str, workspace_id: int, run_id: int) -> str:
    """Websocket URL for a notebook run's kernel (the session token is part of the path)."""
    return (
        f"{YEEDU_API_BASE_URL.rstrip('/')}/api/v1/workspace/{workspace_id}"
        f"/notebook/run/{run_id}/kernel/ws/yeedu_session/{token}"
    ).replace("https://", "wss://", 1).replace("http://", "ws://", 1)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _run_time_label(start_time: str, end_time: str) -> str:
    """Human-readable cell run time, matching the format the Yeedu UI expects."""
    try:
        if not start_time or not end_time:
            return ""
        start_dt = datetime.fromisoformat(start_time.replace("Z", "+00:00"))
        end_dt = datetime.fromisoformat(end_time.replace("Z", "+00:00"))
        total = (end_dt - start_dt).total_seconds()
        if total < 0:
            return ""
        hours, minutes = int(total // 3600), int((total % 3600) // 60)
        seconds, millis = int(total % 60), int((total - int(total)) * 1000)
        if hours >= 1:
            return f"{hours}h {minutes}m {seconds}s"
        if minutes >= 1:
            return f"{minutes}m {seconds}s"
        if seconds >= 1:
            return f"{seconds}s {millis}ms"
        return f"{millis}ms"
    except Exception:
        return ""


def _execute_request(code: str, session_id: str, msg_id: str) -> str:
    """A Jupyter execute_request for the kernel's shell channel."""
    return json.dumps({
        "header": {
            "msg_type": "execute_request",
            "msg_id": msg_id,
            "username": "yeedu-mcp",
            "session": session_id,
            "date": _now_iso(),
            "version": "5.3",
        },
        "metadata": {},
        "content": {
            "code": code, "silent": False, "store_history": True,
            "user_expressions": {}, "allow_stdin": False, "stop_on_error": True,
        },
        "buffers": [],
        "parent_header": {},
        "channel": "shell",
    })


async def _collect_outputs(ws, msg_id: str):
    """Collect one execute_request's outputs until the kernel returns to idle.

    Returns (outputs, error, reply_status); outputs use Yeedu's notebook cell
    output shape so they can be saved back into the notebook unchanged.
    """
    outputs: List[dict] = []
    error: Optional[str] = None
    reply_status: Optional[str] = None
    while True:
        msg = json.loads(await ws.recv())
        if (msg.get("parent_header") or {}).get("msg_id") != msg_id:
            continue
        msg_type = msg.get("msg_type", "")
        content = msg.get("content") or {}
        if msg_type == "stream":
            outputs.append({"output_type": "text", "Celloutput": content.get("text", "")})
        elif msg_type in ("execute_result", "display_data"):
            data = content.get("data") or {}
            image = data.get("image/png")
            if image:
                outputs.append({"output_type": "image",
                                "Celloutput": f"data:image/png;base64,{image}"})
            text = data.get("text/plain")
            if text:
                outputs.append({"output_type": "text", "Celloutput": text})
        elif msg_type == "error":
            error = f"{content.get('ename', '')}: {content.get('evalue', '')}".strip(": ")
            outputs.append({"output_type": "text",
                            "Celloutput": "\n".join(content.get("traceback") or [])})
        elif msg_type == "execute_reply":
            reply_status = content.get("status")
        elif msg_type == "status" and content.get("execution_state") == "idle":
            return outputs, error, reply_status


def _outputs_as_text(outputs: List[dict]) -> str:
    parts = []
    for out in outputs:
        if out.get("output_type") == "image":
            parts.append("[image output - view in Yeedu UI]\n")
        else:
            parts.append(out.get("Celloutput", ""))
    return "".join(parts)


def _truncate(text: str, limit: int = _MAX_OUTPUT_CHARS) -> str:
    return text if len(text) <= limit else text[:limit] + "\n...[output truncated]"


def _fit_notebook_size(notebook: dict) -> bool:
    """Drop outputs from the end until the notebook fits Yeedu's 30MB save limit."""
    def size() -> int:
        return len(json.dumps(notebook, default=str).encode("utf-8"))
    if size() <= _MAX_NOTEBOOK_BYTES:
        return False
    for cell in reversed(notebook.get("cells") or []):
        while cell.get("outputs"):
            cell["outputs"].pop()
            if not cell["outputs"]:
                cell["outputs"] = [{"output_type": "text",
                                    "Celloutput": "Output removed to comply with the 30MB notebook limit"}]
            if size() <= _MAX_NOTEBOOK_BYTES:
                return True
            if cell["outputs"] and cell["outputs"][0].get("Celloutput", "").startswith("Output removed"):
                cell["outputs"] = []
                break
    return True


@mcp.tool(
    description="Executes Python/Scala/SQL code (matching the notebook language) in the kernel of a RUNNING notebook run and returns its output (stdout/stderr, results, errors). The kernel is started automatically if needed. run_id is the notebook run ID from start_notebook, not the notebook_id. State persists in the kernel between calls. This runs ad-hoc code and does NOT change the notebook file; use run_notebook_cells to execute the notebook's own cells and save their outputs. Output is truncated to 20000 characters."
)
async def execute_notebook_code(
    workspace_id: int = Field(description="Workspace ID containing the notebook run"),
    run_id: int = Field(description="Notebook run ID (must be RUNNING)"),
    code: str = Field(min_length=1, description="Code to execute in the notebook kernel"),
    timeout_sec: int = Field(
        default=120, ge=5, le=1800, description="Seconds to wait for the code to finish"),
) -> str:
    """Execute ad-hoc code in a notebook run's kernel and return the output"""
    token = None
    try:
        async with YeeduClient() as client:
            token = client.token
            status = await _wait_for_kernel(client, workspace_id, run_id)
            if status not in _CONNECTABLE_KERNEL_STATES:
                return (f"Error: kernel of notebook run {run_id} is in state {status}, which cannot be "
                        "connected to. HINT: Check the run with get_notebook_run - if it is RUNNING, "
                        "restart the kernel with notebook_kernel_action 'restart'.")
            # Registers the websocket proxy for this run/session token
            await client.get(
                f"/api/v1/workspace/{workspace_id}/notebook/run/{run_id}/kernel/ws",
                params={"yeedu_session": token})

        msg_id = str(uuid.uuid4())
        ws_url = _kernel_ws_url(token, workspace_id, run_id)
        async with websockets.connect(
            ws_url, ssl=_ws_ssl_context(ws_url), max_size=None, open_timeout=30
        ) as ws:
            await ws.send(_execute_request(code, str(uuid.uuid4()), msg_id))
            outputs, error, reply_status = await asyncio.wait_for(
                _collect_outputs(ws, msg_id), timeout=timeout_sec)

        text = _truncate(_outputs_as_text(outputs))
        header = f"Execution {'failed: ' + error if error else 'finished (' + str(reply_status or 'ok') + ')'}"
        return f"{header}\n{text}" if text else header

    except asyncio.TimeoutError:
        return (f"Error: code did not finish within {timeout_sec}s. It may still be running in the kernel; "
                "use notebook_kernel_action with 'interrupt' to stop it.")
    except Exception as e:
        # The session token is part of the websocket URL; never echo it back
        message = str(e).replace(token, "***") if token else str(e)
        return f"Error executing notebook code: {message}. HINT: The notebook run must be RUNNING with a started kernel."


async def _save_notebook_outputs(client, workspace_id: int, notebook_id: int, run_id: int,
                                 notebook_file_id: int, notebook: dict,
                                 is_background: bool) -> str:
    """Persist cell outputs into the notebook.

    Background runs use the notebook update endpoint; it rejects interactive runs,
    so those are saved by writing the notebook file back in place.
    """
    for cell in notebook.get("cells") or []:
        for out in cell.get("outputs") or []:
            out.pop("msg_id", None)
            out.setdefault("output_type", "text")
    suffix = " (some outputs trimmed for the 30MB limit)" if _fit_notebook_size(notebook) else ""

    if is_background:
        await client.post(
            f"/api/v1/workspace/{workspace_id}/notebook/{notebook_id}/update",
            params={"run_id": run_id}, json=notebook)
        return "outputs saved to the notebook" + suffix

    listing = await client.get(
        "/api/v1/workspace/files",
        params={"workspace_id": workspace_id, "file_id": notebook_file_id})
    entries = (listing or {}).get("data") or []
    full_path = entries[0].get("full_file_path") if entries else None
    if not full_path:
        raise RuntimeError(
            f"could not resolve the workspace path of notebook file {notebook_file_id}")
    path = full_path.split("file:///files", 1)[-1] if "file:///files" in full_path else full_path
    if not path.startswith("/"):
        path = "/" + path

    content = json.dumps(notebook, indent=1, default=str)
    await client.post(
        "/api/v1/workspace/files",
        params={"workspace_id": workspace_id, "path": path,
                "is_dir": "false", "overwrite": "true"},
        headers={"x-file-size": str(len(content.encode("utf-8"))),
                 "Content-Type": "application/octet-stream"},
        data=content)
    return f"outputs saved to {path}" + suffix


@mcp.tool(
    description="Executes the notebook's own code cells in order in the kernel of a RUNNING notebook run, stopping at the first cell that fails, and saves each cell's output back into the notebook so the outputs are visible in the Yeedu UI. run_id is the notebook run ID from start_notebook, not the notebook_id. Markdown and empty cells are skipped. Returns a per-cell summary of outputs and errors."
)
async def run_notebook_cells(
    workspace_id: int = Field(description="Workspace ID containing the notebook run"),
    run_id: int = Field(description="Notebook run ID (must be RUNNING)"),
    timeout_sec: int = Field(
        default=600, ge=5, le=3600,
        description="Seconds to wait for all cells together"),
    save_outputs: bool = Field(
        default=True,
        description="Save the cell outputs back into the notebook (visible in the Yeedu UI)"),
) -> str:
    """Execute all code cells of a notebook run's notebook and persist their outputs"""
    token = None
    try:
        async with YeeduClient() as client:
            token = client.token
            run = await client.get(
                f"/api/v1/workspace/{workspace_id}/notebook/run/{run_id}")
            run = run if isinstance(run, dict) else {}
            conf = run.get("notebook_conf") or {}
            notebook_id = conf.get("notebook_id")
            language = str((conf.get("notebook_job_type") or {}).get("language") or "")
            run_status = run.get("run_status")
            is_background = bool(run.get("is_background"))
            if not notebook_id:
                return f"Error: could not determine the notebook_id for run {run_id}. HINT: Check the run with get_notebook_run."
            if run_status != "RUNNING":
                return f"Error: notebook run {run_id} is in state {run_status}, not RUNNING. HINT: Start a run with start_notebook and retry."

            status = await _wait_for_kernel(client, workspace_id, run_id)
            if status not in _CONNECTABLE_KERNEL_STATES:
                return (f"Error: kernel of notebook run {run_id} is in state {status}, which cannot be "
                        "connected to. HINT: Restart it with notebook_kernel_action 'restart'.")

            # The notebook/run/download endpoint only serves batch runs, so read the
            # notebook from its workspace file instead (works for interactive runs too).
            notebook_file_id = conf.get("notebook_file_id")
            if not notebook_file_id:
                return f"Error: could not determine the notebook file for notebook {notebook_id}. HINT: Check the notebook with get_notebook."
            notebook = await client.get(
                "/api/v1/workspace/file/download",
                params={"workspace_id": workspace_id, "file_id": notebook_file_id})
            if isinstance(notebook, bytes):
                notebook = notebook.decode("utf-8", errors="replace")
            if isinstance(notebook, str):
                notebook = json.loads(notebook)
            if not isinstance(notebook, dict):
                return f"Error: unexpected notebook file response for notebook {notebook_id}."

            await client.get(
                f"/api/v1/workspace/{workspace_id}/notebook/run/{run_id}/kernel/ws",
                params={"yeedu_session": token})

        cells = notebook.get("cells") or []
        code_cells = [
            c for c in cells
            if c.get("cell_type", "code") == "code"
            and "".join(c.get("source") or "").strip()
        ]
        if not code_cells:
            return f"Notebook {notebook_id} has no non-empty code cells to execute."

        session_id = str(uuid.uuid4())
        ws_url = _kernel_ws_url(token, workspace_id, run_id)
        lines: List[str] = []
        failed_at = None
        timed_out = False
        executed = 0
        deadline = asyncio.get_event_loop().time() + timeout_sec

        async with websockets.connect(
            ws_url, ssl=_ws_ssl_context(ws_url), max_size=None, open_timeout=30
        ) as ws:
            for number, cell in enumerate(code_cells, start=1):
                remaining = deadline - asyncio.get_event_loop().time()
                if remaining <= 0:
                    timed_out = True
                    break
                code = "".join(cell.get("source") or "")
                if language.upper() == "SQL":
                    code = f"%%sql\n{code}"
                msg_id = cell.get("cell_uuid") or str(uuid.uuid4())
                cell["cell_uuid"] = msg_id

                start_time = _now_iso()
                await ws.send(_execute_request(code, session_id, msg_id))
                try:
                    outputs, error, reply_status = await asyncio.wait_for(
                        _collect_outputs(ws, msg_id), timeout=remaining)
                except asyncio.TimeoutError:
                    timed_out = True
                    lines.append(f"Cell {number}/{len(code_cells)}: TIMED OUT (still running in the kernel)")
                    break
                end_time = _now_iso()
                executed += 1

                cell["outputs"] = outputs
                metadata = cell.setdefault("metadata", {})
                metadata["startTime"] = start_time
                metadata["endTime"] = end_time
                metadata["lastRunTime"] = _run_time_label(start_time, end_time)

                text = _truncate(_outputs_as_text(outputs).strip(), 2000)
                label = f"Cell {number}/{len(code_cells)}"
                if error:
                    lines.append(f"{label}: FAILED - {error}" + (f"\n{text}" if text else ""))
                    failed_at = number
                    break
                lines.append(f"{label}: ok ({metadata['lastRunTime']})" + (f"\n{text}" if text else ""))
                if reply_status and reply_status != "ok":
                    lines.append(f"{label}: reply status {reply_status}")

        save_note = "outputs not saved (save_outputs=false)"
        if save_outputs:
            try:
                async with YeeduClient() as client:
                    save_note = await _save_notebook_outputs(
                        client, workspace_id, notebook_id, run_id,
                        notebook_file_id, notebook, is_background)
            except Exception as save_error:
                message = str(save_error).replace(token, "***") if token else str(save_error)
                save_note = f"WARNING: cells ran but saving outputs failed: {message}"

        if failed_at:
            headline = (f"Notebook {notebook_id} failed at cell {failed_at} of {len(code_cells)}; "
                        f"remaining cells were not run")
        elif timed_out:
            headline = (f"Notebook {notebook_id} timed out after {timeout_sec}s; "
                        f"{executed} of {len(code_cells)} cells completed")
        else:
            headline = f"Notebook {notebook_id}: all {len(code_cells)} code cells ran successfully"

        return f"{headline} ({save_note})\n\n" + "\n".join(lines)

    except Exception as e:
        message = str(e).replace(token, "***") if token else str(e)
        return f"Error running notebook cells: {message}. HINT: The notebook run must be RUNNING with a started kernel."


# ---------------------------------------------------------------------------
# Notebook widgets
#
# Widgets are the notebook's input parameters: a named control with a default,
# a current value, and for the non-text types a fixed set of choices. They live
# in the notebook file rather than in a table, so `readWidgets` parses them out
# of the .ipynb and an empty set answers HTTP 404 like every other listing.
#
# The listing is a dict keyed by widget name, not an array -- the shape is
# Databricks' dbutils.widgets, with `currentValue` beside a `widgetInfo` and a
# `typedWidgetInfo` that mostly repeat each other. One row per key, reading the
# fields that differ, is the only rendering of it that stays legible.
# ---------------------------------------------------------------------------

_WIDGET_ACTIONS = (
    "list", "get", "create", "edit", "delete", "delete_all",
    "get_value", "set_value",
)

_WIDGET_TYPES = ("text", "dropdown", "multiselect", "combobox")

#: The widget types that are a choice from a list, and so require `choices`.
#: A text widget must not carry them at all.
_CHOICE_TYPES = ("dropdown", "multiselect", "combobox")


def _widget_value_report(widget_name, run_id, data) -> str:
    """Report the value in force for a run, and say where it came from.

    2.11.0 replaced the `{value}` response with `{resolved_value,
    widget_value}`. `resolved_value` is what the run actually sees, after a
    pipeline's parameters have been applied (dagRun conf, then job parameters,
    then task parameters); `widget_value` is the notebook's own stored value,
    and is null when a pipeline parameter won. Reading the old `value` key
    renders N/A on every row, and reading only one of the new keys silently
    reports a value the run is not using -- so both are reported, labelled.
    """
    if not isinstance(data, dict):
        return _as_json(data)

    resolved = data.get("resolved_value")
    stored = data.get("widget_value")
    lines = [f"Widget '{widget_name}' for run {run_id}", "", "field,value"]
    lines.append(f"resolved_value,{'' if resolved is None else resolved}")
    lines.append(f"stored_value,{'' if stored is None else stored}")

    if resolved is None and stored is None:
        lines += [
            "",
            "Neither a pipeline parameter nor a stored value is set, so this "
            "run falls back to the widget's default — read it with "
            "manage_notebook_widget(action='get').",
        ]
    elif stored is None:
        lines += [
            "",
            "The stored value is unset for this run: the resolved value comes "
            "from the pipeline's parameters, not from the notebook.",
        ]
    elif resolved != stored:
        lines += [
            "",
            "A pipeline parameter overrode the notebook's stored value for "
            "this run. The run used resolved_value.",
        ]
    return "\n".join(lines)


def _widget_rows(widgets: dict) -> list:
    """Flatten the name-keyed widget map into one row per widget."""
    rows = []
    for name, widget in (widgets or {}).items():
        info = widget.get("widgetInfo") or {}
        options = info.get("options") or {}
        choices = options.get("choices")
        rows.append([
            name,
            info.get("widgetType", "N/A"),
            info.get("label") if info.get("label") is not None else "",
            info.get("defaultValue", "N/A"),
            widget.get("currentValue", ""),
            "; ".join(str(c) for c in choices) if choices else "",
        ])
    return rows


@mcp.tool(
    description=(
        "Manages the input widgets (parameters) of a notebook, by notebook_id or "
        "notebook_name. action='list' returns a table of every widget: "
        "widget_name, widget_type, label, default_value, current_value, choices. "
        "action='get' reads one widget. action='get_value' reads the value in "
        "force for one run and needs run_id: it reports the resolved value "
        "together with the notebook's own stored value, because a pipeline can "
        "override a widget for the run — a dagRun conf beats a job parameter, "
        "which beats a task parameter, which beats the stored value. When a "
        "pipeline parameter wins, the stored value is reported as unused. "
        "action='set_value' sets the stored value. action='create' adds a widget and "
        "needs widget_name, default_value and widget_type (text, dropdown, "
        "multiselect or combobox); the three choice types also need choices, and "
        "a text widget must not have any. action='edit' changes any of those "
        "fields on an existing widget. action='delete' removes one widget and "
        "action='delete_all' removes every widget in the notebook. Both delete "
        "actions require confirm=True: the first call reports what it would "
        "remove and does nothing, so ask the user before repeating the call with "
        "confirm=True."
    )
)
async def manage_notebook_widget(
    workspace_id: int = Field(description="Workspace ID containing the notebook"),
    action: str = Field(
        description=(
            "list, get, create, edit, delete, delete_all, get_value or set_value"
        )
    ),
    notebook_id: Optional[int] = Field(default=None, description="Notebook ID"),
    notebook_name: Optional[str] = Field(
        default=None, description="Notebook name (if notebook_id not provided)"),
    run_id: Optional[int] = Field(
        default=None,
        description=(
            "Notebook run whose value to read — REQUIRED for "
            "action='get_value'. A widget value is resolved per run, not per "
            "notebook. Ids come from list_notebook_runs."
        ),
    ),
    widget_name: Optional[str] = Field(
        default=None,
        description=(
            "Widget name — required for every action except list and delete_all, "
            "and the new name when creating one"
        ),
    ),
    widget_type: Optional[str] = Field(
        default=None,
        description=(
            "Widget type: text, dropdown, multiselect or combobox. Required on "
            "create."
        ),
    ),
    default_value: Optional[str] = Field(
        default=None,
        description="The widget's default. Required on create.",
    ),
    label: Optional[str] = Field(
        default=None,
        description="Prompt shown beside the widget in the notebook UI",
    ),
    choices: Optional[List[str]] = Field(
        default=None,
        description=(
            "The selectable options, for dropdown, multiselect and combobox "
            "widgets only"
        ),
    ),
    widget_value: Optional[str] = Field(
        default=None,
        description="The value to set, for action='set_value'",
    ),
    confirm: bool = Field(
        default=False,
        description=(
            "Must be True to actually delete a widget or every widget. Leave "
            "unset on the first call."
        ),
    ),
) -> str:
    """List, read, create, edit or delete the input widgets of a notebook."""
    action = (action or "").strip().lower()
    if action not in _WIDGET_ACTIONS:
        return (
            f"Error: unknown action '{action}'. Hint: use one of "
            f"{', '.join(_WIDGET_ACTIONS)}."
        )

    notebook_id = opt(notebook_id)
    notebook_name = opt(notebook_name)
    widget_name = opt(widget_name)
    widget_type = opt(widget_type)
    default_value = opt(default_value)
    label = opt(label)
    choices = opt(choices)
    widget_value = opt(widget_value)
    run_id = opt(run_id)

    if notebook_id is None and not notebook_name:
        return (
            "Error: Either notebook_id or notebook_name is required. Hint: "
            "list_notebooks lists the notebooks in a workspace."
        )

    if action not in ("list", "delete_all") and not widget_name:
        return (
            f"Error: action='{action}' needs widget_name. Hint: "
            "manage_notebook_widget(action='list') shows the widget names."
        )

    if action == "get_value" and run_id is None:
        return (
            "Error: action='get_value' needs run_id. Hint: a widget value is "
            "resolved for a particular run, since a pipeline can override it; "
            "list_notebook_runs has the run ids, and "
            "manage_notebook_widget(action='get') reads the stored value "
            "without a run."
        )

    if action == "set_value" and widget_value is None:
        return (
            "Error: action='set_value' needs widget_value. Hint: pass the value "
            "the notebook should read from this widget."
        )

    if action in ("create", "edit") and widget_type is not None:
        if widget_type not in _WIDGET_TYPES:
            return (
                f"Error: unknown widget_type '{widget_type}'. Hint: valid types "
                f"are {', '.join(_WIDGET_TYPES)}."
            )
        if widget_type in _CHOICE_TYPES and action == "create" and not choices:
            return (
                f"Error: a {widget_type} widget needs choices. Hint: pass the "
                "options the user should pick from."
            )
        if widget_type == "text" and choices:
            return (
                "Error: a text widget cannot have choices. Hint: drop choices, "
                "or use widget_type='dropdown' to offer a fixed set."
            )

    if action == "create":
        missing = [
            name for name, value in (
                ("widget_name", widget_name),
                ("default_value", default_value),
                ("widget_type", widget_type),
            ) if value is None
        ]
        if missing:
            return (
                f"Error: action='create' needs {', '.join(missing)}. Hint: "
                f"widget_type is one of {', '.join(_WIDGET_TYPES)}."
            )

    if action == "edit" and not any(
        v is not None for v in (widget_type, default_value, label, choices)
    ):
        return (
            "Error: action='edit' needs at least one of widget_type, "
            "default_value, label or choices to change. Hint: to change what the "
            "notebook currently reads, use action='set_value' instead."
        )

    target = notebook_name or f"notebook_id {notebook_id}"
    params = _ident(notebook_id, notebook_name)
    base = f"/api/v1/workspace/{workspace_id}/notebook"

    if action in ("delete", "delete_all") and not confirmed(confirm):
        record = None
        try:
            async with YeeduClient() as client:
                data = await client.get(f"{base}/widgets", params=params)
            widgets = (data or {}).get("widgets") or {}
            if action == "delete":
                widgets = {k: v for k, v in widgets.items() if k == widget_name}
            rows = _widget_rows(widgets)
            record = serialize_table(rows, headers=[
                "widget_name", "widget_type", "label", "default_value",
                "current_value", "choices"]) if rows else None
        except Exception:
            record = None
        return confirmation_required(
            "Notebook widget" if action == "delete" else "All notebook widgets",
            widget_name if action == "delete" else f"of {target}",
            "manage_notebook_widget",
            action=action,
            action_label="delete" if action == "delete" else "delete every widget of",
            record=record,
            impact=(
                "any notebook cell reading this widget falls back to no value, so "
                "a run parameterised by it behaves differently"
                if action == "delete" else
                "every cell reading a widget in this notebook loses its input, and "
                "the defaults and current values are not recoverable"
            ),
            retry=(
                f"workspace_id={workspace_id}, "
                + (f"notebook_id={notebook_id}" if notebook_id is not None
                   else f"notebook_name='{notebook_name}'")
                + (f", widget_name='{widget_name}'" if action == "delete" else "")
            ),
        )

    try:
        async with YeeduClient() as client:
            if action == "list":
                try:
                    data = await client.get(f"{base}/widgets", params=params)
                except Exception as exc:
                    # A notebook with no widgets answers 404 rather than an
                    # empty map. The path is fixed and correct, so that is the
                    # answer "none", not a failure to look.
                    if not is_empty_listing(exc):
                        raise
                    return no_rows(
                        "widgets", {"notebook": target},
                        hint=("HINT: add one with "
                              "manage_notebook_widget(action='create')."),
                    )
                rows = _widget_rows((data or {}).get("widgets") or {})
                if not rows:
                    return no_rows("widgets", {"notebook": target})
                return serialize_table(rows, headers=[
                    "widget_name", "widget_type", "label", "default_value",
                    "current_value", "choices"])

            if action == "create":
                body = {
                    "name": widget_name,
                    "default_value": default_value,
                    "widget_type": widget_type,
                }
                if label is not None:
                    body["label"] = label
                if choices:
                    body["choices"] = list(choices)
                data = await client.post(
                    f"{base}/widgets", params=params, json=body)
                return (f"Widget '{widget_name}' created on {target}.\n"
                        f"{_as_json(data)}")

            if action == "edit":
                body = {}
                if widget_type is not None:
                    body["widget_type"] = widget_type
                if default_value is not None:
                    body["default_value"] = default_value
                if label is not None:
                    body["label"] = label
                if choices:
                    body["choices"] = list(choices)
                data = await client.put(
                    f"{base}/widget",
                    params={**params, "widget_name": widget_name}, json=body)
                return (f"Widget '{widget_name}' updated on {target}.\n"
                        f"{_as_json(data)}")

            if action == "get":
                data = await client.get(
                    f"{base}/widget",
                    params={**params, "widget_name": widget_name})
                return _as_json(data)

            if action == "get_value":
                data = await client.get(
                    f"{base}/widget/value",
                    params={**params, "widget_name": widget_name,
                            "run_id": run_id})
                return _widget_value_report(widget_name, run_id, data)

            if action == "set_value":
                data = await client.put(
                    f"{base}/widget/value",
                    params={**params, "widget_name": widget_name},
                    json={"value": widget_value})
                return (f"Widget '{widget_name}' value set on {target}.\n"
                        f"{_as_json(data)}")

            if action == "delete":
                await client.delete(
                    f"{base}/widget",
                    params={**params, "widget_name": widget_name})
                return f"Widget '{widget_name}' deleted from {target}."

            await client.delete(f"{base}/widgets", params=params)
            return f"All widgets deleted from {target}."

    except Exception as e:
        return (
            f"Error managing widgets of {target}: {str(e)}. HINT: Confirm the "
            "notebook exists with list_notebooks and the widget name with "
            "manage_notebook_widget(action='list')."
        )


@mcp.tool(
    description=(
        "Exports one or more notebooks, selected by notebook_ids (or "
        "notebook_id for a single one), up to 100 per call: their "
        "configuration plus the .ipynb files themselves. The export is a zip "
        "archive whenever a notebook has a file, so output_path is normally "
        "required — pass a file or a directory on the machine running this "
        "server. Set strip_outputs=True to leave the cell outputs out of the "
        "exported .ipynb. This is the selective counterpart of "
        "export_workspace. Export by notebook NAME is not supported — resolve "
        "the name with list_notebooks first. The export carries no secret "
        "values — secrets stay referenced by id."
    ),
    annotations={"readOnlyHint": True},
)
async def export_notebook(
    workspace_id: int = Field(description="Workspace ID containing the notebook"),
    notebook_ids: Optional[List[int]] = Field(
        default=None,
        description=(
            "Notebook IDs to export, up to 100 (the configs, not run_ids). Use "
            "this for several notebooks in one archive."
        ),
    ),
    notebook_id: Optional[int] = Field(
        default=None,
        description="A single notebook ID, as a shorthand for notebook_ids"),
    strip_outputs: Optional[bool] = Field(
        default=None,
        description="Leave cell outputs out of the exported .ipynb"),
    output_path: Optional[str] = Field(
        default=None,
        description=(
            "Local file or directory to write the export to, e.g. "
            "/home/user/exports/my_notebook.zip. A directory takes the filename "
            "the server supplies."
        ),
    ),
) -> str:
    """Export one or more notebooks and their files."""
    notebook_ids = opt(notebook_ids)
    notebook_id = opt(notebook_id)
    strip_outputs = opt(strip_outputs)
    output_path = opt(output_path)
    wanted = (list(notebook_ids) if notebook_ids
              else ([notebook_id] if notebook_id is not None else []))
    try:
        if not wanted:
            return (
                "Error: notebook_ids (or notebook_id) is required. Hint: "
                "list_notebooks lists the notebooks in a workspace, with the "
                "id to pass here."
            )
        selector, problem = id_param("notebook_ids", wanted)
        if problem:
            return problem
        subject = (f"notebook {wanted[0]}" if len(wanted) == 1
                   else f"{len(wanted)} notebooks") + (
                       f" from workspace {workspace_id}")
        params: dict = {"notebook_ids": selector}
        if strip_outputs is not None:
            params["strip_outputs"] = str(bool(strip_outputs)).lower()

        content, filename, is_text = await fetch_export(
            f"/api/v1/workspace/{workspace_id}/notebook/export", params)
        return deliver(
            content, filename, is_text, output_path,
            subject=subject,
            fallback_name=(f"{wanted[0]}.zip" if len(wanted) == 1
                           else f"workspace_{workspace_id}_notebooks.zip"),
            inline_hint=(
                "This notebook had no file to archive, so the export is the "
                ".yeedu configuration document alone. Pass output_path to save "
                "it to a file instead."
            ),
        )
    except OSError as e:
        return (
            f"Error writing the export to {output_path}: {str(e)}. HINT: The "
            "path is on the machine running this server; check the directory "
            "exists and is writable."
        )
    except Exception as e:
        return (
            f"Error exporting from workspace {workspace_id}: {str(e)}. HINT: "
            "Confirm every id exists in this workspace with list_notebooks, "
            "and that each is a notebook config id rather than a run_id. The "
            "platform names the ids it could not find."
        )
