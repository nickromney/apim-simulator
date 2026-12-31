"""What a policy is and what it runs against.

The request, the runtime and its trace, the parsed document, and the bases that
every policy, condition and deferred action extends. Nothing here knows about a
particular policy element, so every other policy module can import it.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable, Callable, Iterator, MutableMapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any, overload

import httpx
from fastapi import HTTPException

from app.apim_expr import build_expression_context, evaluate_apim_condition
from app.apim_expr_dotnet import DOTNET_WHITESPACE
from app.config import GatewayConfig
from app.latin1_best_fit import latin1_best_fit


@dataclass(frozen=True)
class ResponseSpec:
    status_code: int
    headers: dict[str, str] | MultiValueMap
    body: bytes = b""
    media_type: str | None = None
    # ASGI's http.response.start has no reason-phrase field; retain the APIM
    # value for direct policy consumers while the live server selects its
    # standard phrase.
    reason: str | None = None


# A line break that folds a value onto the next line.
_FOLD = re.compile(r"\r\n(?=[ \t])")


def sent_header_value(value: str) -> str:
    """A header value as the gateway writes it: one byte a character, by .NET's Latin-1 best fit.

    A live gateway sent `L` for `Ł`, `?` for `€` and a value folded over two lines as one with three
    spaces (2026-12-17 and 2026-12-18).
    """
    if blank_header_value(value):
        # A value of whitespace alone was sent as it was, untrimmed (2026-12-18).
        return latin1_best_fit(value)
    # Without a CR LF there is no fold to replace, so the pattern is not run.
    text = (_FOLD.sub("  ", value) if "\r\n" in value else value).strip(" \t")
    return text if text.isascii() else latin1_best_fit(text)


def blank_header_value(value: str) -> bool:
    """True for a value of whitespace alone, which a live gateway did not check and left out of replies (2026-12-18)."""
    return not value.strip(DOTNET_WHITESPACE)


# Headers sent one line per value rather than comma-joined.
_SEPARATE_LINES = frozenset(
    {
        "content-type",  # a live gateway sent repeated Content-Type lines apart (2026-12-11)
        "cookie",
        "date",
        "expires",
        "if-modified-since",
        "if-unmodified-since",
        "last-modified",
        "proxy-authenticate",
        "retry-after",
        "set-cookie",
        "user-agent",
        "warning",
        "www-authenticate",
    }
)


class MultiValueMap(MutableMapping[str, str]):
    """Case-insensitive HTTP collection retaining every value.

    APIM exposes headers and query values as ``string[]``. Policy code still
    needs a convenient scalar view for existing gateway plumbing, so indexing
    and ``get`` return the APIM comma-joined representation while expressions
    use ``as_dict_lists`` and see the underlying arrays.
    """

    def __init__(self, values: MutableMapping[str, Any] | dict[str, Any] | None = None):
        self._values: dict[str, tuple[str, list[str]]] = {}
        # Lowered name -> the spelling it is stored under. __setitem__,
        # __delitem__ and clear are the only writers of either dict; keep it that way.
        self._stored: dict[str, str] = {}
        for key, value in (values or {}).items():
            self[key] = value

    # Every lookup lowers `str(key)`; an exact str is its own str(), so the call is skipped for one.
    # These methods are on every request's path, so each spells the lookup out rather than calling
    # _stored_key.

    def _stored_key(self, key: str) -> str | None:
        return self._stored.get(key.lower() if type(key) is str else str(key).lower())

    def __getitem__(self, key: str) -> str:
        stored = self._stored.get(key.lower() if type(key) is str else str(key).lower())
        if stored is None:
            raise KeyError(key)
        return ",".join(self._values[stored][1])

    def __setitem__(self, key: str, value: Any) -> None:
        name = key if type(key) is str else str(key)
        lowered = name.lower()
        stored = self._stored.get(lowered) or name
        values = value if isinstance(value, (list, tuple)) else [value]
        self._values[stored] = (stored, [str(item) for item in values])
        # `stored` is filed under its own lowered spelling, which is `lowered`.
        self._stored[lowered] = stored

    def __delitem__(self, key: str) -> None:
        lowered = key.lower() if type(key) is str else str(key).lower()
        stored = self._stored.get(lowered)
        if stored is None:
            raise KeyError(key)
        del self._values[stored]
        del self._stored[lowered]

    def clear(self) -> None:
        """Every name at once. MutableMapping's clear pops them one by one, reading each joined value, to the same end."""
        self._values.clear()
        self._stored.clear()

    def __iter__(self) -> Iterator[str]:
        return iter(self._values)

    def __len__(self) -> int:
        return len(self._values)

    @overload
    def get_list(self, key: str) -> list[str] | None: ...

    @overload
    def get_list(self, key: str, default: list[str]) -> list[str]: ...

    @overload
    def get_list(self, key: str, default: None) -> list[str] | None: ...

    def get_list(self, key: str, default: list[str] | None = None) -> list[str] | None:
        stored = self._stored.get(key.lower() if type(key) is str else str(key).lower())
        if stored is None:
            return default
        return list(self._values[stored][1])

    def set_list(self, key: str, values: list[str]) -> None:
        self[key] = values

    def as_dict_lists(self) -> dict[str, list[str]]:
        return {name: list(values) for name, (_, values) in self._values.items()}

    def as_pairs(self) -> list[tuple[str, str]]:
        return [(name, value) for name, (_, values) in self._values.items() for value in values]

    def as_header_pairs(self, *, to_caller: bool = False) -> list[tuple[str, str]]:
        """Each header as sent; `to_caller` leaves out a value of whitespace alone, as a live gateway did (2026-12-18)."""
        pairs: list[tuple[str, str]] = []
        for name, (_, values) in self._values.items():
            lines = values if name.lower() in _SEPARATE_LINES else [",".join(values)]
            pairs.extend(
                (name, sent_header_value(line)) for line in lines if not (to_caller and blank_header_value(line))
            )
        return pairs

    def copy(self) -> MultiValueMap:
        """An independent map with the same names, spellings, values and order.

        Built from the two dicts directly: each stored spelling is already the
        only one for its lowered name and each value is already a string, so
        setting the names one by one would rebuild exactly these.
        """
        clone = MultiValueMap.__new__(MultiValueMap)
        clone._values = {name: (stored, list(values)) for name, (stored, values) in self._values.items()}
        clone._stored = dict(self._stored)
        return clone


