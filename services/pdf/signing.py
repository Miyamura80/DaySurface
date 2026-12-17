"""Server-side signing: visible stamp + embedded audit trail + PAdES seal.

Part of the PDF core (isolation seam): no Gmail imports.

This module holds the signing PRIMITIVES (ceremony predicate, stamp
geometry and drawing, PAdES seal, sealing certificate);
``services/pdf/ceremony/`` runs them once per signer. Neither is a
``@service``: both are reached only from the app-only ``pdf_signer.sign``
tool and the host-elicitation fallback, which are human-gated. The state
machine is the hard guarantee: a step is refused unless the document is
``awaiting_signature``, a state only ``pdf_request_signature`` can enter and
only a human ceremony can leave.

Signing steps (US-007), per signer; the seal only after the last one:
1. visible stamp at the recorded placement - typed name in an italic face
   plus printed name / UTC date / pre-signature SHA-256 prefix;
2. audit trail embedded in the PDF's Info dictionary and appended to the
   session's ``audit`` column (typed name, timestamp, hash, consent, channel,
   elicitation-confirmed flag);
3. PAdES B-B seal with the server-held certificate via pyHanko. In dev, a
   self-signed certificate is generated once and cached under
   ``pdf_forms.signing.dev_cert_dir``; production should configure
   ``cert_path``/``key_path`` with a real key pair.

The stamp uses the standard-14 Helvetica-Oblique face rather than a bundled
script font: zero licensing surface and it renders identically everywhere
(the PRD's open question, resolved to the simplest v1).
"""

from __future__ import annotations

import datetime as dt
import io
import json
import math
import os
from pathlib import Path
from typing import Any

from pypdf import PdfReader, PdfWriter
from pypdf.generic import NameObject, RectangleObject

from common import global_config
from common.global_config import root_dir
from db.models.pdf_documents import PdfDocument
from models.pdf_forms import PdfDocStatus
from models.pdf_signing import SignaturePlacement
from services import ModelFacingError
from services.pdf.inspection import inspect_pdf
from services.pdf.overlay import (
    build_text_overlay_page,
    escape_pdf_text,
    unencodable_pdf_text,
)
from services.pdf.repo import CeremonyUpdate, update_document

SEAL_FIELD_NAME = "MyMCP-Seal"
_AUDIT_INFO_KEY = "/MyMCPSignatureAudit"

# Stamp geometry (PDF user space, points). The name baseline sits 18pt above
# the anchor, metadata lines below it; the footprint rect derived from these
# is what pdf_signer.get_document reports to the iframe, so the "Sign here"
# highlight and the actual stamp can never drift apart.
_NAME_FONT_SIZE = 14.0
_META_FONT_SIZE = 6.5
_NAME_BASELINE_OFFSET = 18.0
_META_BASELINE_OFFSET = 10.0
_META_LINE_SPACING = 8.0
_STAMP_WIDTH = 200.0
_STAMP_DESCENT = 4.0  # below the last metadata line's baseline
# The legacy stamp has two metadata lines (signed-by, hash); a witness stamp
# can carry more (attested signer, address). Each extra line sits one
# spacing lower, so the footprint grows downward with the line count.
DEFAULT_META_LINES = 2
_STAMP_ASCENT = _NAME_BASELINE_OFFSET + _NAME_FONT_SIZE  # top of the typed name


class PdfSigningStateError(ModelFacingError):
    """Signing attempted on a document that is not awaiting a signature."""

    def __init__(self, *, doc_id: str, status: str) -> None:
        self.status = status
        super().__init__(
            f"Document {doc_id!r} is {status!r}, not 'awaiting_signature'. "
            "Signing is only possible after pdf_request_signature."
        )


class PdfSigningInputError(ModelFacingError):
    """Missing typed name or consent - the ceremony inputs are mandatory."""


class PdfPlacementResolutionError(ModelFacingError):
    """The recorded placement no longer resolves to a spot on the document.

    Raised instead of silently stamping a default position - a signature at
    the wrong place on a legal document is the worst possible fallback.
    """


