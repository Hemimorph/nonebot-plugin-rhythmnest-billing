import json
from collections.abc import Awaitable
from datetime import datetime, timezone
from typing import TypeVar

import httpx
from nonebot import get_bots, get_driver, get_plugin_config, logger
from nonebot.adapters import Event
from nonebot.adapters.feishu import Bot as FeishuBot
from nonebot.plugin import PluginMetadata
from nonebot_plugin_alconna import (
    Alconna,
    AlconnaMatcher,
    Args,
    At,
    CommandMeta,
    Extension,
    Match,
    MsgTarget,
    MultiVar,
    SupportScope,
    Text,
    UniMessage,
    message_recall,
    on_alconna,
)
from nonebot_plugin_alconna.extension import OutputType
from nonebot_plugin_alconna.uniseg import Receipt

from .client import BillingApiError, BillingClient, BillingError
from .config import Config
from .count_stream import (
    CountStreamClient,
    CountStreamResult,
    format_model_count_output,
)
from .event_time import EventTimestampError, event_timestamp_ms
from .money import format_money, format_signed_money, parse_money
from .models import (
    BalanceChangeResponse,
    BillResponse,
    CheckoutResponse,
    PeriodChargeResponse,
    RatePeriodRequest,
)
from .unlock import UnlockClient, UnlockError

SET_RATES_USAGE = (
    "/setrates [<开始HHMM> <结束HHMM> <每半小时金额> <时段上限或-1> ...] "
    "[<日上限或-1>]"
)

__plugin_meta__ = PluginMetadata(
    name="nonebot-plugin-rhythmnest-billing",
    description="RhythmNest 进出店与账单管理",
    usage=(
        "/rates\n"
        f"{SET_RATES_USAGE}\n"
        "/reg [@用户] <联系方式>\n"
        "/login [@用户]\n"
        "/logout [@用户]\n"
        "/count\n"
        "/bill [@用户]\n"
        "/balance [@用户]\n"
        "/unlock\n"
        "/lastchange [@用户] [条数]\n"
        "/debts\n"
        "/addadmin @用户\n"
        "/deladmin @用户\n"
        "/addbalance @用户 <金额(最多两位小数)> <理由>\n"
        "/subbalance @用户 <金额(最多两位小数)> <理由>"
    ),
    config=Config,
)

config = get_plugin_config(Config).rhythmnest
billing_client = BillingClient(config.api_url, config.api_token)
count_stream_client = CountStreamClient(
    config.count_stream_endpoint,
    config.count_stream_cache_ttl_minutes,
)
unlock_client = UnlockClient(config.unlock_endpoint)


@get_driver().on_shutdown
async def close_billing_client() -> None:
    await billing_client.aclose()
    await count_stream_client.aclose()
    await unlock_client.aclose()


async def fetch_model_count_output() -> CountStreamResult | None:
    try:
        return await count_stream_client.fetch()
    except httpx.HTTPError as error:
        logger.warning(f"Failed to fetch model count output: {error}")
        return None


async def send_model_count_message(receipt: Receipt, message: str) -> None:
    try:
        reply = receipt.get_reply(-1)
    except Exception:
        logger.exception(
            "Failed to obtain a reply reference from the billing count receipt"
        )
        reply = None

    if reply is None:
        logger.warning(
            "The adapter did not provide a reply reference for the billing "
            "count; sending the model count as a standalone second message"
        )
        await receipt.send(message)
        logger.info("Standalone model count message sent")
        return

    try:
        await receipt.send(message, reply_to=reply)
    except Exception:
        logger.exception(
            "Failed to send the model count as a reply; retrying as a "
            "standalone second message"
        )
        await receipt.send(message)
        logger.info("Standalone model count fallback message sent")
    else:
        logger.info("Model count reply message sent")


