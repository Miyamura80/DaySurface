"""Errors raised by the PDF document repository (:mod:`services.pdf.repo`).

Split out of ``repo`` to keep it under the file-length cap; ``repo``
re-exports every name, so callers import them from there as before.

Part of the PDF core (isolation seam): must not import Gmail modules.
"""

from services import ModelFacingError


class PdfDocumentError(ModelFacingError):
    """Base class for PDF document-session errors."""


class PdfDocumentNotFoundError(PdfDocumentError):
    """Raised when a doc_id does not exist (or belongs to another user)."""

    def __init__(self, doc_id: str) -> None:
        self.doc_id = doc_id
        super().__init__(
            f"PDF document session {doc_id!r} not found. It may have expired - "
            "open the source PDF again with pdf_open."
        )


class PdfDocumentTooLargeError(PdfDocumentError):
    """Raised when a PDF exceeds the configured session size ceiling."""

    def __init__(self, *, size: int, max_bytes: int) -> None:
        self.size = size
        self.max_bytes = max_bytes
        super().__init__(
            f"PDF is {size} bytes, over the {max_bytes}-byte limit "
            "(pdf_forms.max_document_bytes)."
        )


class PdfInvalidTransitionError(PdfDocumentError):
    """Raised on a status change the state machine does not allow."""

    def __init__(self, *, doc_id: str, current: str, requested: str) -> None:
        self.doc_id = doc_id
        self.current = current
        self.requested = requested
        super().__init__(
            f"Document {doc_id!r} cannot move from status {current!r} to {requested!r}."
        )


class PdfDocumentChangedError(PdfDocumentError):
    """A write found the document changed since the caller read it."""

    def __init__(self, *, doc_id: str, current: str) -> None:
        self.current = current
        super().__init__(
            f"Document {doc_id!r} changed while this call was working on it "
            f"(it is now {current!r}), so nothing was written. Re-read it and "
            "try again."
        )


class PdfCeremonyStepConflictError(PdfDocumentError):
    """A ceremony step was submitted for a step that is no longer current."""

    def __init__(self, *, doc_id: str, expected: int, actual: int) -> None:
        self.expected = expected
        self.actual = actual
        super().__init__(
            f"Document {doc_id!r}: signing step {expected + 1} is no longer the "
            f"current step ({actual} signer(s) have completed). Reload the "
            "document in the signing UI and continue from the current signer."
        )


class PdfCeremonyReplacedError(PdfDocumentError):
    """A step or cancel targeted a ceremony that was cancelled or restarted."""

    def __init__(self, doc_id: str) -> None:
        super().__init__(
            f"Document {doc_id!r}: the signing ceremony this request belonged "
            "to was cancelled or restarted in the meantime, so nothing was "
            "changed. Reload the document in the signing UI."
        )


class PdfCeremonyEndedError(PdfDocumentError):
    """A ceremony write found the document no longer awaiting signatures."""

    def __init__(self, *, doc_id: str, current: str) -> None:
        self.current = current
        super().__init__(
            f"Document {doc_id!r} is {current!r}, not awaiting signatures: its "
            "signing ceremony already ended (signed, cancelled or expired)."
        )
