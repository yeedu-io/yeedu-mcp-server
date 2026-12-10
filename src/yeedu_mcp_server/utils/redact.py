"""Redaction of credential values that platform log output carries.

A run's log is the one place a failure explains itself, so it is returned
essentially verbatim -- but it is not written with an LLM's context in mind,
and some of it is live credentials. A notebook run's STDERR opens with the
Jupyter server's startup banner, which prints the server's auth token four
times, in plain text and in three URLs. That token is valid for as long as the
run is, so handing it back puts a working credential in the model's context and
in the client transcript -- the one thing `client.py` is structured to avoid
for the API token.

Only assignments of known credential keywords are rewritten. Scrubbing more
than that -- hosts, ports, paths -- would make a log useless for the debugging
it exists for, and a failure to reach a host is exactly the kind of thing a
caller needs to read.
"""

import re

# `\b` would not match ACCESS_KEY inside AWS_ACCESS_KEY, because `_` is a word
# character; and a value is not taken to be a URL, or `TOKEN: http://h/?token=x`
# would swallow the whole URL and leave the line unreadable instead of just
# removing the credential inside it.
_SECRET_ASSIGN = re.compile(
    r"(?<![A-Za-z0-9])"
    r"(token|api[-_]?key|apikey|password|passwd|secret|access[-_]?key)"
    r"(\s*[=:]\s*)"
    r"(?:\"([^\"]+)\"|'([^']+)'|(?!https?://)([^\s,;&\"'<>\])}]+))",
    re.I,
)

_REDACTED = "REDACTED"


def scrub_log_secrets(text: str) -> str:
    """Replace credential values in log text with a placeholder.

    The keyword and the separator are kept, so the line still reads as what it
    was and a caller can see that a token was present without receiving it.
    """
    if not text:
        return text or ""
    return _SECRET_ASSIGN.sub(
        lambda m: f"{m.group(1)}{m.group(2)}{_REDACTED}", text)
