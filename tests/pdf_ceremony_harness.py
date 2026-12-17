"""Shared setup for the multi-party signing tests (director then witness)."""

from models.pdf_signing import (
    PdfRequestSignatureInput,
    SignaturePlacement,
    SignerFields,
    SignerSpec,
    WitnessInput,
)
from services.pdf_ceremony import sign_step
from services.pdf_forms_svc import pdf_request_signature
from tests.pdf_fixtures import make_share_certificate_pdf
from tests.pdf_harness import PdfSigningTestBase

DIRECTOR = "Eito Miyamura"
WITNESS = "Jane Witness"
ADDRESS = "1 Example Street, London, EC1A 1AA"


def director_and_witness(**witness_fields) -> list[SignerSpec]:
    fields = witness_fields or {
        "name_field": "witness_name",
        "address_field": "witness_address",
    }
    return [
        SignerSpec(
            role="director",
            placement=SignaturePlacement(field_name="director_signature"),
        ),
        SignerSpec(
            role="witness",
            placement=SignaturePlacement(field_name="witness_signature"),
            fields=SignerFields(**fields),
        ),
    ]


class CeremonyTestBase(PdfSigningTestBase):
    def _request_plan(self, doc_id: str, signers: list[SignerSpec]):
        return pdf_request_signature(
            PdfRequestSignatureInput(user_id="u1", doc_id=doc_id, signers=signers)
        )

    def _open_certificate(self) -> str:
        opened = self._open(make_share_certificate_pdf(), filename="cert.pdf")
        self._request_plan(opened.doc_id, director_and_witness())
        return opened.doc_id

    def _step(
        self,
        doc_id: str,
        name: str,
        *,
        witness_address: str | None = None,
        witness_present: bool = False,
        **kw,
    ):
        if witness_address is not None or witness_present:
            kw["witness"] = WitnessInput(
                address=witness_address or "", present=witness_present
            )
        return sign_step(
            doc_id=doc_id,
            user_id="u1",
            typed_name=name,
            consent=True,
            channel="app",
            confirmed_via_elicitation=False,
            **kw,
        )
