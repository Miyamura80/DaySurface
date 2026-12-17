"""The PDF form and signing core: open, fill, sign and export documents.

Provider-free (isolation seam, enforced by import-linter): nothing in this
package imports Gmail. The only Gmail adapter is ``services/pdf_gmail_bridge.py``,
outside the package, which registers on the ports in ``ports.py``.

``discover_services`` imports only top-level ``services.*`` modules, so this
package imports the modules that register something: the two ``@service``
modules and the provider-free source resolvers / download destination.
"""

from services.pdf import download, forms_svc, sessions_svc, sources

__all__ = ["download", "forms_svc", "sessions_svc", "sources"]