def validate_ceremony(doc: PdfDocument, typed_name: str, consent: bool) -> str:
    """The security-critical ceremony predicate - the single implementation.

    Checks state, name, and consent, in that order; returns the stripped
    name. Every signing surface (app-only tool, elicitation fallback, the
    engine itself) must gate through this.
    """
    if doc.status != PdfDocStatus.AWAITING_SIGNATURE:
        raise PdfSigningStateError(doc_id=doc.doc_id, status=doc.status)
    name = typed_name.strip()
    if not name:
        _audit_rejection(doc, "empty_typed_name")
        raise PdfSigningInputError("typed_name must be the signer's full legal name.")
    if bad := unencodable_pdf_text(name):
        # The stamp draws with standard-14 Helvetica (Latin-1 only); silently
        # rendering '?' into a signature on a legal document is unacceptable,
        # so refuse and ask for a renderable form of the name. The audit
        # trail could store the original faithfully, but a stamp that
        # contradicts the audit is worse than an honest error.
        _audit_rejection(doc, "unrenderable_typed_name")
        raise PdfSigningInputError(
            f"typed_name contains characters the signature stamp cannot "
            f"render: {bad!r}. The stamp uses a Latin-1 (standard-14) font - "
            "please sign with a Latin-script form of the name (e.g. a "
            "romanized spelling)."
        )
    if not consent:
        _audit_rejection(doc, "consent_not_given")
        raise PdfSigningInputError(
            "consent must be true: the signer has to explicitly agree that "
            "typing their name constitutes their electronic signature."
        )
    return name


def _audit_rejection(doc: PdfDocument, reason: str) -> None:
    """Record a rejected ceremony submission (PRD: failed attempts audited).

    Status is untouched - the document stays ``awaiting_signature`` so the
    user can correct the input and retry. Conditional on the row still being
    ``awaiting_signature``: a rejection racing a successful seal must not
    append events after ``signed`` and muddy the sealed document's audit
    chronology.
    """
    update_document(
        doc.doc_id,
        doc.user_id,
        audit_event={"event": "sign_rejected", "reason": reason},
        audit_only_if_status=PdfDocStatus.AWAITING_SIGNATURE,
        # Never into a newer ceremony that replaced the one this was about.
        ceremony=CeremonyUpdate(expect_ceremony_id=doc.ceremony_id),
    )


def _dev_cert_paths() -> tuple[Path, Path]:
    cert_dir = Path(global_config.pdf_forms.signing.dev_cert_dir)
    if not cert_dir.is_absolute():
        cert_dir = root_dir / cert_dir
    return cert_dir / "dev_cert.pem", cert_dir / "dev_key.pem"


def _generate_dev_cert(cert_path: Path, key_path: Path) -> None:
    """Create a self-signed dev sealing certificate (once, cached on disk)."""
    from cryptography import x509  # noqa: PLC0415 - dev-only path, keep import local
    from cryptography.hazmat.primitives import hashes, serialization  # noqa: PLC0415
    from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: PLC0415
    from cryptography.x509.oid import NameOID  # noqa: PLC0415

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name(
        [
            x509.NameAttribute(
                NameOID.COMMON_NAME, "MyMCP Dev PDF Seal (self-signed, untrusted)"
            )
        ]
    )
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=365 * 3))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                content_commitment=True,  # nonRepudiation - required for seals
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                key_cert_sign=False,
                crl_sign=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    # Per-file atomic replace (temp + rename) prevents partial reads; the
    # exclusive lock in sealing_cert_paths() serializes whole-pair
    # generation, so concurrent processes can never interleave into a
    # mismatched key/cert pair (which would break every later seal load).
    pid_suffix = f".tmp-{os.getpid()}"
    key_tmp = key_path.with_name(key_path.name + pid_suffix)
    cert_tmp = cert_path.with_name(cert_path.name + pid_suffix)
    key_tmp.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    cert_tmp.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_tmp.replace(key_path)
    cert_tmp.replace(cert_path)


