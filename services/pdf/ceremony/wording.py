"""Every sentence the ceremony shows about its steps and outcomes, in one place.

The app tools, the elicitation fallback, ``pdf_request_signature`` and
``pdf_list_sessions`` all describe the same "signer i of n, who, is this the
last one, how did it end" facts; they pick a phrasing here instead of
rebuilding it.
"""

from __future__ import annotations

from models.pdf_signing import CeremonyPlan, SignerAudit

_SINGLE_GUIDANCE = (
    "The document is now locked for signing. Only the user can sign: they "
    "must review the document and type their full legal name in the signing "
    "UI (or the confirmation dialog their client shows). You cannot sign on "
    "their behalf or complete this step - tell the user the document is "
    "ready for their signature."
)


def guidance(plan: CeremonyPlan, completed: int) -> str:
    """What the model relays to the user while a ceremony is in progress."""
    if plan.is_single:
        return _SINGLE_GUIDANCE
    order = ", ".join(f"{i + 1}. {e.label}" for i, e in enumerate(plan.entries))
    text = (
        f"The document is locked for a {plan.count}-person signing ceremony "
        f"({order}). The signers sign one after another on this device, each "
        "typing their own full name - you cannot sign for anyone or complete "
        "any step. The document stays locked until the last signer finishes."
    )
    if plan.has_witness:
        text += (
            " A witness must be physically present when the person they "
            "attest signs, and gives their own name and address."
        )
    if completed:
        text += f" {completed} of {plan.count} have signed so far."
    return text


def _position(plan: CeremonyPlan, index: int) -> str:
    return f"signer {index + 1} of {plan.count}"


def elicitation_prompt(plan: CeremonyPlan, index: int, filename: str) -> str:
    """Host dialog asking the current signer to type their name."""
    entry = plan.entries[index]
    if plan.is_single:
        return (
            f"'{filename}' is ready to sign. Type your full legal name to "
            "sign it - this applies your electronic signature and seals the "
            "document."
        )
    head = (
        f"'{filename}' - {_position(plan, index)}: {entry.label}. Hand the "
        f"device to the {entry.label.lower()}; only they may fill this in, in "
        "their own name."
    )
    statement = plan.witness_statement_for(index)
    if statement:
        return f'{head} Before signing, the witness confirms: "{statement}"'
    return head


def retry_prompt(prompt: str, error: str, attempts_left: int) -> str:
    """The same step's prompt again, after its last answer was rejected."""
    return (
        f"That was not accepted: {error} Please try again "
        f"({attempts_left} attempt(s) left). {prompt}"
    )


def confirm_prompt(
    plan: CeremonyPlan, index: int | None, filename: str, name: str
) -> str:
    """Host confirmation after the signing app submitted a step."""
    if plan.is_single or index is None:
        return (
            f"Sign '{filename}' as \"{name}\"? This applies your electronic "
            "signature and seals the document - it cannot be edited afterwards."
        )
    tail = (
        "This is the last signature: the document is then sealed and cannot be edited."
        if plan.is_last(index)
        else "The next signer signs after you."
    )
    return (
        f"Sign '{filename}' as \"{name}\" ({plan.entries[index].label}, "
        f"{_position(plan, index)})? {tail}"
    )


def step_signed(plan: CeremonyPlan, audit: SignerAudit, next_index: int) -> str:
    """After a step that is not the last: who signed, who is next."""
    return (
        f"Signed by {audit.typed_name}. Next: {plan.entries[next_index].label} "
        "- hand them the device to sign in their own name."
    )


def all_signed(plan: CeremonyPlan) -> str:
    """After the last step: who signed (one signer) or that everyone has."""
    only = plan.entries[0].signed
    if plan.is_single and only is not None:
        return f"Signed by {only.typed_name} on {only.signed_at_utc}"
    return f"All {plan.count} signers have signed"


def status_line(plan: CeremonyPlan, completed: int) -> str | None:
    """'awaiting signature from <label>' while someone still has to sign."""
    current = plan.current(completed)
    if current is None:
        return None
    text = f"awaiting signature from {plan.entries[current].label}"
    if not plan.is_single:
        text += f" ({completed} of {plan.count} signed)"
    return text


def sealed(plan: CeremonyPlan) -> str:
    """Model guidance once the last signer has signed."""
    return (
        f"{all_signed(plan)} and the document is sealed. It is now immutable; "
        "use pdf_export to deliver it."
    )


# How a ceremony ended without a seal. Every one of these follows a rollback,
# so each says the document is editable again.
ELICITATION_BROKEN = (
    "This client advertised elicitation but failed to show the signing "
    "prompt, so signing is unavailable here. The document is editable again "
    "(any signatures from this attempt were discarded); the filled PDF can "
    "be exported with pdf_export and signed elsewhere."
)
DECLINED = (
    "Signing was declined, so the ceremony was cancelled and any signatures "
    "already given in it were discarded. The document is editable again; ask "
    "the user what they'd like to change."
)
FAILED = (
    "Signing failed part-way, so the ceremony was cancelled and any "
    "signatures already given in it were discarded. The document is editable "
    "again; call pdf_request_signature to start over."
)
NO_CHANNEL = (
    "This client supports neither MCP Apps nor elicitation, so there is no "
    "way for the user to sign here. Form filling still works: the edits are "
    "saved and the filled PDF can be exported with pdf_export, then signed "
    "in a client that supports signing."
)
HOST_CONFIRM_DECLINED = (
    "Signing was not confirmed in the host dialog. The document is still "
    "awaiting signature."
)


def failed_because(reason: str) -> str:
    """FAILED, led by the reason the step was rejected."""
    return f"{reason} {FAILED}"


def retries_exhausted(attempts: int) -> str:
    return failed_because(f"The signer's inputs were rejected {attempts} times.")


# When a rollback could not be done (the ceremony had already moved on, or
# the cancel itself failed), the guidance describes the state that is real.
def still_locked(plan: CeremonyPlan, completed: int) -> str:
    """This run's ceremony is still in progress and could not be cancelled."""
    line = status_line(plan, completed) or "awaiting signature"
    return (
        "This signing attempt ended early and could not be cancelled, so the "
        f"document is still locked ({line}). Call pdf_request_signature "
        "again to continue the ceremony with the remaining signers."
    )


def replaced(plan: CeremonyPlan, completed: int) -> str:
    """A newer signing request took over the document while this one ran."""
    line = status_line(plan, completed) or "awaiting signature"
    return (
        "This signing attempt was replaced by a newer signing request for "
        f"the same document, which is still in progress ({line}). Nothing "
        "from this attempt was kept."
    )


STATE_UNKNOWN = (
    "Signing stopped because of a server error, and the document's state "
    "could not be read back. Check it with pdf_list_sessions before trying "
    "again."
)


REOPENED_ELSEWHERE = (
    "This signing attempt ended early; the ceremony had already been "
    "cancelled elsewhere, so the document is editable again."
)


def before_signing(existing_signatures: list[str], earlier_audit_dropped: bool) -> str:
    """Disclosures owed before anyone signs, appended to the guidance."""
    text = ""
    if existing_signatures:
        # A pypdf rewrite at signing time invalidates third-party signatures.
        text += (
            f" IMPORTANT: this document already carries digital signature(s) "
            f"({', '.join(existing_signatures)}) which the new signature will "
            "cryptographically invalidate - make sure the user knows before "
            "they sign."
        )
    if earlier_audit_dropped:
        text += (
            " Note: this document carries an earlier signing record that "
            "could not be verified against this server's seal (the file was "
            "changed after sealing, or sealed elsewhere), so it will not be "
            "carried into the new signature's record."
        )
    return text
