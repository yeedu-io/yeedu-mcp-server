"""Fetching a job or notebook export, and putting it where it belongs.

The export endpoints are declared `application/json` in the spec and are not.
`exportWorkspaceZip` in the backend branches on whether the payload carries
notebooks: with none it sets `text/plain` and streams the `.yeedu` JSON
document, and with any it streams a `zip` archive holding that document plus
the `.ipynb` files. So a job export arrives as text and a notebook export
almost always arrives as binary, from endpoints that look identical.

That distinction is the whole reason this module exists. Reading either one
through `client.get` would hand back `response.text` — fine for the job, and a
mojibake transcription of a zip for the notebook, written to disk as a corrupt
archive with no error anywhere. So the bytes are taken raw, and what to do with
them is decided from the content type the server actually sent.
"""

import os
from typing import Any, Dict, Iterable, List, Optional, Tuple

from yeedu_mcp_server.client import YeeduClient

#: The platform's own cap on one export request (2.11.0). Checked here so the
#: caller is told which call to split, rather than losing the whole request to
#: a 400 from `express-openapi-validator`.
ID_CAP = 100


def id_param(label: str, ids: Iterable[int]) -> Tuple[Optional[str], Optional[str]]:
    """Render an export id array as the one spelling the endpoint accepts.

    2.11.0 replaced the single `job_conf_id`/`job_name` selectors with
    `job_ids` / `notebook_ids` arrays, declared `explode: false`. An HTTP
    client sending a Python list produces repeated keys (`job_ids=1&job_ids=2`),
    which is `explode: true` and is rejected -- so the ids are joined here
    instead. Returns (value, error); exactly one is not None.
    """
    seen: List[int] = []
    for raw in ids:
        try:
            value = int(raw)
        except (TypeError, ValueError):
            return None, (
                f"Error: {label} must be whole numbers, and {raw!r} is not one. "
                f"HINT: {label} takes definition ids, not names."
            )
        if value not in seen:
            seen.append(value)
    if not seen:
        return None, f"Error: {label} is empty, so there is nothing to export."
    if len(seen) > ID_CAP:
        return None, (
            f"Error: {len(seen)} ids were given and the endpoint accepts at most "
            f"{ID_CAP} per call. HINT: split this into "
            f"{(len(seen) + ID_CAP - 1) // ID_CAP} calls of {ID_CAP} or fewer."
        )
    return ",".join(str(v) for v in seen), None


def _filename_from(disposition: str) -> Optional[str]:
    """The server's own filename, which carries the real extension."""
    for part in disposition.split(";"):
        part = part.strip()
        if part.startswith("filename"):
            return part.split("=", 1)[1].strip().strip('"') or None
    return None


async def fetch_export(
    endpoint: str, params: Dict[str, Any]
) -> Tuple[bytes, Optional[str], bool]:
    """GET an export endpoint, returning (content, server filename, is_text).

    Raises on an HTTP error so the calling tool can phrase the hint; the error
    body is included in the message.
    """
    sent = {k: v for k, v in params.items() if v is not None}
    async with YeeduClient() as client:
        response = await client._client.request(
            method="GET", url=endpoint, params=sent or None,
            headers=client._auth_headers(),
        )
    if response.status_code >= 400:
        try:
            detail: Any = response.json()
        except Exception:
            detail = response.text
        raise RuntimeError(f"{detail} (HTTP {response.status_code})")

    content_type = response.headers.get("content-type", "")
    is_text = not ("zip" in content_type or "octet-stream" in content_type)
    filename = _filename_from(response.headers.get("content-disposition", ""))
    return response.content, filename, is_text


def deliver(
    content: bytes,
    filename: Optional[str],
    is_text: bool,
    output_path: Optional[str],
    *,
    subject: str,
    fallback_name: str,
    inline_hint: str,
) -> str:
    """Write the export to disk, or return it inline when it is text.

    A path that names no extension, or ends in a separator, is treated as a
    directory and the server's filename appended — the caller cannot know in
    advance whether the result is a `.yeedu` document or a `.zip`.
    """
    if output_path:
        name = filename or fallback_name
        _, ext = os.path.splitext(output_path)
        save_path = (os.path.join(output_path, name)
                     if not ext or output_path.endswith(os.sep)
                     else output_path)
        with open(save_path, "wb") as handle:
            handle.write(content)
        return (f"Exported {subject}.\nFile saved to: {save_path}\n"
                f"Size: {len(content)} bytes")

    if not is_text:
        return (
            f"Error: the export of {subject} is a zip archive, which cannot be "
            "returned inline. HINT: call again with output_path set to a file or "
            "directory on the machine running this server."
        )

    return content.decode("utf-8", errors="replace") + f"\n\n{inline_hint}"
