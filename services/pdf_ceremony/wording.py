"""Every sentence the ceremony shows about its steps, in one place.

The app tools, the elicitation fallback, ``pdf_request_signature`` and
``pdf_list_sessions`` all describe the same "signer i of n, who, is this the
last one" facts; they pick a phrasing here instead of rebuilding it.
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