@dataclass(init=False)
class PolicyRequest:
    method: str
    path: str
    query: MultiValueMap
    headers: MultiValueMap
    variables: dict[str, Any]
    body: bytes = b""
    response_status_code: int | None = None
    response_headers: MutableMapping[str, str] | None = None
    response_body: bytes = b""
    response_media_type: str | None = None
    # Which policy section is executing. Policies that act on "the message"
    # (set-body, validate-content) act on the response in outbound.
    section: str = "inbound"
    # `variables` is what the gateway knows of the call. What policies set by name is kept here and nowhere else,
    # so no name a policy picks, or takes from the caller, can reach the gateway's own.
    policy_variables: dict[str, Any] = field(default_factory=dict)

    def __init__(
        self,
        method: str,
        path: str,
        query: MutableMapping[str, Any],
        headers: MutableMapping[str, Any],
        variables: dict[str, Any],
        body: bytes = b"",
        response_status_code: int | None = None,
        response_headers: MutableMapping[str, str] | None = None,
        response_body: bytes = b"",
        response_media_type: str | None = None,
        section: str = "inbound",
        policy_variables: dict[str, Any] | None = None,
    ) -> None:
        self.method = method
        self.path = path
        # Callers may pass plain dicts; the request always holds multi-value maps.
        self.query = query if isinstance(query, MultiValueMap) else MultiValueMap(query)
        self.headers = headers if isinstance(headers, MultiValueMap) else MultiValueMap(headers)
        self.variables = variables
        self.body = body
        self.response_status_code = response_status_code
        self.response_headers = response_headers
        self.response_body = response_body
        self.response_media_type = response_media_type
        self.section = section
        self.policy_variables = policy_variables if policy_variables is not None else {}

    @property
    def in_outbound(self) -> bool:
        return self.section in {"outbound", "on-error"}


