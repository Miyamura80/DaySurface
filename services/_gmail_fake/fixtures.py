"""Fixture threads for the offline fake Gmail backend (``GMAIL_FAKE_BACKEND``).

Raw Gmail API ``threads().get(format="full")`` payloads, served by
``services/_gmail_fake/backend.py``. Add a thread here when an e2e scenario
needs new content.
"""

from __future__ import annotations

import base64
from typing import Any

_DEMO_EMAIL = "you@startup.com"


def _b64url(s: str) -> str:
    return base64.urlsafe_b64encode(s.encode("utf-8")).decode("ascii")


_TERMSHEET_HTML = (
    "<p>Hi,</p>"
    "<p>Great call today. Attaching the final redlines - one open point on the "
    "<b>liquidation preference</b> (we're proposing 1x non-participating).</p>"
    "<p>If that works, we can sign this week.</p>"
    "<p>Best,<br/>Dana</p>"
    # Remote image: exercises the reader's blocked-by-default "Show images"
    # banner. `.invalid` (RFC 2606) never resolves, so a "Show images" click
    # fails the server-side proxy fetch identically offline and in open-egress
    # CI - scenarios can deterministically assert the blocked/Retry states.
    '<img src="https://img.invalid/northwind-logo.png" alt="Northwind Ventures">'
)


# A reply in modern Gmail's markup: the quoted history sits in a
# `class="gmail_quote gmail_quote_container"` wrapper whose attribution links
# the sender's address. Exercises the reader's quoted-history fold.
_QUOTED_REPLY_HTML = (
    '<div dir="ltr">Thanks Priya, next Friday works best for me. '
    "Any time after 2pm London time.<br><br>Kind regards,<br>Sam</div><br>"
    '<div class="gmail_quote gmail_quote_container">'
    '<div dir="ltr" class="gmail_attr">On Sun, 29 Nov 2026 at 22:18, Priya Natarajan '
    '&lt;<a href="mailto:priya@example.com">priya@example.com</a>&gt; wrote:<br></div>'
    '<blockquote class="gmail_quote" style="margin:0 0 0 .8ex;border-left:1px solid #ccc;padding-left:1ex">'
    "<p>Dear Sam,</p><p>I'd be delighted to arrange a meeting with Dr Okafor. "
    "If you could share your availability and time zone, I'll send over an invite.</p>"
    "<p>Best,<br>Priya</p></blockquote></div>"
)


# Base of the one fixture attachment whose id the backend re-mints on every
# fetch, mimicking Gmail's per-fetch ``attachmentId`` tokens.
ROTATING_ATTACHMENT_ID = "att-referral"

_REFERRAL_INTRO = "Hi, introducing you to our referral programme. Agreement to follow."
_REFERRAL_REPLY = "Attached is the referral agreement to sign. Thanks!"


def _headers(d: dict[str, str]) -> list[dict[str, str]]:
    return [{"name": k, "value": v} for k, v in d.items()]


