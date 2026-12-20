"""Is an earlier signing record in a PDF ours, and unchanged since?

A document signed here carries its audit under ``AUDIT_INFO_KEY`` and this
server's PAdES seal. Countersigning keeps that audit as ``earlier`` evidence,
but only when the seal still validates over the whole file: anyone can write
the key into an uploaded PDF.
"""

from __future__ import annotations

import io
import json
from dataclasses import dataclass
from typing import Any

from pypdf import PdfReader

from services.pdf.signing import AUDIT_INFO_KEY, sealing_cert_paths


def _sealed_here_and_unchanged(data: bytes) -> bool:
    """True when ``data``'s latest signature is an intact platform seal over
    the whole file: the seal validates against this server's sealing
    certificate and nothing was appended after it.
    """
    # Local imports for the same reason as apply_pades_seal: pyHanko is heavy.
    from pyhanko.keys import load_cert_from_pemder  # noqa: PLC0415
    from pyhanko.pdf_utils.misc import PdfError  # noqa: PLC0415
    from pyhanko.pdf_utils.reader import PdfFileReader  # noqa: PLC0415
    from pyhanko.sign.general import CMSExtractionError  # noqa: PLC0415
    from pyhanko.sign.validation import (  # noqa: PLC0415
        SignatureCoverageLevel,
        ValidationContext,
        validate_pdf_signature,
    )
    from pyhanko.sign.validation.errors import (  # noqa: PLC0415
        SignatureValidationError,
    )

    cert_path, _ = sealing_cert_paths()
    # Built outside the try: a fault in our own setup must surface, not be
    # mistaken for a malformed document.
    context = ValidationContext(
        trust_roots=[load_cert_from_pemder(str(cert_path))],
        allow_fetching=False,
    )
    try:
        sigs = PdfFileReader(io.BytesIO(data)).embedded_signatures
        if not sigs:
            return False
        status = validate_pdf_signature(sigs[-1], context)
    except (
        PdfError,
        CMSExtractionError,
        SignatureValidationError,
        ValueError,
        # A malformed field, such as a plain string in a signature field's
        # /V, makes pyHanko's enumeration fail: treat it as unverified.
        AttributeError,
        KeyError,
        TypeError,
    ):
        return False
    return bool(
        status.intact
        and status.valid
        and status.trusted
        and status.coverage == SignatureCoverageLevel.ENTIRE_FILE
    )


@dataclass(frozen=True)
class EmbeddedAudit:
    """What ``data`` says about an earlier signing here.

    ``record`` is the verified audit, or None. ``claimed`` is whether the
    file carries the audit key at all: claimed but unverified means earlier
    evidence exists that cannot be carried forward (an upload that forged
    it, a file edited since, or a seal from a rotated certificate).
    """

    record: dict[str, Any] | None
    claimed: bool

    @property
    def dropped(self) -> bool:
        return self.claimed and self.record is None


def read_embedded_audit(data: bytes) -> EmbeddedAudit:
    """The audit record a previous signing here embedded in ``data``, if any.

    Only trusted when the file still carries this server's intact seal over
    the whole file: anyone can write the metadata key into an uploaded PDF,
    and an unverified claim must never be copied into a new sealed audit.
    """
    reader = PdfReader(io.BytesIO(data))
    metadata = reader.metadata or {}
    if AUDIT_INFO_KEY not in metadata:
        return EmbeddedAudit(record=None, claimed=False)
    # .get() keeps an indirect reference unresolved (indexing would resolve
    # it, and a damaged object would then raise); a reference is not text,
    # so it is dropped below like any other malformed claim.
    raw = metadata.get(AUDIT_INFO_KEY)
    # A key that is present but not text is a malformed (or forged) claim:
    # it is dropped, and the signer is told so.
    if not isinstance(raw, str) or not _sealed_here_and_unchanged(data):
        return EmbeddedAudit(record=None, claimed=True)
    try:
        audit = json.loads(raw)
    except json.JSONDecodeError:
        return EmbeddedAudit(record=None, claimed=True)
    return EmbeddedAudit(
        record=audit if isinstance(audit, dict) else None, claimed=True
    )
