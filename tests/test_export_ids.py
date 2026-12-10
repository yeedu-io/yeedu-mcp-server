"""The export id arrays, which 2.11.0 made the only way to select an export.

2.11.0 removed the single `job_conf_id`/`job_name` and
`notebook_id`/`notebook_name` selectors in favour of `job_ids` /
`notebook_ids`, declared `explode: false` and capped at 100. Both halves of
that are easy to get wrong in a way no offline test would otherwise catch: an
HTTP client handed a Python list sends repeated keys, which is `explode: true`
and is rejected outright, and a caller exporting a large workspace loses the
whole request to a 400 rather than being told to split it.
"""

from yeedu_mcp_server.utils.export import ID_CAP, id_param


def test_ids_are_comma_joined_not_repeated():
    """`explode: false` means one parameter carrying a comma-joined list. A
    list passed through to the HTTP client becomes job_ids=1&job_ids=2, which
    the validator rejects."""
    value, problem = id_param("job_ids", [1801746, 1801747])
    assert problem is None
    assert value == "1801746,1801747"


def test_a_single_id_is_still_a_list_of_one():
    value, problem = id_param("job_ids", [1801746])
    assert (value, problem) == ("1801746", None)


def test_order_is_preserved_and_duplicates_dropped():
    """A duplicate id is the caller's slip, not a reason to fail: the export
    of one job twice is the export of one job."""
    value, problem = id_param("notebook_ids", [3, 1, 3, 2, 1])
    assert (value, problem) == ("3,1,2", None)


def test_the_cap_says_how_many_calls_to_make():
    value, problem = id_param("job_ids", range(1, ID_CAP + 2))
    assert value is None
    assert f"at most {ID_CAP}" in problem
    assert "2 calls" in problem


def test_exactly_the_cap_is_allowed():
    value, problem = id_param("job_ids", range(1, ID_CAP + 1))
    assert problem is None
    assert value.count(",") == ID_CAP - 1


def test_a_name_is_rejected_with_the_reason():
    """Export by name is gone in 2.11.0, so a name reaching this helper is a
    caller still working from the old contract. Say so, rather than sending it
    and reporting the platform's 400."""
    value, problem = id_param("job_ids", ["mcp-runsql-probe"])
    assert value is None
    assert "not one" in problem and "ids, not names" in problem


def test_an_empty_selection_is_not_a_whole_workspace_export():
    """An empty list must not fall through to exporting everything."""
    value, problem = id_param("job_ids", [])
    assert value is None
    assert "nothing to export" in problem
