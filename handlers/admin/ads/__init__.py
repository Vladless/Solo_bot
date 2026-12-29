__all__ = ("router",)

from . import contests
from .ads_handler import router


router.include_router(contests.router)
