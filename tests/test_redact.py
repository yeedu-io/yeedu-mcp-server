"""The log scrubber: a run's log carries live credentials.

The banner shape below is the real one from a notebook run's STDERR on a live
2.11 deployment -- the Jupyter server prints its auth token four times, and
that token is valid for as long as the run is. The token value here is
synthetic: the captured one was a working credential and does not belong in a
committed file.
"""

from yeedu_mcp_server.utils.redact import scrub_log_secrets

_FAKE = "f" * 48

_LIVE_BANNER = f"""[I 2026-12-10 10:20:23.236 ServerApp] Jupyter Server 2.17.0 is running at:
[I 2026-12-10 10:20:23.236 ServerApp] http://10.0.0.1:9090/tree?token={_FAKE}
[I 2026-12-10 10:20:23.236 ServerApp]     http://127.0.0.1:9090/tree?token={_FAKE}
INFO:__main__:Jupyter URL and TOKEN: http://10.0.0.1:9090/?token={_FAKE} and Spark Application ID: local-1796898044310"""


def test_the_jupyter_token_does_not_survive():
    out = scrub_log_secrets(_LIVE_BANNER)
    assert _FAKE not in out
    assert out.count("token=REDACTED") == 3


def test_the_rest_of_the_banner_is_left_alone():
    """A log is returned for debugging; scrubbing it past the credential
    would defeat the only purpose it has."""
    out = scrub_log_secrets(_LIVE_BANNER)
    assert "Jupyter Server 2.17.0 is running at" in out
    assert "local-1796898044310" in out


def test_a_diagnostic_line_is_not_mistaken_for_a_credential():
    """These lines are what identified a real failure's root cause."""
    for line in (
        "ConnectionURL = jdbc:postgresql://db-host:6432/metastore",
        'The specified datastore driver ("org.postgresql.Driver") was not '
        "found in the CLASSPATH.",
        "ConnectionDriverName = org.postgresql.Driver",
    ):
        assert scrub_log_secrets(line) == line


def test_other_credential_spellings():
    for raw, keyword, leak in (
        ("password: pw-placeholder", "password", "pw-placeholder"),
        ('secret="sec-placeholder"', "secret", "sec-placeholder"),
        ("api_key=key-placeholder", "api_key", "key-placeholder"),
        ("AWS_ACCESS_KEY=ak-placeholder", "ACCESS_KEY", "ak-placeholder"),
    ):
        out = scrub_log_secrets(raw)
        assert "REDACTED" in out, raw
        assert keyword in out, raw
        assert leak not in out, raw


def test_empty_and_none_are_safe():
    assert scrub_log_secrets("") == ""
    assert scrub_log_secrets(None) == ""
