from __future__ import annotations

import asyncio
import json
from typing import Any, Literal, TypeAlias

from arclet.alconna import Alconna
from nonebot import get_driver, logger
from nonebot.adapters import Bot as BaseBot
from nonebot.adapters.qq import Bot as QQBot
from nonebot.drivers import Request, Response
from nonebot_plugin_alconna import AlconnaMatcher

from . import commands as billing_commands

PanelScope: TypeAlias = Literal["c2c", "group"]

PANEL_SCOPES: tuple[PanelScope, ...] = ("c2c", "group")
PANEL_REMARK_PREFIX = f"{__package__} managed command panel"
# Reuse panels created by the previous standalone implementation.
LEGACY_REMARK_PREFIX = "hemimorph-nonebot2 managed command panel"

_synced_bot_ids: set[str] = set()
_sync_locks: dict[str, asyncio.Lock] = {}


class CommandPanelAPIError(RuntimeError):
    """Raised when QQ rejects a command-panel API request."""


def _qq_text_length(value: str) -> int:
    return sum(1 if character.isascii() else 2 for character in value)


def _command_name(command: Alconna) -> str:
    prefix = min(
        (str(value) for value in command.prefixes),
        key=lambda value: (len(value), value),
        default="",
    )
    return f"{prefix}{command.command}"


def _billing_matchers() -> set[type[AlconnaMatcher]]:
    """Discover matcher classes assigned in the billing command module."""
    matchers: set[type[AlconnaMatcher]] = set()
    for value in vars(billing_commands).values():
        if (
            isinstance(value, type)
            and value is not AlconnaMatcher
            and issubclass(value, AlconnaMatcher)
        ):
            matchers.add(value)
    return matchers


def build_command_panel_items() -> list[dict[str, Any]]:
    """Build panel items from this plugin's registered Alconna commands."""
    items: list[dict[str, Any]] = []
    for matcher in _billing_matchers():
        command = matcher.command()
        name = _command_name(command)
        description = command.meta.description
        if _qq_text_length(name) > 14:
            raise ValueError(f"QQ command-panel name is too long: {name}")
        if _qq_text_length(description) > 30:
            raise ValueError(
                f"QQ command-panel description is too long: {description}"
            )
        items.append(
            {
                "type": "command",
                "name": name,
                "desc": description,
            }
        )

    items.sort(key=lambda item: item["name"])
    if not items:
        raise RuntimeError("No RhythmNest billing commands were discovered")
    if len(items) > 20:
        raise RuntimeError(
            f"RhythmNest billing has {len(items)} commands; "
            "QQ allows at most 20 items per panel"
        )
    return items


def _panel_remark(scope: PanelScope) -> str:
    return f"{PANEL_REMARK_PREFIX}: {scope}"


def _managed_remarks(scope: PanelScope) -> tuple[str, str]:
    return (
        _panel_remark(scope),
        f"{LEGACY_REMARK_PREFIX}: {scope}",
    )


def _desired_panel(
    scope: PanelScope, items: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "items": [item.copy() for item in items],
        "remark": _panel_remark(scope),
    }


def _decode_response(response: Response) -> dict[str, Any]:
    if not response.content:
        return {}
    try:
        data = json.loads(response.content)
    except (TypeError, json.JSONDecodeError) as error:
        raise CommandPanelAPIError(
            f"QQ command-panel API returned invalid JSON "
            f"(HTTP {response.status_code})"
        ) from error
    if not isinstance(data, dict):
        raise CommandPanelAPIError(
            f"QQ command-panel API returned an unexpected response "
            f"(HTTP {response.status_code})"
        )
    return data


async def _request(
    bot: QQBot,
    method: Literal["GET", "POST", "PUT"],
    *path: str,
    query: dict[str, str | int] | None = None,
    body: dict[str, Any] | None = None,
) -> dict[str, Any]:
    url = bot.adapter.get_api_base().joinpath(*path)
    if query:
        url = url.update_query(query)
    response = await bot.adapter.request(
        Request(
            method,
            url,
            headers=await bot.get_authorization_header(),
            json=body,
            timeout=30,
        )
    )
    data = _decode_response(response)
    if 200 <= response.status_code < 300:
        return data

    code = data.get("code")
    message = data.get("message")
    details = ", ".join(
        part
        for part in (
            f"code={code}" if code is not None else "",
            f"message={message}" if message else "",
        )
        if part
    )
    suffix = f": {details}" if details else ""
    raise CommandPanelAPIError(
        f"QQ command-panel API failed (HTTP {response.status_code}){suffix}"
    )