async def notify_negative_checkout(checkout: CheckoutResponse) -> None:
    app_id = config.notification_feishu_app_id
    chat_id = config.notification_feishu_chat_id
    if not app_id or not chat_id:
        return

    bot = get_bots().get(app_id)
    if not isinstance(bot, FeishuBot):
        logger.warning(
            f"Negative balance notification skipped: Feishu bot {app_id} "
            "is not connected"
        )
        return

    text = (
        "用户离店后余额为负\n"
        f"用户 ID: {checkout.user_id}\n"
        f"本次费用: {format_money(checkout.total_amount)}\n"
        f"结账后余额: {format_money(checkout.remaining_balance)}"
    )
    try:
        await bot.send_msg(
            receive_id_type="chat_id",
            receive_id=chat_id,
            msg_type="text",
            content=json.dumps({"text": text}, ensure_ascii=False),
        )
    except Exception:
        logger.exception(
            "Failed to send negative balance notification to "
            f"Feishu chat {chat_id}"
        )


class HelpOnErrorExtension(Extension):
    command: Alconna

    @property
    def priority(self) -> int:
        return 10

    @property
    def id(self) -> str:
        return "rhythmnest.help_on_error"

    def post_init(self, alc: Alconna) -> None:
        self.command = alc

    async def output_converter(
        self, output_type: OutputType, content: str
    ) -> UniMessage:
        if output_type == "error":
            content = f"{content}\n\n{self.command.get_help()}"
        return UniMessage.text(content)


ERROR_HELP_EXTENSIONS = [HelpOnErrorExtension]
T = TypeVar("T")


async def http_status_image(status_code: int) -> UniMessage | None:
    if not 400 <= status_code < 600:
        return None
    image_url = f"https://http.cat/{status_code}.jpg"
    try:
        async with httpx.AsyncClient(
            follow_redirects=True, timeout=10.0
        ) as client:
            response = await client.get(image_url)
            response.raise_for_status()
    except httpx.HTTPError as error:
        logger.warning(
            f"Failed to download HTTP status image {image_url}: {error}"
        )
        return None
    return UniMessage.image(
        raw=response.content,
        mimetype=response.headers.get("content-type", "image/jpeg"),
        name=f"http-{status_code}.jpg",
    )


def contains_markdown(message: str | UniMessage) -> bool:
    return isinstance(message, UniMessage) and any(
        isinstance(segment, Text)
        and any("markdown" in styles for styles in segment.styles.values())
        for segment in message
    )


async def call_api(
    matcher: type[AlconnaMatcher],
    operation: Awaitable[T],
    payment_required_message: str | UniMessage = "余额为负",
    conflict_message: str | UniMessage | None = None,
) -> T:
    try:
        return await operation
    except BillingApiError as error:
        if error.status_code == 402:
            message = payment_required_message
        elif error.status_code == 409 and conflict_message is not None:
            message = conflict_message
        else:
            message = f"请求失败: {error}"
        if error.status_code == 403:
            permission_denied_notice = "您无权执行此操作，该行为已被记录。"
            if isinstance(message, str):
                message = f"{message}\n{permission_denied_notice}"
            else:
                message = UniMessage(message).text(
                    f"\n{permission_denied_notice}"
                )
        image = await http_status_image(error.status_code)
        if image is None:
            await matcher.finish(message)
            raise
        # QQ sends Markdown and media as mutually exclusive message types. 402
        # responses from /login use Markdown to mention the affected user, so a
        # combined message silently drops the HTTP status image.
        if contains_markdown(message):
            await matcher.send(message)
            await matcher.finish(image)
            raise
        result = (
            UniMessage.text(message)
            if isinstance(message, str)
            else UniMessage(message)
        )
        result.text("\n").extend(image)
        await matcher.finish(result)
        raise
    except BillingError as error:
        await matcher.finish(f"请求失败: {error}")
        raise


async def mentioned_user_id(
    matcher: type[AlconnaMatcher], target: At | str
) -> str:
    if isinstance(target, str):
        if target.startswith("@"):
            await matcher.finish(
                "以 @ 开头的参数未被识别为有效的用户提及，"
                "请检查是否 @ 用户失败"
            )
            raise
        return target
    if target.flag != "user":
        await matcher.finish("请指定用户")
    return target.target


async def resolve_user_id(
    matcher: type[AlconnaMatcher], target: Match[At | str], event: Event
) -> str:
    if not target.available:
        return event.get_user_id()
    return await mentioned_user_id(matcher, target.result)


async def platform_timestamp_ms(
    matcher: type[AlconnaMatcher], event: Event
) -> int:
    try:
        return event_timestamp_ms(event)
    except EventTimestampError:
        await matcher.finish("无法获取消息平台发送时间")
        raise