# Raw Gmail API ``threads().get(format="full")`` payloads, keyed by thread id.
# Mirrors the frontend dev-preview fixtures (mcp_server/dev_preview/src/fixtures.ts)
# so the reader renders the same content across preview and e2e.
_THREADS: dict[str, dict[str, Any]] = {
    "t-1001": {
        "id": "t-1001",
        "messages": [
            {
                "id": "m-1",
                "threadId": "t-1001",
                "snippet": "Great call today. Attaching the final redlines...",
                # 2026-07-05T09:14:00Z. _parse_message_resource derives the
                # message date from internalDate (not the Date header), so this
                # must match the Date header + dev-preview fixture year.
                "internalDate": "1783242840000",
                "labelIds": ["INBOX", "UNREAD"],
                "payload": {
                    "mimeType": "multipart/mixed",
                    "headers": _headers(
                        {
                            "From": "Dana Whitfield <dana@northwind.vc>",
                            "To": _DEMO_EMAIL,
                            "Subject": "Series A term sheet - final redlines",
                            "Date": "Sat, 05 Jul 2026 09:14:00 +0000",
                        }
                    ),
                    "parts": [
                        {
                            "mimeType": "text/html",
                            "body": {
                                "data": _b64url(_TERMSHEET_HTML),
                                "size": len(_TERMSHEET_HTML),
                            },
                        },
                        {
                            "mimeType": "application/pdf",
                            "filename": "termsheet-v7.pdf",
                            "body": {"attachmentId": "att-1", "size": 184320},
                        },
                    ],
                },
            }
        ],
    },
    "t-1002": {
        "id": "t-1002",
        "messages": [
            {
                "id": "m-2",
                "threadId": "t-1002",
                "snippet": "Thanks Priya, next Friday works best for me...",
                # 2026-12-01T10:05:00Z, matching the Date header.
                "internalDate": "1796119500000",
                "labelIds": ["INBOX"],
                "payload": {
                    "mimeType": "text/html",
                    "headers": _headers(
                        {
                            "From": f"Sam Lee <{_DEMO_EMAIL}>",
                            "To": "Priya Natarajan <priya@example.com>",
                            "Subject": "Re: Meeting with Dr Okafor",
                            "Date": "Tue, 01 Dec 2026 10:05:00 +0000",
                        }
                    ),
                    "body": {
                        "data": _b64url(_QUOTED_REPLY_HTML),
                        "size": len(_QUOTED_REPLY_HTML),
                    },
                },
            }
        ],
    },
    # Reproduces the pdf_open bug report shape: the thread id equals its FIRST
    # message's id (as in real Gmail), and the PDF sits on the REPLY - so a
    # caller passing the thread id as message_id must still find it. The
    # backend re-mints ``att-referral`` per fetch (see ROTATING_ATTACHMENT_ID).
    "t-1003": {
        "id": "t-1003",
        "messages": [
            {
                "id": "t-1003",
                "threadId": "t-1003",
                "snippet": "Introducing you to the referral programme...",
                # 2026-12-08T09:00:00Z, matching the Date header.
                "internalDate": "1796720400000",
                "labelIds": ["INBOX"],
                "payload": {
                    "mimeType": "text/plain",
                    "headers": _headers(
                        {
                            "From": "Morgan Reyes <morgan@example.com>",
                            "To": _DEMO_EMAIL,
                            "Subject": "Referral agreement to sign",
                            "Date": "Tue, 08 Dec 2026 09:00:00 +0000",
                        }
                    ),
                    "body": {
                        "data": _b64url(_REFERRAL_INTRO),
                        "size": len(_REFERRAL_INTRO),
                    },
                },
            },
            {
                "id": "m-4",
                "threadId": "t-1003",
                "snippet": "Attached is the referral agreement to sign.",
                # 2026-12-08T10:30:00Z, matching the Date header.
                "internalDate": "1796725800000",
                "labelIds": ["INBOX", "UNREAD"],
                "payload": {
                    "mimeType": "multipart/mixed",
                    "headers": _headers(
                        {
                            "From": "Morgan Reyes <morgan@example.com>",
                            "To": _DEMO_EMAIL,
                            "Subject": "Re: Referral agreement to sign",
                            "Date": "Tue, 08 Dec 2026 10:30:00 +0000",
                        }
                    ),
                    "parts": [
                        {
                            "mimeType": "text/plain",
                            "body": {
                                "data": _b64url(_REFERRAL_REPLY),
                                "size": len(_REFERRAL_REPLY),
                            },
                        },
                        {
                            "mimeType": "application/pdf",
                            "filename": "referral-agreement.pdf",
                            # size is filled in by the backend from the bytes.
                            "body": {"attachmentId": ROTATING_ATTACHMENT_ID},
                        },
                    ],
                },
            },
        ],
    },
}