def sealing_cert_paths() -> tuple[Path, Path]:
    """Resolve (cert, key) PEM paths, generating the dev pair if needed.

    First-time dev generation is serialized with an exclusive file lock
    (dev/POSIX-only path - production supplies cert_path/key_path): two
    processes generating concurrently could otherwise each replace one half
    of the pair, leaving a mismatched key/cert on disk. The winner generates;
    losers block on the lock, then see the finished pair on the recheck.
    """
    cfg = global_config.pdf_forms.signing
    if cfg.cert_path and cfg.key_path:
        return Path(cfg.cert_path), Path(cfg.key_path)
    cert_path, key_path = _dev_cert_paths()
    if cert_path.exists() and key_path.exists():
        return cert_path, key_path
    # POSIX-only import, deliberately below the production early-return so a
    # Windows deployment with configured certs never touches it.
    import fcntl  # noqa: PLC0415 - dev-cert generation only

    cert_path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = cert_path.parent / ".dev_cert.lock"
    with open(lock_path, "w") as lock_file:
        fcntl.flock(lock_file, fcntl.LOCK_EX)
        # Recheck under the lock: a concurrent process may have generated
        # the pair while this one waited.
        if not (cert_path.exists() and key_path.exists()):
            _generate_dev_cert(cert_path, key_path)
    return cert_path, key_path


def resolve_stamp_anchor(
    data: bytes, placement: SignaturePlacement
) -> tuple[int, float, float]:
    """Turn the recorded placement into (1-based page, x, y baseline).

    Raises :class:`PdfPlacementResolutionError` rather than guessing: the
    placement was validated by ``pdf_request_signature`` and the document is
    locked while awaiting, so failure to resolve means something is genuinely
    wrong and stamping a default spot would be worse than refusing.
    """
    if placement.field_name is not None:
        inspection = inspect_pdf(data, include_text_layout=False)
        field = next(
            (f for f in inspection.fields if f.name == placement.field_name), None
        )
        if field is None or field.rect is None:
            raise PdfPlacementResolutionError(
                f"Signature field {placement.field_name!r} no longer resolves "
                "to a widget rectangle in this document. Cancel and re-request "
                "the signature."
            )
        return field.page or 1, field.rect[0] + 2.0, field.rect[1] + 4.0
    if placement.page is None or placement.x is None or placement.y is None:
        raise PdfPlacementResolutionError(
            "Recorded placement is missing page/x/y coordinates. Cancel and "
            "re-request the signature."
        )
    return placement.page, placement.x, placement.y


def _stamp_descent(meta_line_count: int) -> float:
    extra = max(meta_line_count, DEFAULT_META_LINES) - DEFAULT_META_LINES
    return _STAMP_DESCENT + extra * _META_LINE_SPACING


def resolve_stamp_rect(
    data: bytes,
    placement: SignaturePlacement,
    meta_line_count: int = DEFAULT_META_LINES,
) -> tuple[int, list[float]]:
    """The exact footprint the stamp will occupy: (page, [x0, y0, x1, y1]).

    Derived from the same anchor + geometry constants the stamp drawing uses,
    so the signing app's highlight box cannot drift from the real stamp.
    ``meta_line_count`` is the (maximum) number of metadata lines drawn.
    """
    page, x, y = resolve_stamp_anchor(data, placement)
    descent = _stamp_descent(meta_line_count)
    return page, [x, y - descent, x + _STAMP_WIDTH, y + _STAMP_ASCENT]


def rects_overlap(a: list[float], b: list[float]) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


# Upper bound on a Helvetica glyph's average advance, in em. Real text runs
# narrower (lowercase averages about 0.5), so a line sized to this bound fits.
_HELVETICA_EM_BOUND = 0.6


def _fitted_size(text: str, size: float) -> float:
    """Shrink ``size`` so ``text`` stays within the stamp's validated width.

    Plan validation treats the stamp rectangle as a hard limit when checking
    signers for overlap, so a long name or role must not spill past it.
    """
    widest = len(text) * _HELVETICA_EM_BOUND * size
    if widest <= _STAMP_WIDTH:
        return size
    # Round DOWN to the 2 decimals the content stream writes, never up.
    return math.floor(_STAMP_WIDTH / (len(text) * _HELVETICA_EM_BOUND) * 100) / 100


def _stamp_content(x: float, y: float, typed_name: str, meta_lines: list[str]) -> bytes:
    chunks = [
        b"BT /MyMCPSigF1 %.2f Tf %.2f %.2f Td (%s) Tj ET\n"
        % (
            _fitted_size(typed_name, _NAME_FONT_SIZE),
            x,
            y + _NAME_BASELINE_OFFSET,
            escape_pdf_text(typed_name),
        )
    ]
    chunks.extend(
        b"BT /MyMCPSigF2 %.2f Tf %.2f %.2f Td (%s) Tj ET\n"
        % (
            _fitted_size(line, _META_FONT_SIZE),
            x,
            y + _META_BASELINE_OFFSET - i * _META_LINE_SPACING,
            escape_pdf_text(line),
        )
        for i, line in enumerate(meta_lines)
    )
    return b"".join(chunks)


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
    try:
        sigs = PdfFileReader(io.BytesIO(data)).embedded_signatures
        if not sigs:
            return False
        context = ValidationContext(
            trust_roots=[load_cert_from_pemder(str(cert_path))],
            allow_fetching=False,
        )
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