async def try_recall_registration_message() -> None:
    try:
        await message_recall()
    except Exception:
        logger.exception("Failed to recall a billing registration message")


def parse_rate_update(
    values: tuple[str, ...],
) -> tuple[list[RatePeriodRequest] | None, int | None]:
    normalized = " ".join(values)
    for separator in (";", "；", "|", ",", "，"):
        normalized = normalized.replace(separator, " ")
    parts = normalized.split()
    if not parts or len(parts) % 4 not in (0, 1):
        raise ValueError("invalid rate update")
    daily_max_amount = parse_rate_max_amount(parts.pop()) if len(parts) % 4 else None
    periods = []
    for index in range(0, len(parts), 4):
        start_minutes = rate_input_minutes(parts[index])
        end_minutes = rate_input_minutes(parts[index + 1])
        periods.append(
            RatePeriodRequest(
                start=serialize_rate_time(start_minutes),
                end=serialize_rate_time(end_minutes),
                amount_per_half_hour=parse_money(parts[index + 2]),
                max_amount=parse_rate_max_amount(parts[index + 3]),
            )
        )
    return periods or None, daily_max_amount


def parse_rate_max_amount(value: str) -> int:
    return -1 if value == "-1" else parse_money(value)


def rate_input_minutes(value: str) -> int:
    if len(value) != 4 or not value.isdigit():
        raise ValueError("invalid rate input time")
    hour = int(value[:2])
    minute = int(value[2:])
    if minute >= 60:
        raise ValueError("invalid rate input time")
    return hour * 60 + minute


def rate_time_minutes(value: str) -> int:
    raw = value.strip()
    if ":" in raw:
        components = raw.split(":")
        if len(components) != 2 or not all(
            component.isdigit() for component in components
        ):
            raise ValueError("invalid rate time")
        hour, minute = map(int, components)
    else:
        if len(raw) < 3 or not raw.isdigit():
            raise ValueError("invalid rate time")
        hour = int(raw[:-2])
        minute = int(raw[-2:])
    if minute >= 60:
        raise ValueError("invalid rate time")
    return hour * 60 + minute


def serialize_rate_time(total_minutes: int) -> str:
    hour, minute = divmod(total_minutes, 60)
    return f"{hour:02d}{minute:02d}"


def format_rate_time(value: str) -> str:
    try:
        total_minutes = rate_time_minutes(value) % (24 * 60)
    except ValueError:
        return value
    hour, minute = divmod(total_minutes, 60)
    return f"{hour:02d}:{minute:02d}"


def format_rate_max_amount(value: int) -> str:
    return "无封顶" if value == -1 else f"封顶 {format_money(value)}"


def format_change(change: BalanceChangeResponse) -> str:
    changed_at = datetime.fromtimestamp(
        change.requested_at_ms / 1000,
        timezone.utc,
    ).astimezone().strftime("%Y-%m-%d %H:%M:%S")
    reason = {
        "LOGOUT": "离店结账",
        "ADMIN_ADJUST": "管理员调整",
    }[change.type]
    result = (
        f"{changed_at} | {format_signed_money(change.delta)} | "
        f"余额 {format_money(change.balance_after)} | 原因: {reason}"
    )
    note = change.reason.strip()
    if note:
        result += f" | 备注: {note}"
    return result


def format_entered_at(entered_at_ms: int) -> str:
    return datetime.fromtimestamp(
        entered_at_ms / 1000,
        timezone.utc,
    ).astimezone().strftime("%Y-%m-%d %H:%M")


def mention_users_message(
    message_target: MsgTarget,
    header: str,
    users: list[tuple[str, str]],
) -> UniMessage:
    if message_target.extra.get("scope") == SupportScope.qq_api:
        lines = [header] if header else []
        lines.extend(f"<@{user_id}>{text}" for user_id, text in users)
        return UniMessage.style("\n".join(lines), "markdown")
    message = UniMessage.text(header) if header else UniMessage()
    for user_id, text in users:
        if message:
            message.text("\n")
        message.at(user_id).text(text)
    return message


