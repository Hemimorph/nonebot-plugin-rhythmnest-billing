from nonebot import require

require("nonebot_plugin_alconna")

from .commands import __plugin_meta__
from . import qq_command_panel as qq_command_panel

__all__ = ["__plugin_meta__"]
