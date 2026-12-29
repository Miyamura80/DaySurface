"""Multi-party signing ceremony: signer plan, per-signer steps, final seal.

Part of the PDF core (isolation seam): no Gmail imports.

- :mod:`.plan` opens a ceremony: validates the signer plan against the
  document before anything locks, and words the guidance for the user.
- :mod:`.steps` runs it: one signer at a time, the seal on the last, and
  the revert on cancel.
- :mod:`.wording` holds every sentence the surfaces show about the steps.

The plan itself (:class:`models.pdf_signing.CeremonyPlan`) is stored on the
session's ``signers`` column and owns every per-plan decision, including
whether the legacy one-signer stamp and audit format applies.
"""

from services.pdf.ceremony.plan import (
    PdfNoCeremonyError,
    PdfSignatureRequestError,
    PdfSignerInputError,
    PdfSignerStepError,
    open_ceremony,
    plan_of,
    stamp_rect_for,
)
from services.pdf.ceremony.steps import (
    cancel_ceremony,
    record_declined_confirmation,
    require_current,
    sign_step,
)
from services.pdf.ceremony.wording import guidance

__all__ = [
    "PdfNoCeremonyError",
    "PdfSignatureRequestError",
    "PdfSignerInputError",
    "PdfSignerStepError",
    "cancel_ceremony",
    "guidance",
    "open_ceremony",
    "plan_of",
    "record_declined_confirmation",
    "require_current",
    "sign_step",
    "stamp_rect_for",
]
