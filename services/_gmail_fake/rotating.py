"""Gmail's per-fetch ``attachmentId`` tokens, mimicked for one fixture part.

Real Gmail can hand back a different ``attachmentId`` string for the same part
on every fetch while ``attachments.get`` keeps accepting the older ones. The
``t-1003`` fixture thread reproduces that so the pdf_open e2e path cannot pass
with a resolver that string-matches the caller's id. Split out of
``backend.py`` to keep that module under the file-length limit.
"""

from __future__ import annotations

import copy
import functools
import itertools
from typing import Any

from services._gmail_fake.fixtures import ROTATING_ATTACHMENT_ID

_TOKEN_SEQ = itertools.count(1)

# Every token with_rotated_ids has handed out; attachments.get serves only
# these, so a made-up id with the right prefix still fails like it would in Gmail.
_MINTED_TOKENS: set[str] = set()


@functools.cache
def _referral_pdf() -> bytes:
    """A real one-page PDF for the rotating fixture attachment.

    Built on the first fetch of the t-1003 thread (any path: thread read,
    curated inbox or pdf_open), then cached for the process. Deferred so that
    merely importing this module stays cheap; pypdf is heavy.
    """
    import io  # noqa: PLC0415

    from pypdf import PdfWriter  # noqa: PLC0415 - deferred: see docstring

    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def with_rotated_ids(obj: Any) -> Any:
    """Copy ``obj`` with the rotating attachment's id re-minted, like Gmail.

    Real Gmail hands back a different ``attachmentId`` string for the same part
    on every fetch while ``attachments.get`` keeps accepting older ones. Doing
    the same here keeps an exact-string-match resolver from passing e2e.
    """
    rotated = copy.deepcopy(obj)
    stack = [rotated]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            body = node.get("body")
            if (
                isinstance(body, dict)
                and body.get("attachmentId") == ROTATING_ATTACHMENT_ID
            ):
                body["attachmentId"] = f"{ROTATING_ATTACHMENT_ID}-{next(_TOKEN_SEQ)}"
                _MINTED_TOKENS.add(body["attachmentId"])
                body["size"] = len(_referral_pdf())
            stack.extend(node.values())
        elif isinstance(node, list):
            stack.extend(node)
    return rotated


def rotating_attachment_bytes(attachment_id: str) -> bytes | None:
    """The fixture PDF for a token this module minted, else None.

    Every minted token stays valid, as in Gmail; a made-up id with the right
    prefix is not served.
    """
    return _referral_pdf() if attachment_id in _MINTED_TOKENS else None
