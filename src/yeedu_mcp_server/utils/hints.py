"""Hints chosen from the error, not fixed per call site.

Every tool returns `Error: <e>. HINT: <text>` and SYSTEM_PROMPT tells the agent
to act on the hint before retrying. That only works if the hint matches the
failure. The hints were written per call site, so they describe the *likeliest*
problem with that call -- almost always a wrong id -- and a call that failed for
any other reason sends the agent to re-verify a parameter that was already
correct.

Observed against the live 2.11 platform, all with a hint telling the caller to
check ids that were right:

    cluster_action(start)   409  "The operation: 'INITIATING' is currently in
                                 progress ... Please wait"
    cluster_action(stop)    409  "already in the 'STOPPED' state"
    run_job(runtime_conf)   400  "does not support runtime configurations"
    edit_job                409  "managed by Yeedu's BI connections and cannot
                                 be edited"
    update_cluster(conf)    400  "the provided conf ... is invalid"

What these share is that the platform already said what was wrong. The status
code says what *kind* of answer that is, which is what decides whether retrying
can ever help:

    409  a state conflict -- the call was right, the resource is busy or already
         there. Retrying the same call later can succeed; changing arguments
         cannot.
    400  the request was understood and rejected on its content. The message
         names the field; re-sending it unchanged always fails again.
    403  a permission boundary, not a bad id.
    404  on a listing, nothing exists yet (handled as an empty result); on a
         single read, a genuinely wrong id.

`hint_for` keeps the call site's own hint as the fallback, so no site gets a
worse hint than it has now -- it only speaks up when the status carries
information the static text contradicts.
"""

from typing import Optional

# Phrases the platform uses when the request shape, not the value, is wrong.
# A caller who re-sends the same arguments gets the same rejection, so the hint
# has to say "different mechanism", not "different value".
_UNSUPPORTED = (
    "does not support",
    "cannot be edited",
    "is not supported",
    "not allowed",
    "managed by",
)


def hint_for(exc: Exception, fallback: str) -> str:
    """Return the hint to attach to `exc`, falling back to the site's own.

    `fallback` is the hint the call site would have used. It is returned
    whenever the status code carries nothing more specific, which keeps this a
    strict improvement over a fixed string.
    """
    status: Optional[int] = getattr(exc, "status_code", None)
    message = str(exc)
    lowered = message.lower()

    if status == 409:
        return (
            "The platform rejected this because of the resource's current "
            "state, not because of a parameter -- the message above says which "
            "state. Do not change the arguments or re-verify the ids. If it "
            "names an operation in progress, wait for it to finish and repeat "
            "the same call; if it says the resource is already in the state "
            "asked for, there is nothing to do."
        )

    if status == 400 and any(p in lowered for p in _UNSUPPORTED):
        return (
            "The request was understood and refused on its content: the "
            "message above names what this resource or job type will not "
            "accept. Re-sending the same call cannot succeed -- a different "
            "mechanism is needed, not a different value."
        )

    if status == 400:
        return (
            "The platform validated this request and rejected a field the "
            "message above names. Read that field's accepted form before "
            "retrying; the ids are not the problem. "
            f"{fallback}"
        )

    if status == 403:
        return (
            "This is a permission boundary, not a bad id: the resource exists "
            "and the call was well-formed. Check the caller's roles with "
            "get_user_roles, or have someone with the right role perform it. "
            "Retrying unchanged will fail the same way."
        )

    return fallback
