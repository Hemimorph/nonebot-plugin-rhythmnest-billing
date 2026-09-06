from nonebot import require

require("nonebot_plugin_alconna")

from .client import BillingError as BillingError
from .commands import __plugin_meta__
from .commands import billing_client as _billing_client
from . import qq_command_panel as qq_command_panel


async def is_guest_active(user_id: str) -> bool:
    """Return whether the given guest is currently in the store.

    Billing API failures are intentionally propagated so callers can
    distinguish an unavailable status from an inactive guest.
    """
    return await _billing_client.is_guest_active(user_id)


async def is_administrator(user_id: str) -> bool:
    """Return whether the given user is a billing administrator.

    Billing API failures are intentionally propagated so callers can
    distinguish an unavailable status from a non-administrator.
    """
    return await _billing_client.is_administrator(user_id)


__all__ = [
    "BillingError",
    "__plugin_meta__",
    "is_administrator",
    "is_guest_active",
]
