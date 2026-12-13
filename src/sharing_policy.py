from __future__ import annotations

from datetime import date
import re
import unicodedata


def valid_original_name(value) -> bool:
    if not isinstance(value, str) or not 1 <= len(value) <= 255 or value in (".", ".."):
        return False
    if "/" in value or "\\" in value or re.match(r"[a-zA-Z]:", value):
        return False
    if any(unicodedata.category(char) in ("Cc", "Cf", "Cs", "Zl", "Zp") for char in value):
        return False
    return len(value.encode("utf-16-le")) <= 255 * 2


def version_parts(tag: str) -> tuple[int, ...]:
    if not isinstance(tag, str) or not re.fullmatch(r"v?[0-9]{1,9}(\.[0-9]{1,9}){2}", tag):
        raise ValueError("Invalid version")
    return tuple(map(int, tag.lstrip("v").split(".")))


def collection_policy(value):
    if not isinstance(value, dict) or type(value.get("schema")) is not int or value["schema"] != 1:
        return None
    day, count = value.get("source_date"), value.get("plots_seen")
    if not isinstance(day, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", day):
        return None
    try:
        date.fromisoformat(day)
    except ValueError:
        return None
    if type(count) is not int or not 0 <= count < 2**63:
        return None
    policy = {"schema": 1, "source_date": day, "plots_seen": count}
    if "reset_decisions" in value:
        reset = value["reset_decisions"]
        if type(reset) is not int or not 0 < reset < 2**63:
            return None
        policy["reset_decisions"] = reset
    return policy
