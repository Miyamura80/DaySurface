"""Service registry - pure business logic with no transport awareness."""

import importlib
import pkgutil
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any


@dataclass
class ServiceEntry:
    name: str
    description: str
    input_model: type
    output_model: type
    func: Callable[..., Any]
    mutating: bool = False
    # Sell-side (x402) pricing. ``price`` is the per-call amount as a positive
    # decimal string in units of ``asset`` (e.g. "0.001" USDC); ``None`` means
    # the service is free and stays on the daily-quota path. A priced service is
    # gated by the x402 paywall on the HTTP and MCP transports instead. Validated
    # at registration by :func:`service`.
    price: str | None = None
    asset: str = "USDC"


class ModelFacingError(Exception):
    """A failure whose text is written for the model (or API caller) to read.

    Transports may show ``str(exc)`` verbatim: on MCP it is the only
    exception text that crosses the SDK's sanitization (see
    ``mcp_server/_tool_errors.py``). The contract is on the raiser: the message
    is composed here, in first-party code, and NEVER wraps third-party text
    (``str()`` of an HTTP-client, SDK, parser, or OS error), which can carry
    hostnames, pinned IPs, server paths, or credentials. Internal faults
    (config errors, missing adapters, upstream protocol surprises) must not
    subclass this - they stay sanitized.
    """


