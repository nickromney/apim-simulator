from __future__ import annotations

import json
import logging
import os
import sys
from contextvars import ContextVar, Token
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

import httpx
from fastapi import FastAPI
from opentelemetry import metrics, trace

if TYPE_CHECKING:
    from opentelemetry.sdk.logs import LoggerProvider
    from opentelemetry.sdk.metrics import MeterProvider
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider

_CORRELATION_ID: ContextVar[str | None] = ContextVar("correlation_id", default=None)
_LOGGING_INSTRUMENTED = False
_RUNTIMES: dict[str, ObservabilityRuntime] = {}
_STANDARD_LOG_RECORD_ATTRS = frozenset(logging.makeLogRecord({}).__dict__.keys()) | {"message", "asctime"}


@dataclass(frozen=True)
class ObservabilityRuntime:
    enabled: bool
    service_name: str
    service_version: str
    logger: logging.Logger
    tracer: trace.Tracer
    meter: metrics.Meter
    tracer_provider: TracerProvider | None = None
    meter_provider: MeterProvider | None = None
    logger_provider: LoggerProvider | None = None


class JsonLogFormatter(logging.Formatter):
    def __init__(self, *, service_name: str) -> None:
        super().__init__()
        self._service_name = service_name

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(timespec="milliseconds"),
            "severity": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "service.name": self._service_name,
        }

        correlation_id = getattr(record, "correlation_id", None) or get_correlation_id()
        if correlation_id:
            payload["correlation_id"] = correlation_id

        payload.update(_trace_fields(record))
        payload.update(_extra_fields(record, already_present=set(payload)))

        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        if record.stack_info:
            payload["stack"] = self.formatStack(record.stack_info)

        return json.dumps(payload, default=str, separators=(",", ":"))


class TextLogFormatter(logging.Formatter):
    """One readable line for each record, for a person watching a terminal."""

    def __init__(self) -> None:
        super().__init__(fmt="%(asctime)s %(levelname)s %(message)s", datefmt="%H:%M:%S")

    def format(self, record: logging.LogRecord) -> str:
        fields = record.__dict__
        if fields.get("event.name") == "http.request.completed" and not record.exc_info:
            clock = self.formatTime(record, self.datefmt)
            # A path is caller input: escape what could move the cursor or forge a line.
            path = str(fields["url.path"]).encode("unicode_escape").decode("ascii")
            line = f"{clock} {fields['http.request.method']} {path} {fields['http.response.status_code']}"
            reason = fields.get("apim.result.reason")
            suffix = f"  {reason}" if reason and fields["http.response.status_code"] >= 400 else ""
            return f"{line} {fields['duration_ms']:.0f}ms{suffix}"
        return super().format(record)


def _log_formatter(service_name: str) -> logging.Formatter:
    """`APIM_LOG_FORMAT` is text or json; unset, a terminal gets text and everything else JSON."""
    choice = os.getenv("APIM_LOG_FORMAT", "").strip().lower()
    if choice not in {"text", "json"}:
        choice = "text" if sys.stderr.isatty() else "json"
    return TextLogFormatter() if choice == "text" else JsonLogFormatter(service_name=service_name)


def _trace_fields(record: logging.LogRecord) -> dict[str, Any]:
    """The OpenTelemetry correlation fields, when the instrumentation set them.

    An empty string is treated as absent: the logging instrumentation writes one
    when there is no active span, and an empty trace id in the log is worse than
    no key at all.
    """
    fields = {}
    for name in ("trace_id", "span_id", "trace_sampled"):
        value = getattr(record, name, None)
        if value is not None and value != "":
            fields[name] = value
    return fields


def _extra_fields(record: logging.LogRecord, *, already_present: set[str]) -> dict[str, Any]:
    """Whatever the caller passed as `extra`, minus logging's own attributes."""
    return {
        key: value
        for key, value in record.__dict__.items()
        if key not in _STANDARD_LOG_RECORD_ATTRS
        and key not in already_present
        and not key.startswith("_")
        and value is not None
    }


