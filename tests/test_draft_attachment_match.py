"""``find_draft_attachment``: draft attachment ids are per-fetch tokens.

Gmail can return a different ``attachmentId`` for the same draft part on every
read while ``attachments.get`` still accepts the earlier token, so
``gmail_remove_attachment`` and ``gmail_update_draft`` (keep-by-reference) must
not require the caller's id to string-match the id from their own read.
"""

import base64
from unittest.mock import MagicMock, patch

import pytest
from googleapiclient.errors import HttpError

from services import ModelFacingError
from services import gmail_draft_helpers as helpers
from services.gmail_draft_helpers import (
    AmbiguousDraftAttachmentError,
    DraftAttachmentNotFoundError,
    find_draft_attachment,
)
from tests.test_template import TestTemplate


def _http_error(status: int) -> HttpError:
    resp = MagicMock()
    resp.status = status
    return HttpError(resp, b"{}")


def _b64(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _meta(aid: str, filename: str, raw: bytes) -> dict:
    return {"attachment_id": aid, "filename": filename, "size": len(raw)}


def _downloads(store: dict[str, bytes]):
    """Patch the byte download: ids in ``store`` resolve, others are a Gmail 400."""

    def fake(_svc, _mid, aid):
        if aid not in store:
            raise _http_error(400)
        return _b64(store[aid])

    return patch.object(helpers, "_download_attachment_data", side_effect=fake)


def _find(current: list[dict], attachment_id: str) -> dict:
    return find_draft_attachment(
        MagicMock(),
        draft_id="d-1",
        message_id="m-1",
        current=current,
        attachment_id=attachment_id,
    )


class TestFindDraftAttachment(TestTemplate):
    def test_exact_id_needs_no_download(self):
        current = [_meta("tok-2", "a.pdf", b"AAAA")]
        with _downloads({}) as dl:
            assert _find(current, "tok-2") is current[0]
        dl.assert_not_called()

    def test_rotated_token_matched_by_content(self):
        unsigned, signed = b"UNSIGNED-PDF", b"SIGNED-PDF!!"  # same length
        current = [
            _meta("new-a", "unsigned.pdf", unsigned),
            _meta("new-b", "signed.pdf", signed),
        ]
        store = {"old-b": signed, "new-a": unsigned, "new-b": signed}
        with _downloads(store):
            assert _find(current, "old-b") is current[1]

    def test_size_mismatch_skips_download(self):
        current = [_meta("new-a", "big.pdf", b"X" * 50)]
        with (
            _downloads({"old": b"tiny"}) as dl,
            pytest.raises(DraftAttachmentNotFoundError),
        ):
            _find(current, "old")
        # Only the caller's token was fetched; the 50-byte file was ruled out by size.
        assert dl.call_count == 1

    def test_unknown_token_is_model_facing(self):
        current = [_meta("new-a", "a.pdf", b"AAAA")]
        with (
            _downloads({"new-a": b"AAAA"}),
            pytest.raises(DraftAttachmentNotFoundError) as info,
        ):
            _find(current, "ghost")
        # A plain ValueError is sanitized to "Error executing tool" on MCP.
        assert isinstance(info.value, ModelFacingError)
        assert "gmail_get_draft" in str(info.value)

    def test_identical_copies_with_same_name_pick_one(self):
        current = [_meta("n1", "a.pdf", b"SAME"), _meta("n2", "a.pdf", b"SAME")]
        with _downloads({"old": b"SAME", "n1": b"SAME", "n2": b"SAME"}):
            assert _find(current, "old") is current[0]

    def test_identical_bytes_under_two_names_is_ambiguous(self):
        current = [_meta("n1", "a.pdf", b"SAME"), _meta("n2", "b.pdf", b"SAME")]
        with (
            _downloads({"old": b"SAME", "n1": b"SAME", "n2": b"SAME"}),
            pytest.raises(AmbiguousDraftAttachmentError),
        ):
            _find(current, "old")

    def test_inline_standard_base64_data_compares(self):
        raw = b"\xfb\xff\xfe-bytes"  # encodes with + and / in standard base64
        meta = {
            "attachment_id": "n1",
            "filename": "a.bin",
            "size": len(raw),
            "data": base64.b64encode(raw).decode("ascii"),
        }
        with _downloads({"old": raw}):
            assert _find([meta], "old") is meta

    def test_server_error_propagates(self):
        current = [_meta("n1", "a.pdf", b"AAAA")]
        with (
            patch.object(
                helpers, "_download_attachment_data", side_effect=_http_error(500)
            ),
            pytest.raises(HttpError),
        ):
            _find(current, "old")

    def test_zero_byte_file_with_rotated_token(self):
        current = [_meta("n1", "empty.txt", b"")]
        with _downloads({"old": b"", "n1": b""}):
            assert _find(current, "old") is current[0]

    def test_same_name_and_bytes_but_other_mime_is_ambiguous(self):
        a, b = _meta("n1", "a.pdf", b"SAME"), _meta("n2", "a.pdf", b"SAME")
        a["mime_type"], b["mime_type"] = "application/pdf", "application/octet-stream"
        store = {"old": b"SAME", "n1": b"SAME", "n2": b"SAME"}
        with _downloads(store), pytest.raises(AmbiguousDraftAttachmentError):
            _find([a, b], "old")

    def test_candidate_bytes_are_downloaded_once(self):
        current = [_meta("n1", "a.pdf", b"AAAA"), _meta("n2", "b.pdf", b"BBBB")]
        store = {"o1": b"AAAA", "o2": b"BBBB", "n1": b"AAAA", "n2": b"BBBB"}
        with _downloads(store) as dl:
            assert _find(current, "o1") is current[0]
            assert _find(current, "o2") is current[1]
        fetched = [c.args[2] for c in dl.call_args_list]
        # Each caller token once, each current file at most once across lookups.
        assert sorted(fetched) == ["n1", "n2", "o1", "o2"]