class InvalidArgument(ModelFacingError, ValueError):  # noqa: N818 - name shared across the template family
    """A service rejected one of its arguments; the caller can correct it.

    Also a ``ValueError`` so existing ``except ValueError`` callers keep
    working. REST answers 400 (``api_server.middleware.error_handler``).
    ``side_effects_possible`` records at raise time whether an earlier upstream
    write in the same call already landed, as ``ClientRefusalError`` does.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.side_effects_possible = upstream_write_done()


class ConnectRequiredError(ModelFacingError):
    """A service call requires the user to first complete an external connect flow.

    Transport-agnostic contract: each integration that links a third-party
    account (Gmail today; any future OAuth-backed service) raises its own
    subclass so transports can offer a recovery affordance without importing
    the feature - the MCP layer converts this into a SEP-1036 URL elicitation
    carrying ``build_auth_url()``. Two obligations on subclasses:

    - ``message`` must itself be a self-recovering script (what tool to call,
      what to do with the URL, then retry), because for hosts with no native
      affordance the exception text is the only channel that reaches them.
    - ``build_auth_url()`` returns the URL where the user completes the flow,
      or None when the flow is unconfigured in this deployment.
    """

    def __init__(self, user_id: str, message: str, *, elicitation_message: str) -> None:
        self.user_id = user_id
        self.elicitation_message = elicitation_message
        super().__init__(message)

    def build_auth_url(self) -> str | None:
        """Return the connect-flow URL for this user, or None if unconfigured."""
        raise NotImplementedError


class RetryLaterError(ModelFacingError):
    """An upstream refused the call for now (e.g. a rate limit) after retries.

    Transport-agnostic contract: re-running the same call immediately would
    only be refused again, so transports surface the message (which must say
    when to retry) instead of falling back to another attempt.

    ``side_effects_possible`` says whether an earlier upstream write in the same
    service call may already have landed (e.g. a draft created, then the
    re-read refused). Idempotency keeps the key claimed when it is, so a
    same-key retry cannot repeat the write. Defaults to the safe answer.
    """

    def __init__(self, message: str, *, side_effects_possible: bool = True) -> None:
        super().__init__(message)
        self.side_effects_possible = side_effects_possible


class ClientRefusalError(ModelFacingError, ValueError):
    """The service refused the call for a reason the caller can act on.

    Raised before the call's own write, so nothing changed upstream unless an
    earlier write in the same call already landed; ``side_effects_possible``
    records that at raise time, as ``RetryLaterError`` does. The message is
    what the model or client reads, so it says what to do next. ``http_status``
    is the code the HTTP transport answers with.
    """

    http_status = 400

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.side_effects_possible = upstream_write_done()


# Whether an upstream write succeeded in the current context: a Gmail write, or
# a settled payment. Each records itself; the idempotency layer scopes it to
# one call and keeps the key claimed when a refusal followed a write.
_upstream_write_done: ContextVar[bool] = ContextVar(
    "upstream_write_done", default=False
)


def record_upstream_write() -> None:
    _upstream_write_done.set(True)


def upstream_write_done() -> bool:
    return _upstream_write_done.get()


@contextmanager
def upstream_write_scope() -> Iterator[None]:
    """Track upstream writes from a clean slate for the duration of the block."""
    token = _upstream_write_done.set(False)
    try:
        yield
    finally:
        _upstream_write_done.reset(token)


_registry: list[ServiceEntry] = []
_discovered: bool = False


def _validate_price(name: str, price: str) -> None:
    """Reject a service registered with an empty or non-positive price.

    A malformed price would otherwise mark the service paid and let the paywall
    fall back to the x402 config's default amount, silently charging the wrong
    figure. Fail loudly at import time instead.
    """
    try:
        value = Decimal(price)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise ValueError(
            f"@service({name!r}) price must be a decimal string, got {price!r}"
        ) from exc
    # Decimal accepts "NaN"/"Infinity" without raising; reject them before the
    # comparison below (NaN <= 0 itself raises InvalidOperation) so a priced
    # service can never advertise a non-finite x402 amount.
    if not value.is_finite():
        raise ValueError(
            f"@service({name!r}) price must be a finite amount, got {price!r}"
        )
    if value <= 0:
        raise ValueError(
            f"@service({name!r}) price must be a positive amount, got {price!r}"
        )


def service(
    *,
    name: str,
    description: str,
    input_model: type,
    output_model: type,
    mutating: bool = False,
    price: str | None = None,
    asset: str = "USDC",
):
    """Decorator that registers a function as a service.

    Set ``mutating=True`` for services with side effects (create/charge/send)
    so the HTTP transport enforces ``Idempotency-Key`` and replays the stored
    response on retries. Leave it ``False`` (the default) for pure/read-only
    services. On MCP, the flag also gates the enhancer crash-fallback
    (``mcp_server/_tool_factory.py``): a mutating service is never silently
    re-executed - the fallback reuses the already-completed ``tool.call()``
    result or propagates the enhancer error. CLI behavior is unchanged.

    Set ``price`` (a decimal string like "0.001", in units of ``asset``) to
    sell the tool via the x402 paywall: HTTP and MCP calls must carry a valid
    ``X-PAYMENT`` header, which the server verifies and settles before running
    the service. Priced services bypass the free daily quota. Leaving ``price``
    as ``None`` keeps the service free and quota-limited. The paywall only
    activates when x402 is enabled in config, so a priced service still runs
    free (quota-limited) on a deployment that hasn't turned x402 on - the
    template keeps working with no wallet configured. CLI is never gated.
    """
    if price is not None:
        _validate_price(name, price)

    def decorator(func):
        _registry.append(
            ServiceEntry(
                name=name,
                description=description,
                input_model=input_model,
                output_model=output_model,
                func=func,
                mutating=mutating,
                price=price,
                asset=asset,
            )
        )
        return func

    return decorator


def discover_services() -> None:
    """Import every ``services`` module, sub-packages included, so @service
    decorators and port registrations run.

    Recursive, so a module added under a sub-package (``services/pdf/``)
    registers without being listed anywhere. Idempotent: safe to call from
    multiple transports during startup.
    """
    global _discovered
    if _discovered:
        return
    for module_info in pkgutil.walk_packages(__path__, prefix="services."):
        importlib.import_module(module_info.name)  # noqa: TID251 - service auto-discovery so @service decorators register on startup
    _discovered = True


def get_registry() -> list[ServiceEntry]:
    """Return all registered services."""
    return list(_registry)