def _env_true(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def telemetry_enabled() -> bool:
    if _env_true("OTEL_SDK_DISABLED"):
        return False
    return any(
        os.getenv(name, "").strip()
        for name in (
            "OTEL_EXPORTER_OTLP_ENDPOINT",
            "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT",
            "OTEL_EXPORTER_OTLP_METRICS_ENDPOINT",
            "OTEL_EXPORTER_OTLP_LOGS_ENDPOINT",
        )
    )


def set_correlation_id(correlation_id: str) -> Token[str | None]:
    return _CORRELATION_ID.set(correlation_id)


def reset_correlation_id(token: Token[str | None]) -> None:
    _CORRELATION_ID.reset(token)


def get_correlation_id() -> str | None:
    return _CORRELATION_ID.get()


def _logging_level() -> int:
    level_name = os.getenv("LOG_LEVEL") or os.getenv("OTEL_PYTHON_LOG_LEVEL") or "INFO"
    return getattr(logging, level_name.upper(), logging.INFO)


def _configure_logging_instrumentor(tracer_provider: TracerProvider | None) -> None:
    global _LOGGING_INSTRUMENTED
    if _LOGGING_INSTRUMENTED:
        return
    from opentelemetry.instrumentation.logging import LoggingInstrumentor

    def _log_hook(span: Any, record: logging.LogRecord) -> None:
        if span is None or not span.is_recording():
            return
        span_context = span.get_span_context()
        if not span_context.is_valid:
            return
        record.trace_id = format(span_context.trace_id, "032x")
        record.span_id = format(span_context.span_id, "016x")
        record.trace_sampled = bool(span_context.trace_flags.sampled)

    LoggingInstrumentor().instrument(
        tracer_provider=tracer_provider,
        set_logging_format=False,
        enable_log_auto_instrumentation=False,
        log_hook=_log_hook,
    )
    _LOGGING_INSTRUMENTED = True


class _CurrentStderrHandler(logging.StreamHandler):
    """A stderr handler that resolves the stream at emit time, not construction.

    `logging.StreamHandler()` binds whatever `sys.stderr` is when it is built,
    and this handler is built once and kept for the life of the process. So
    anything that replaces sys.stderr afterwards leaves the gateway logging into
    a stream nobody reads, and anything that *closes* the old one makes every
    later log line raise `ValueError: I/O operation on closed file`.

    Found by a mutation run: the clean-test check failed inside the `mutants/`
    copy because logging was first configured under pytest's capture, which
    closes its buffer at teardown, and every later test then tripped over it.
    The same trap applies to any supervisor that reopens the process's streams.
    """

    _apim_stream_handler: bool = False

    def __init__(self) -> None:
        super().__init__()

    @property
    def stream(self):  # type: ignore[override]
        return sys.stderr

    @stream.setter
    def stream(self, value) -> None:
        # StreamHandler.__init__ assigns the stream it resolved; ignore it and
        # keep reading sys.stderr live.
        return


def _configure_named_logger(
    *,
    logger_name: str,
    service_name: str,
    logger_provider: LoggerProvider | None,
    level: int,
    replace_handlers: bool = False,
) -> logging.Logger:
    logger = logging.getLogger(logger_name)
    logger.setLevel(level)
    logger.propagate = False

    if replace_handlers:
        logger.handlers.clear()

    if not any(getattr(handler, "_apim_stream_handler", False) for handler in logger.handlers):
        stream_handler = _CurrentStderrHandler()
        stream_handler._apim_stream_handler = True
        stream_handler.setFormatter(_log_formatter(service_name))
        logger.addHandler(stream_handler)

    if logger_provider is not None and not any(
        getattr(handler, "_apim_otel_handler", False) for handler in logger.handlers
    ):
        from opentelemetry.instrumentation.logging.handler import LoggingHandler

        otel_handler = LoggingHandler(level=logging.NOTSET, logger_provider=logger_provider)
        otel_handler._apim_otel_handler = True  # ty: ignore[missing-attribute]  # ad-hoc marker on third-party handler
        logger.addHandler(otel_handler)

    return logger


def _build_resource(*, service_name: str, service_version: str) -> Resource:
    from opentelemetry.sdk.resources import Resource

    resource_attributes: dict[str, Any] = {
        "service.name": os.getenv("OTEL_SERVICE_NAME", service_name),
        "service.version": service_version,
        "deployment.environment.name": os.getenv("OTEL_DEPLOYMENT_ENVIRONMENT", "local"),
    }
    service_namespace = os.getenv("OTEL_SERVICE_NAMESPACE", "").strip()
    if service_namespace:
        resource_attributes["service.namespace"] = service_namespace
    return Resource.create(resource_attributes)


def configure_observability(*, service_name: str, service_version: str) -> ObservabilityRuntime:
    existing = _RUNTIMES.get(service_name)
    if existing is not None:
        return existing

    enabled = telemetry_enabled()
    tracer_provider: TracerProvider | None = None
    meter_provider: MeterProvider | None = None
    logger_provider: LoggerProvider | None = None

    if enabled:
        shared_runtime = next((runtime for runtime in _RUNTIMES.values() if runtime.enabled), None)
        if shared_runtime is not None:
            tracer_provider = shared_runtime.tracer_provider
            meter_provider = shared_runtime.meter_provider
            logger_provider = shared_runtime.logger_provider
        else:
            # Everything the exporters need is imported here and not at start-up: a gateway with no
            # collector configured never loads the SDK, the OTLP exporters or protobuf. A broken
            # install still fails at start-up when an endpoint is set, because this runs then.
            from opentelemetry import logs as otel_logs
            from opentelemetry.exporter.otlp.proto.http.log_exporter import OTLPLogExporter
            from opentelemetry.exporter.otlp.proto.http.metric_exporter import OTLPMetricExporter
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
            from opentelemetry.sdk.logs import LoggerProvider
            from opentelemetry.sdk.logs.export import BatchLogRecordProcessor
            from opentelemetry.sdk.metrics import MeterProvider
            from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import BatchSpanProcessor

            resource = _build_resource(service_name=service_name, service_version=service_version)

            tracer_provider = TracerProvider(resource=resource)
            tracer_provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
            trace.set_tracer_provider(tracer_provider)

            metric_reader = PeriodicExportingMetricReader(
                OTLPMetricExporter(),
                export_interval_millis=int(os.getenv("OTEL_METRIC_EXPORT_INTERVAL_MS", "30000")),
            )
            meter_provider = MeterProvider(resource=resource, metric_readers=[metric_reader])
            metrics.set_meter_provider(meter_provider)

            logger_provider = LoggerProvider(resource=resource)
            logger_provider.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter()))
            otel_logs.set_logger_provider(logger_provider)

    if enabled:
        # With no tracer provider no span is ever recording, so the hook the instrumentor installs
        # on the log record factory returns before it changes a record: skip it (and its import).
        _configure_logging_instrumentor(tracer_provider)
    log_level = _logging_level()
    logger = _configure_named_logger(
        logger_name=service_name,
        service_name=service_name,
        logger_provider=logger_provider,
        level=log_level,
    )
    for logger_name in ("uvicorn", "uvicorn.error"):
        _configure_named_logger(
            logger_name=logger_name,
            service_name=service_name,
            logger_provider=logger_provider,
            level=log_level,
            replace_handlers=True,
        )

    runtime = ObservabilityRuntime(
        enabled=enabled,
        service_name=service_name,
        service_version=service_version,
        logger=logger,
        tracer=trace.get_tracer(service_name, service_version),
        meter=metrics.get_meter(service_name, service_version),
        tracer_provider=tracer_provider,
        meter_provider=meter_provider,
        logger_provider=logger_provider,
    )
    _RUNTIMES[service_name] = runtime
    return runtime