def _normalize_item(item: object) -> dict[str, Any] | None:
    if not isinstance(item, dict):
        return None
    return {
        "type": item.get("type"),
        "name": item.get("name"),
        "desc": item.get("desc"),
        "only_admin": bool(item.get("only_admin", False)),
        "link": item.get("link") or None,
    }


def _normalize_items(items: list[object]) -> list[dict[str, Any] | None]:
    normalized = [_normalize_item(item) for item in items]
    return sorted(
        normalized,
        key=lambda item: (
            str(item and item.get("type")),
            str(item and item.get("name")),
        ),
    )


def _panel_matches(current: object, desired: dict[str, Any]) -> bool:
    if not isinstance(current, dict):
        return False
    current_items = current.get("items")
    desired_items = desired["items"]
    if not isinstance(current_items, list):
        return False
    return (
        current.get("remark") == desired["remark"]
        and _normalize_items(current_items)
        == _normalize_items(desired_items)
    )


async def _sync_scope(
    bot: QQBot,
    scope: PanelScope,
    items: list[dict[str, Any]],
) -> str:
    desired = _desired_panel(scope, items)
    result = await _request(
        bot,
        "GET",
        "v2",
        "panels",
        query={"scope": scope, "limit": 50},
    )
    records = result.get("records", [])
    if not isinstance(records, list):
        raise CommandPanelAPIError(
            f"QQ returned an invalid {scope} command-panel list"
        )

    managed_records = [
        record
        for record in records
        if isinstance(record, dict)
        and record.get("target_type") == "all"
        and isinstance(record.get("panel"), dict)
        and record["panel"].get("remark") in _managed_remarks(scope)
    ]
    managed_records.sort(
        key=lambda record: record["panel"].get("remark")
        == desired["remark"],
        reverse=True,
    )
    if len(managed_records) > 1:
        logger.warning(
            f"Found {len(managed_records)} managed QQ command panels for "
            f"scope {scope}; using the current plugin's panel"
        )

    if not managed_records:
        await _request(
            bot,
            "POST",
            "v2",
            "panels",
            body={
                "scope": scope,
                "target_type": "all",
                "panel": desired,
            },
        )
        return "created"

    current = managed_records[0]
    if _panel_matches(current.get("panel"), desired):
        return "unchanged"

    panel_id = current.get("panel_id")
    if not isinstance(panel_id, str) or not panel_id:
        raise CommandPanelAPIError(
            f"QQ returned a managed {scope} command panel without panel_id"
        )
    # PUT replaces the complete item list, so command additions, metadata
    # changes, and command removals converge to the current plugin state.
    await _request(
        bot,
        "PUT",
        "v2",
        "panels",
        panel_id,
        body={"panel": desired},
    )
    return "updated"


async def sync_command_panels(bot: QQBot) -> None:
    """Synchronize billing commands once for every bot process startup."""
    lock = _sync_locks.setdefault(bot.self_id, asyncio.Lock())
    async with lock:
        if bot.self_id in _synced_bot_ids:
            return

        items = build_command_panel_items()
        failures: list[PanelScope] = []
        for scope in PANEL_SCOPES:
            try:
                action = await _sync_scope(bot, scope, items)
            except Exception:
                failures.append(scope)
                logger.exception(
                    f"Failed to synchronize QQ command panel for scope {scope}"
                )
            else:
                logger.info(
                    f"QQ RhythmNest command panel for scope {scope}: "
                    f"{action} ({len(items)} commands)"
                )

        if failures:
            logger.warning(
                "QQ RhythmNest command-panel synchronization was incomplete; "
                f"failed scopes: {', '.join(failures)}"
            )
            return
        _synced_bot_ids.add(bot.self_id)


@get_driver().on_bot_connect
async def sync_qq_command_panels_on_connect(bot: BaseBot) -> None:
    if isinstance(bot, QQBot):
        await sync_command_panels(bot)


__all__ = ["build_command_panel_items", "sync_command_panels"]