def format_charge_details(
    title: str,
    entered_at_ms: int,
    ended_at_label: str,
    ended_at_ms: int,
    period_charges: list[PeriodChargeResponse],
    total_amount: int,
    remaining_balance: int | None = None,
) -> str:
    lines = [
        f" {title}",
        f"进店时间: {format_entered_at(entered_at_ms)}",
        f"{ended_at_label}: {format_entered_at(ended_at_ms)}",
    ]
    if len(period_charges) == 1 and period_charges[0].daily_cap_applied:
        lines.append(f"24 小时封顶费用 {format_money(total_amount)}")
    else:
        lines.append("计费区段:")
        if period_charges:
            lines.extend(
                f"{index}. {format_entered_at(charge.started_at_ms)} - "
                f"{format_entered_at(charge.ended_at_ms)} | "
                f"{'24 小时封顶费用' if charge.daily_cap_applied else '费用'}: "
                f"{format_money(charge.amount)}"
                for index, charge in enumerate(period_charges, 1)
            )
        else:
            lines.append("无")
        lines.append(f"总费用: {format_money(total_amount)}")
    if remaining_balance is not None:
        lines.append(f"结账后余额: {format_money(remaining_balance)}")
    return "\n".join(lines)


def format_checkout(checkout: CheckoutResponse) -> str:
    return format_charge_details(
        "结账单",
        checkout.entered_at_ms,
        "离店时间",
        checkout.exited_at_ms,
        checkout.period_charges,
        checkout.total_amount,
        checkout.remaining_balance,
    )


def format_bill(bill: BillResponse) -> str:
    return format_charge_details(
        "当前账单",
        bill.entered_at_ms,
        "计算时间",
        bill.calculated_at_ms,
        bill.period_charges,
        bill.amount,
    )


