import re


_MONEY_PATTERN = re.compile(r"[0-9]+(?:\.[0-9]{1,2})?")


def parse_money(value: str) -> int:
    """Convert a major-unit amount to integer minor units."""
    if _MONEY_PATTERN.fullmatch(value) is None:
        raise ValueError("invalid monetary amount")

    whole, separator, fraction = value.partition(".")
    minor_units = int(whole) * 100
    if separator:
        minor_units += int(fraction.ljust(2, "0"))
    return minor_units


def format_money(minor_units: int) -> str:
    """Format integer minor units as a two-decimal major-unit amount."""
    sign = "-" if minor_units < 0 else ""
    whole, fraction = divmod(abs(minor_units), 100)
    return f"{sign}{whole}.{fraction:02d}"


def format_signed_money(minor_units: int) -> str:
    """Format minor units as a signed two-decimal amount."""
    if minor_units >= 0:
        return f"+{format_money(minor_units)}"
    return format_money(minor_units)


__all__ = ("format_money", "format_signed_money", "parse_money")