class WaitClaim:
    """One wait for="any": the index of its first child to finish, once one has."""

    __slots__ = ("winner",)

    def __init__(self) -> None:
        self.winner: int | None = None


# The for="any" waits the running task is a child of, outermost first, each with this task's
# child index. Each child task runs in a copied context, so nested waits and other requests
# never see each other's entries.
WAIT_CHILD_OF: ContextVar[tuple[tuple[WaitClaim, int], ...]] = ContextVar("apim_wait_child_of", default=())


# Set in each child of a wait: a forward-request there calls the backend at once, beside its siblings.
IN_WAIT: ContextVar[bool] = ContextVar("apim_in_wait", default=False)


def abandoned_by_wait() -> bool:
    """Whether a wait for="any" that this task runs under has already gone with another child."""
    return any(claim.winner is not None and claim.winner != index for claim, index in WAIT_CHILD_OF.get())


class WaitVariables(dict[str, Any]):
    """`req.variables` while a wait runs: changes from an abandoned child are dropped.

    A live gateway never set an abandoned child's variable (2026-12-12), but the simulator wakes
    the wait a loop turn or more after the first child finishes. Guarding the dict itself covers
    every policy a `choose` inside a wait may hold, without each one calling a helper. Outside a
    wait `req.variables` is a plain dict, so this costs nothing there.
    """

    __slots__ = ()

    def __setitem__(self, key: str, value: Any) -> None:
        if not abandoned_by_wait():
            super().__setitem__(key, value)

    def __delitem__(self, key: str) -> None:
        if not abandoned_by_wait():
            super().__delitem__(key)

    def pop(self, key: str, *default: Any) -> Any:  # ty: ignore[incompatible-method-override] - dict.pop's overloads, one body
        if abandoned_by_wait():
            return self[key] if key in self or not default else default[0]
        return super().pop(key, *default)

    def popitem(self) -> tuple[str, Any]:
        if abandoned_by_wait():
            return next(reversed(self.items()))
        return super().popitem()

    def setdefault(self, key: str, default: Any = None) -> Any:
        if abandoned_by_wait():
            return self.get(key, default)
        return super().setdefault(key, default)

    def update(self, *args: Any, **kwargs: Any) -> None:
        if not abandoned_by_wait():
            super().update(*args, **kwargs)

    def clear(self) -> None:
        if not abandoned_by_wait():
            super().clear()

    def __ior__(self, other: Any) -> WaitVariables:
        self.update(other)
        return self


@dataclass
class PolicyTraceCollector:
    steps: list[dict[str, Any]] = field(default_factory=list)
    variable_writes: list[dict[str, Any]] = field(default_factory=list)
    jwt_validations: list[dict[str, Any]] = field(default_factory=list)
    send_requests: list[dict[str, Any]] = field(default_factory=list)
    selected_backend: dict[str, Any] | None = None
    # What listTrace returns: entries in Azure's shape, in the order they happened.
    entries: list[dict[str, Any]] = field(default_factory=list)
    started: float = field(default_factory=time.perf_counter)


@dataclass
class PolicyRuntime:
    gateway_config: GatewayConfig | None = None
    policy_named_values_resolved: bool = False
    http_client: httpx.AsyncClient | None = None
    timeout_seconds: float = 30.0
    trace: PolicyTraceCollector | None = None
    openid_cache: dict[str, Any] = field(default_factory=dict)
    response_cache: dict[str, Any] = field(default_factory=dict)
    value_cache: dict[str, Any] = field(default_factory=dict)
    # Slots taken per limit-concurrency key, shared by every request of the app.
    concurrency_slots: dict[str, int] = field(default_factory=dict)
    # Value-cache keys this request looked up and missed; see CacheLookupValue.
    missed_cache_keys: set[str] = field(default_factory=set)
    backend_variable_initializers: list[tuple[str, Any]] = field(default_factory=list)
    deferred_actions: list[Any] = field(default_factory=list)
    llm_metric_emitter: Any = None
    background_tasks: set[asyncio.Task] = field(default_factory=set)
    custom_metric_emitter: Any = None
    tls_client_pool: Any = None
    clock: Callable[[], float] | None = None
    sleep: Callable[[float], Awaitable[None]] | None = None
    # Calls the backend now, for a forward-request inside a wait; elsewhere the pipeline calls it after the section.
    forward: Callable[[], Awaitable[None]] | None = None


