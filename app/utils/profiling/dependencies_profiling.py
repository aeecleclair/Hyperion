from collections.abc import AsyncGenerator
from typing import Annotated

from fastapi import Depends, Header

from app.core.utils.config import Settings
from app.dependencies import get_settings
from app.utils.profiling.profiler import profiling_enabled


async def enable_profiling(
    x_profiling: Annotated[bool, Header()] = False,
    settings: Settings = Depends(get_settings),
) -> AsyncGenerator[None]:
    """
    Enable profiling for the current request context based on the header and settings.

    The `x_profiling` header can be used to explicitly enable profiling for the request.
    Profiling will also be enabled if the global profiling settings are enabled.
    """
    enabled = x_profiling or (
        settings.PROFILING_SETTINGS is not None
        and settings.PROFILING_SETTINGS.profiling_enabled
    )

    token = profiling_enabled.set(enabled)

    try:
        yield
    finally:
        profiling_enabled.reset(token)


ProfilingDependency = Annotated[
    None,
    Depends(enable_profiling),
]
