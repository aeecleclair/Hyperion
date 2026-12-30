from collections.abc import Callable
from contextvars import ContextVar
from functools import wraps
from inspect import iscoroutinefunction
from typing import ParamSpec, TypeVar

from opentelemetry import trace

# Context variable to control whether profiling is enabled for the current execution context.
profiling_enabled: ContextVar[bool] = ContextVar(
    "profiling_enabled",
    default=False,
)

P = ParamSpec("P")
R = TypeVar("R")


def profile(
    name: str | None = None,
) -> Callable[[Callable[P, R]], Callable[P, R]]:
    """
    Decorator to profile a function using OpenTelemetry.

    Profiling is controlled by the `profiling_enabled` context variable.
    """

    def decorator(func: Callable[P, R]) -> Callable[P, R]:
        tracer = trace.get_tracer("hyperion")
        span_name = name or getattr(func, "__qualname__", func.__name__)  # ty: ignore[unresolved-attribute]

        if iscoroutinefunction(func):

            @wraps(func)
            async def async_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
                if not profiling_enabled.get():
                    return await func(*args, **kwargs)  # ty: ignore[unsound-return-statement]

                with tracer.start_as_current_span(
                    span_name,
                    record_exception=True,
                    set_status_on_exception=True,
                ):
                    return await func(*args, **kwargs)  # ty: ignore[unsound-return-statement]

            return async_wrapper  # ty: ignore[invalid-return-type]

        @wraps(func)
        def sync_wrapper(*args: P.args, **kwargs: P.kwargs) -> R:
            if not profiling_enabled.get():
                return func(*args, **kwargs)

            with tracer.start_as_current_span(
                span_name,
                record_exception=True,
                set_status_on_exception=True,
            ):
                return func(*args, **kwargs)

        return sync_wrapper

    return decorator
