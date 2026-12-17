"""The PDF form and signing core: open, fill, sign and export documents.

Provider-free (isolation seam, enforced by import-linter): nothing in this
package imports Gmail. The only Gmail adapter is
``services/pdf_gmail_bridge.py``, outside the package, which registers on the
ports in ``ports.py``.

Deliberately empty: ``discover_services`` walks sub-packages, so every
``@service`` module and port adapter here registers without being listed,
and importing one module (``services.pdf.repo``) loads nothing else.
"""
