"""Reject Gmail API parameters the real discovery client would reject.

The fake resource methods take ``**kwargs``, so on their own they accept any
keyword. The real ``googleapiclient`` client checks every keyword against
Gmail's discovery document when it builds a request, and raises ``TypeError``
for an unknown one. ``gmail_list_drafts`` once passed ``metadataHeaders`` to
``drafts.get`` (a ``messages.get``-only parameter), and the e2e tier could not
see it. ``validated`` makes every fake method apply the real check, against
the discovery document bundled with ``googleapiclient``.

The document is read on the first faked call, never at import, so importing
this module stays inert (see ``backend.py``).
"""

from __future__ import annotations

import functools
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

_T = TypeVar("_T", bound=type)


@functools.cache
def _discovery() -> dict[str, Any]:
    import googleapiclient  # noqa: PLC0415 - deferred: only faked runs need the SDK

    path = (
        Path(googleapiclient.__file__).parent
        / "discovery_cache"
        / "documents"
        / "gmail.v1.json"
    )
    return json.loads(path.read_text())


@functools.cache
def _allowed(resource_path: str, method: str) -> frozenset[str] | None:
    """Parameter names Gmail accepts for ``<resource_path>.<method>``.

    None when ``method`` is not an API method (a sub-resource accessor such
    as ``messages().attachments()``), which takes no parameters to check.
    """
    doc = _discovery()
    node: dict[str, Any] = doc
    for name in resource_path.split("."):
        node = node["resources"][name]
    spec = node.get("methods", {}).get(method)
    if spec is None:
        return None
    from googleapiclient.discovery import (  # noqa: PLC0415 - deferred like _discovery
        HTTP_PAYLOAD_METHODS,
        STACK_QUERY_PARAMETERS,
    )

    allowed = (
        set(spec.get("parameters", {}))
        | set(doc.get("parameters", {}))
        | set(STACK_QUERY_PARAMETERS)
    )
    # Mirrors googleapiclient.discovery._fix_up_parameters and
    # _fix_up_media_upload, using its own constants: undocumented stack query
    # parameters on every method, ``body`` only on payload methods that define
    # a request, the media keywords only on methods that take an upload.
    if spec.get("httpMethod") in HTTP_PAYLOAD_METHODS and "request" in spec:
        allowed.add("body")
    if "mediaUpload" in spec:
        allowed |= {"media_body", "media_mime_type"}
    return frozenset(allowed)


def check(resource_path: str, method: str, kwargs: dict[str, Any]) -> None:
    """Raise ``TypeError`` like googleapiclient for a parameter Gmail lacks."""
    allowed = _allowed(resource_path, method)
    if allowed is None:
        return
    unknown = sorted(set(kwargs) - allowed)
    if unknown:
        raise TypeError(f"Got an unexpected keyword argument {unknown[0]}")


def validated(resource_path: str) -> Callable[[_T], _T]:
    """Class decorator: check the kwargs of every public fake method."""

    def wrap(cls: _T) -> _T:
        for name, fn in list(vars(cls).items()):
            if name.startswith("_") or not callable(fn):
                continue

            def make(method: str, inner: Callable[..., Any]) -> Callable[..., Any]:
                @functools.wraps(inner)
                def guarded(self: Any, *args: Any, **kwargs: Any) -> Any:
                    check(resource_path, method, kwargs)
                    return inner(self, *args, **kwargs)

                return guarded

            setattr(cls, name, make(name, fn))
        return cls

    return wrap
