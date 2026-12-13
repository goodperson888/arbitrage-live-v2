"""Read-only execution diagnostics. Never imports or changes trading state."""

from .observer import ExecutionTelemetry

__all__ = ['ExecutionTelemetry']
