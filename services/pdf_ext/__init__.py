"""Provider-free PDF adapters and session tools.

Part of the PDF core (isolation seam): no Gmail imports. ``discover_services``
imports only top-level ``services.*`` modules, so this package imports its
own modules here - registering the upload/url source resolvers and the
download destination handler on the ports in ``services/pdf_ports.py``, and
the ``pdf_list_sessions`` service.
"""

from services.pdf_ext import download, sessions_svc, sources

__all__ = ["download", "sessions_svc", "sources"]