def read_embedded_audit(data: bytes) -> dict[str, Any] | None:
    """The audit record a previous signing here embedded in ``data``, if any.

    Only trusted when the file still carries this server's intact seal over
    the whole file: anyone can write the metadata key into an uploaded PDF,
    and an unverified claim must never be copied into a new sealed audit.
    """
    reader = PdfReader(io.BytesIO(data))
    raw = (reader.metadata or {}).get(_AUDIT_INFO_KEY)
    if not isinstance(raw, str) or not _sealed_here_and_unchanged(data):
        return None
    try:
        audit = json.loads(raw)
    except json.JSONDecodeError:
        return None
    return audit if isinstance(audit, dict) else None


def apply_stamp_and_audit(
    data: bytes,
    placement: SignaturePlacement,
    typed_name: str,
    meta_lines: list[str],
    info_audit: dict[str, Any],
) -> bytes:
    """One pypdf pass: draw the visible stamp and embed the audit in Info.

    ``info_audit`` replaces the Info-dictionary audit wholesale; multi-party
    ceremonies pass the cumulative record of every signer so far.
    """
    page_no, x, y = resolve_stamp_anchor(data, placement)
    reader = PdfReader(io.BytesIO(data))
    writer = PdfWriter(clone_from=reader)
    target = writer.pages[min(page_no, len(writer.pages)) - 1]
    overlay = build_text_overlay_page(
        float(target.mediabox.width),
        float(target.mediabox.height),
        {"/MyMCPSigF1": "/Helvetica-Oblique", "/MyMCPSigF2": "/Helvetica"},
        _stamp_content(x, y, typed_name, meta_lines),
    )
    # Placements use absolute coordinates: give the overlay the target's own
    # box (origin included), or a page whose box does not start at (0, 0)
    # would clip part or all of the stamp when merged.
    overlay[NameObject("/MediaBox")] = RectangleObject(target.mediabox)
    target.merge_page(overlay)
    writer.add_metadata({_AUDIT_INFO_KEY: json.dumps(info_audit, sort_keys=True)})
    buffer = io.BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def apply_pades_seal(data: bytes, field_name: str) -> bytes:
    """Append the PAdES B-B platform seal as an incremental update.

    ``field_name`` is the signature field the seal lands in: the user's
    chosen AcroForm signature field for field-based placements (so the field
    they picked actually carries the signature), or ``SEAL_FIELD_NAME`` -
    created fresh - for coordinate placements on flat PDFs.

    Synchronous and blocking (pyHanko's sync API owns its own event loop
    internally) - async callers must run :func:`services.pdf.ceremony.sign_step` via
    ``asyncio.to_thread``, never directly on the event loop.
    """
    # Deliberate local imports: pyHanko pulls in a large dependency tree
    # that only this seal step needs; keep pdf_open/pdf_edit lean.
    from pyhanko.pdf_utils.incremental_writer import (  # noqa: PLC0415
        IncrementalPdfFileWriter,
    )
    from pyhanko.sign import fields, signers  # noqa: PLC0415

    cert_path, key_path = sealing_cert_paths()
    signer = signers.SimpleSigner.load(str(key_path), str(cert_path))
    if signer is None:
        raise RuntimeError(
            f"Failed to load the PDF sealing key pair from {cert_path} / "
            f"{key_path} (pdf_forms.signing config)."
        )
    writer = IncrementalPdfFileWriter(io.BytesIO(data))
    out = signers.sign_pdf(
        writer,
        signers.PdfSignatureMetadata(
            field_name=field_name,
            subfilter=fields.SigSeedSubFilter.PADES,
            md_algorithm="sha256",
            reason="Electronic signature ceremony completed by the signer",
        ),
        signer=signer,
    )
    return out.getvalue()