def instrument_fastapi_app(app: FastAPI, telemetry: ObservabilityRuntime) -> None:
    if not telemetry.enabled or getattr(app.state, "_otel_fastapi_instrumented", False):
        return
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(
        app,
        tracer_provider=telemetry.tracer_provider,
        meter_provider=telemetry.meter_provider,
        exclude_spans=["receive", "send"],
    )
    app.state._otel_fastapi_instrumented = True


def instrument_httpx_client(client: httpx.AsyncClient | httpx.Client, telemetry: ObservabilityRuntime) -> None:
    if not telemetry.enabled or getattr(client, "_otel_httpx_instrumented", False):
        return
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor

    HTTPXClientInstrumentor.instrument_client(
        client,
        tracer_provider=telemetry.tracer_provider,
        meter_provider=telemetry.meter_provider,
    )
    client._otel_httpx_instrumented = True  # ty: ignore[invalid-assignment]  # ad-hoc marker on httpx client


def _span_attribute_value(value: Any) -> Any:
    """What to set on a span for a value: scalars and all-scalar lists as they are, else text; None to skip."""
    if value is None or isinstance(value, bool | str | int | float):
        return value
    if isinstance(value, list):
        if not value:
            return None
        if all(isinstance(item, bool | str | int | float) for item in value):
            return value
    return str(value)


def set_current_span_attributes(**attributes: Any) -> None:
    span = trace.get_current_span()
    if span is None or not span.is_recording():
        return
    for key, value in attributes.items():
        attribute = _span_attribute_value(value)
        if attribute is not None:
            span.set_attribute(key, attribute)