nest_rates = on_alconna(
    Alconna("rates", meta=CommandMeta(description="查看当前费率")),
    aliases={"费率"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_rates.handle()
async def handle_rates() -> None:
    response = await call_api(nest_rates, billing_client.get_rates())
    lines = [
        f"时区: {response.time_zone}",
        f"24 小时{format_rate_max_amount(response.daily_max_amount)}",
    ]
    lines.extend(
        f"{format_rate_time(period.start)}-"
        f"{format_rate_time(period.end)} | 每半小时 "
        f"{format_money(period.amount_per_half_hour)} | "
        f"{format_rate_max_amount(period.max_amount)}"
        for period in response.periods
    )
    await nest_rates.finish("\n".join(lines))


nest_setrates = on_alconna(
    Alconna(
        "setrates",
        Args["values", MultiVar(str)],
        meta=CommandMeta(
            description="设置费率和日上限",
            usage=SET_RATES_USAGE,
        ),
    ),
    aliases={"设置费率"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_setrates.handle()
async def handle_setrates(event: Event, values: tuple[str, ...]) -> None:
    try:
        rate_periods, daily_max_amount = parse_rate_update(values)
    except ValueError:
        await nest_setrates.finish(
            f"{SET_RATES_USAGE}\n金额最多两位小数，-1 表示关闭对应上限。"
        )
        raise
    await call_api(
        nest_setrates,
        billing_client.replace_rates(
            rate_periods,
            event.get_user_id(),
            await platform_timestamp_ms(nest_setrates, event),
            daily_max_amount=daily_max_amount,
        ),
    )
    await nest_setrates.finish("费率更新成功")


nest_reg = on_alconna(
    Alconna(
        "reg",
        Args["target?", At]["contact", MultiVar(str)],
        meta=CommandMeta(
            description="登记顾客联系方式",
            usage="/reg [@用户] <联系方式>",
        ),
    ),
    aliases={"注册"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_reg.handle()
async def handle_reg(
    event: Event,
    target: Match[At],
    contact: tuple[str, ...],
    message_target: MsgTarget,
) -> None:
    await try_recall_registration_message()
    operator_id = event.get_user_id()
    user_id = (
        await mentioned_user_id(nest_reg, target.result)
        if target.available
        else operator_id
    )
    await call_api(
        nest_reg,
        billing_client.update_guest_profile(
            user_id,
            operator_id,
            await platform_timestamp_ms(nest_reg, event),
            " ".join(contact),
        ),
    )
    await nest_reg.finish(
        mention_users_message(
            message_target,
            "",
            [(user_id, " 信息登记成功")],
        )
    )


nest_login = on_alconna(
    Alconna(
        "login",
        Args["target?", At | str],
        meta=CommandMeta(description="进店", usage="/login [@用户]"),
    ),
    aliases={"进店", "li"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_login.handle()
async def handle_login(
    event: Event,
    target: Match[At | str],
    message_target: MsgTarget,
) -> None:
    operator_id = event.get_user_id()
    user_id = await resolve_user_id(nest_login, target, event)
    request_timestamp = await platform_timestamp_ms(nest_login, event)
    await call_api(
        nest_login,
        billing_client.login_guest(
            user_id,
            operator_id,
            request_timestamp,
        ),
        mention_users_message(
            message_target,
            "",
            [(user_id, " 余额为负，入店失败")],
        ),
    )
    tip = ""
    if user_id == operator_id:
        try:
            profile = await billing_client.get_guest_profile(
                user_id,
                operator_id,
                request_timestamp,
            )
        except BillingError as error:
            logger.warning(
                "Failed to check the guest profile after login: "
                f"{error}"
            )
        else:
            if profile is None:
                tip = (
                    "\n\ntips: 通过 /reg 登记联系方式，"
                    "有事通知更方便"
                )
    await nest_login.finish(
        mention_users_message(
            message_target,
            "",
            [(user_id, f" 入店成功{tip}")],
        )
    )


nest_logout = on_alconna(
    Alconna(
        "logout",
        Args["target?", At | str],
        meta=CommandMeta(description="离店", usage="/logout [@用户]"),
    ),
    aliases={"离店", "lo"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_logout.handle()
async def handle_logout(
    event: Event,
    target: Match[At | str],
    message_target: MsgTarget,
) -> None:
    operator_id = event.get_user_id()
    user_id = await resolve_user_id(nest_logout, target, event)
    checkout = await call_api(
        nest_logout,
        billing_client.logout_guest(
            user_id,
            operator_id,
            await platform_timestamp_ms(nest_logout, event),
        ),
        conflict_message=mention_users_message(
            message_target,
            "",
            [(user_id, " 当前不在店")],
        ),
    )
    if checkout.remaining_balance < 0:
        await notify_negative_checkout(checkout)
    await nest_logout.finish(
        mention_users_message(
            message_target,
            "",
            [(user_id, format_checkout(checkout))],
        )
    )


nest_count = on_alconna(
    Alconna("count", meta=CommandMeta(description="查看当前店内人数")),
    aliases={"几人", "j"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_count.handle()
async def handle_count(message_target: MsgTarget) -> None:
    response = await call_api(nest_count, billing_client.count_active_guests())
    is_qq = message_target.extra.get("scope") == SupportScope.qq_api
    lines = [f"当前店内人数为: {response.count}"]
    if response.guests and is_qq:
        lines.extend(
            f"<@{guest.user_id}> | "
            f"进店时间: {format_entered_at(guest.entered_at_ms)}"
            for guest in response.guests
        )
    elif response.guests:
        lines.extend(
            f"OpenID: {guest.user_id} | "
            f"进店时间: {format_entered_at(guest.entered_at_ms)}"
            for guest in response.guests
        )

    count_message = "\n".join(lines)
    if is_qq and response.guests:
        first_message = UniMessage.style(count_message, "markdown")
    else:
        first_message = UniMessage.text(count_message)
    receipt = await first_message.send()
    logger.info(
        "Billing count message sent; waiting for model count output "
        f"(receipt IDs: {len(receipt.msg_ids)})"
    )

    model_result = await fetch_model_count_output()
    model_message = format_model_count_output(model_result)
    if model_message is not None:
        logger.info(
            f"Model count output ready ({len(model_result.output)} characters); "
            "sending second message"
        )
        await send_model_count_message(receipt, model_message)
    elif config.count_stream_endpoint:
        logger.warning(
            "No usable model count output was returned; "
            "second message skipped"
        )
    await nest_count.finish()


nest_bill = on_alconna(
    Alconna(
        "bill",
        Args["target?", At | str],
        meta=CommandMeta(description="查看当前账单", usage="/bill [@用户]"),
    ),
    aliases={"账单"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_bill.handle()
async def handle_bill(
    event: Event,
    target: Match[At | str],
    message_target: MsgTarget,
) -> None:
    operator_id = event.get_user_id()
    user_id = await resolve_user_id(nest_bill, target, event)
    response = await call_api(
        nest_bill,
        billing_client.get_bill(
            user_id,
            operator_id,
            await platform_timestamp_ms(nest_bill, event),
        ),
    )
    await nest_bill.finish(
        mention_users_message(
            message_target,
            "",
            [
                (
                    user_id,
                    format_bill(response)
                    if response is not None
                    else " 当前不在店",
                )
            ],
        )
    )


nest_balance = on_alconna(
    Alconna(
        "balance",
        Args["target?", At | str],
        meta=CommandMeta(description="查看当前余额", usage="/balance [@用户]"),
    ),
    aliases={"余额"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_balance.handle()
async def handle_balance(
    event: Event,
    target: Match[At | str],
    message_target: MsgTarget,
) -> None:
    operator_id = event.get_user_id()
    user_id = await resolve_user_id(nest_balance, target, event)
    response = await call_api(
        nest_balance,
        billing_client.get_balance(
            user_id,
            operator_id,
            await platform_timestamp_ms(nest_balance, event),
        ),
    )
    await nest_balance.finish(
        mention_users_message(
            message_target,
            "",
            [(user_id, f" 当前余额为: {format_money(response.balance)}")],
        )
    )


nest_unlock = on_alconna(
    Alconna(
        "unlock",
        meta=CommandMeta(description="余额达标后获取开门密码"),
    ),
    aliases={"开门"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_unlock.handle()
async def handle_unlock(event: Event) -> None:
    threshold = config.unlock_balance_threshold
    if threshold is None or not config.unlock_endpoint:
        logger.warning(
            "Unlock command is unavailable because its configuration "
            "is incomplete"
        )
        await nest_unlock.finish("开门功能尚未配置")
        return

    user_id = event.get_user_id()
    response = await call_api(
        nest_unlock,
        billing_client.get_balance(
            user_id,
            user_id,
            await platform_timestamp_ms(nest_unlock, event),
        ),
    )
    threshold_minor_units = int(threshold * 100)
    if response.balance < threshold_minor_units:
        await nest_unlock.finish(
            "余额达到 "
            f"{format_money(threshold_minor_units)} 时才可以使用此功能"
        )
        return

    try:
        key = await unlock_client.fetch_key()
    except UnlockError as error:
        logger.warning(f"Failed to fetch unlock key: {error}")
        await nest_unlock.finish("获取开门密码失败，请稍后重试")
        return
    await nest_unlock.finish(f"开门密码：{key}")


nest_last = on_alconna(
    Alconna(
        "lastchange",
        Args["target?", At | str]["limit?", int],
        meta=CommandMeta(
            description="查看最近余额变动",
            usage="/lastchange [@用户] [条数]",
        ),
    ),
    aliases={"最近变动"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_last.handle()
async def handle_last(
    event: Event,
    target: Match[At | str],
    limit: Match[int],
    message_target: MsgTarget,
) -> None:
    operator_id = event.get_user_id()
    user_id = await resolve_user_id(nest_last, target, event)
    response = await call_api(
        nest_last,
        billing_client.get_balance_changes(
            user_id,
            operator_id,
            await platform_timestamp_ms(nest_last, event),
            limit.result if limit.available else None,
        ),
    )
    if not response.changes:
        await nest_last.finish(
            mention_users_message(
                message_target,
                "",
                [(user_id, " 最近没有余额变动")],
            )
        )
    lines = "\n".join(format_change(change) for change in response.changes)
    await nest_last.finish(
        mention_users_message(
            message_target,
            "",
            [(user_id, f" 最近余额变动:\n{lines}")],
        )
    )


nest_debts = on_alconna(
    Alconna("debts", meta=CommandMeta(description="查看欠款列表")),
    aliases={"欠款列表"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_debts.handle()
async def handle_debts(
    event: Event, message_target: MsgTarget
) -> None:
    response = await call_api(
        nest_debts,
        billing_client.get_debts(
            event.get_user_id(),
            await platform_timestamp_ms(nest_debts, event),
        ),
    )
    if not response.balances:
        await nest_debts.finish("当前没有欠款")
    await nest_debts.finish(
        mention_users_message(
            message_target,
            f"欠款人数: {response.count}",
            [
                (
                    balance.user_id,
                    f" | 余额: {format_money(balance.balance)}",
                )
                for balance in response.balances
            ],
        )
    )


nest_addadmin = on_alconna(
    Alconna(
        "addadmin",
        Args["target", At | str],
        meta=CommandMeta(description="添加管理员", usage="/addadmin @用户"),
    ),
    aliases={"添加管理员"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_addadmin.handle()
async def handle_addadmin(event: Event, target: At | str) -> None:
    user_id = await mentioned_user_id(nest_addadmin, target)
    await call_api(
        nest_addadmin,
        billing_client.add_administrator(
            user_id,
            event.get_user_id(),
            await platform_timestamp_ms(nest_addadmin, event),
        ),
    )
    await nest_addadmin.finish("添加管理员成功")


nest_deladmin = on_alconna(
    Alconna(
        "deladmin",
        Args["target", At | str],
        meta=CommandMeta(description="删除管理员", usage="/deladmin @用户"),
    ),
    aliases={"删除管理员"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_deladmin.handle()
async def handle_deladmin(event: Event, target: At | str) -> None:
    user_id = await mentioned_user_id(nest_deladmin, target)
    await call_api(
        nest_deladmin,
        billing_client.delete_administrator(
            user_id,
            event.get_user_id(),
            await platform_timestamp_ms(nest_deladmin, event),
        ),
    )
    await nest_deladmin.finish("删除管理员成功")


nest_addbalance = on_alconna(
    Alconna(
        "addbalance",
        Args["target", At | str]["amount", str]["reason", MultiVar(str)],
        meta=CommandMeta(
            description="增加余额",
            usage="/addbalance @用户 <金额(最多两位小数)> <理由>",
        ),
    ),
    aliases={"增加余额", "add"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_addbalance.handle()
async def handle_addbalance(
    event: Event,
    target: At | str,
    amount: str,
    reason: tuple[str, ...],
    message_target: MsgTarget,
) -> None:
    try:
        amount_minor_units = parse_money(amount)
    except ValueError:
        await nest_addbalance.finish("金额必须为最多两位小数的正数")
        raise
    if amount_minor_units <= 0:
        await nest_addbalance.finish("金额必须为最多两位小数的正数")
    user_id = await mentioned_user_id(nest_addbalance, target)
    response = await call_api(
        nest_addbalance,
        billing_client.adjust_balance(
            user_id,
            event.get_user_id(),
            amount_minor_units,
            " ".join(reason),
            await platform_timestamp_ms(nest_addbalance, event),
        ),
    )
    await nest_addbalance.finish(
        mention_users_message(
            message_target,
            "",
            [
                (
                    user_id,
                    " 增加余额成功，当前余额: "
                    f"{format_money(response.balance_after)}",
                )
            ],
        )
    )


nest_subbalance = on_alconna(
    Alconna(
        "subbalance",
        Args["target", At | str]["amount", str]["reason", MultiVar(str)],
        meta=CommandMeta(
            description="减少余额",
            usage="/subbalance @用户 <金额(最多两位小数)> <理由>",
        ),
    ),
    aliases={"减少余额", "sub"},
    auto_send_output=True,
    extensions=ERROR_HELP_EXTENSIONS,
    skip_for_unmatch=False,
)


@nest_subbalance.handle()
async def handle_subbalance(
    event: Event,
    target: At | str,
    amount: str,
    reason: tuple[str, ...],
    message_target: MsgTarget,
) -> None:
    try:
        amount_minor_units = parse_money(amount)
    except ValueError:
        await nest_subbalance.finish("金额必须为最多两位小数的正数")
        raise
    if amount_minor_units <= 0:
        await nest_subbalance.finish("金额必须为最多两位小数的正数")
    user_id = await mentioned_user_id(nest_subbalance, target)
    response = await call_api(
        nest_subbalance,
        billing_client.adjust_balance(
            user_id,
            event.get_user_id(),
            -amount_minor_units,
            " ".join(reason),
            await platform_timestamp_ms(nest_subbalance, event),
        ),
    )
    await nest_subbalance.finish(
        mention_users_message(
            message_target,
            "",
            [
                (
                    user_id,
                    " 减少余额成功，当前余额: "
                    f"{format_money(response.balance_after)}",
                )
            ],
        )
    )