class DeferredPolicyAction:
    def on_backend_response(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:
        """Called with the backend's response before outbound runs, for what outbound policies may read."""

    def finalize(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> None:  # pragma: no cover
        raise NotImplementedError


class Condition:
    def __call__(self, req: PolicyRequest) -> bool:  # pragma: no cover
        raise NotImplementedError


@dataclass(frozen=True)
class Always(Condition):
    def __call__(self, req: PolicyRequest) -> bool:
        return True


@dataclass(frozen=True)
class BooleanConstant(Condition):
    value: bool

    def __call__(self, req: PolicyRequest) -> bool:
        return self.value


@dataclass(frozen=True)
class HeaderEquals(Condition):
    name: str
    value: str

    def __call__(self, req: PolicyRequest) -> bool:
        return req.headers.get(self.name, "") == self.value


@dataclass(frozen=True)
class HeaderStartsWith(Condition):
    name: str
    prefix: str

    def __call__(self, req: PolicyRequest) -> bool:
        return req.headers.get(self.name, "").startswith(self.prefix)


@dataclass(frozen=True)
class QueryEquals(Condition):
    name: str
    value: str

    def __call__(self, req: PolicyRequest) -> bool:
        return req.query.get(self.name, "") == self.value


@dataclass(frozen=True)
class MethodIs(Condition):
    method: str

    def __call__(self, req: PolicyRequest) -> bool:
        return req.method.upper() == self.method.upper()


@dataclass(frozen=True)
class PathStartsWith(Condition):
    prefix: str

    def __call__(self, req: PolicyRequest) -> bool:
        return req.path.startswith(self.prefix)


@dataclass(frozen=True)
class ExpressionCondition(Condition):
    expression: str

    def __call__(self, req: PolicyRequest) -> bool:
        return evaluate_apim_condition(self.expression, build_expression_context(req))


def parse_condition(expr: str | None) -> Condition:
    """Parse a `<when condition="...">` expression.

    A condition is required. An `@`-prefixed one is a policy expression
    evaluated at request time, and the choose policy also accepts the Boolean
    constants true and false. The old simulator-only comparison mini-language
    is rejected.
    """
    if expr is None or not expr.strip():
        raise HTTPException(status_code=500, detail="choose when requires condition")

    expr = expr.strip()
    if expr.lower() in {"true", "false"}:
        return BooleanConstant(value=expr.lower() == "true")
    if expr.startswith("@"):
        return ExpressionCondition(expression=expr)
    raise HTTPException(status_code=500, detail=f"Unsupported policy condition: {expr}")


class PolicyNode:
    def apply(
        self, req: PolicyRequest, runtime: PolicyRuntime | None = None
    ) -> ResponseSpec | None:  # pragma: no cover
        raise NotImplementedError

    async def apply_async(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        return self.apply(req, runtime)


def _annotate_policy_node(node: PolicyNode, *, policy_id: str | None, path: str) -> PolicyNode:
    """Attach parser metadata without changing the public node dataclasses."""
    object.__setattr__(node, "_policy_id", policy_id or "")
    object.__setattr__(node, "_policy_path", path)
    return node


@dataclass(frozen=True)
class NoOp(PolicyNode):
    def apply(self, req: PolicyRequest, runtime: PolicyRuntime | None = None) -> ResponseSpec | None:
        return None


@dataclass(frozen=True)
class PolicyDocument:
    inbound: list[PolicyNode]
    backend: list[PolicyNode]
    outbound: list[PolicyNode]
    on_error: list[PolicyNode]
    sections_present: frozenset[str] = frozenset()
    named_values_resolved: bool = False
    # Where the document was authored (global, product:<id>, api:<id>,
    # operation:<api>/<op>). Subscription throttles count per scope.
    scope: str = ""
