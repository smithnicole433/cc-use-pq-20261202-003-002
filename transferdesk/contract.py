"""本机网关和转运业务共用的输入契约。"""

from dataclasses import dataclass
import hashlib
import json
import re

IDENTIFIER = re.compile(r"[a-z][a-z0-9_-]{2,63}\Z", re.ASCII)
HANDLE = re.compile(r"[a-z0-9]{8,28}\Z", re.ASCII)
DIGEST = re.compile(r"[a-f0-9]{64}\Z", re.ASCII)
TIME_LIMIT = 4_102_444_800
ORG_TYPES = {"facility", "carrier", "household"}
ORG_ROLES = {
    "facility": {"planner", "ward", "receiver", "auditor"},
    "carrier": {"dispatcher", "driver", "escort", "auditor"},
    "household": {"receiver"},
}
EQUIPMENT = {"wheelchair", "stretcher", "lift"}
STAGES = {"requested", "assigned", "ready", "in_care", "delivered", "canceled"}
MAX_REVISION = 2 ** 63 - 1


class Fault(Exception):
    """面向操作者的稳定拒绝原因。"""

    def __init__(self, code, message, status=400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def reject(code, message, status=400):
    raise Fault(code, message, status)


def deny(message="此身份无权执行该操作"):
    reject("forbidden", message, 403)


def missing():
    reject("not_found", "未找到可查阅的业务记录", 404)


def clash(code, message):
    reject(code, message, 409)


def unauthenticated():
    reject("authentication_failed", "凭据未通过验证或已失效", 401)


def obj(data, required=(), optional=()):
    if not isinstance(data, dict) or not set(required) <= data.keys() or not data.keys() <= set(required) | set(optional):
        reject("invalid_fields", "须提供正确的对象和字段")
    return data


def identifier(value, field="编号"):
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        reject("invalid_identifier", f"{field}应为 3 至 64 位小写业务编号")
    return value


def patient_handle(value):
    if not isinstance(value, str) or not HANDLE.fullmatch(value):
        reject("invalid_handle", "患者代号须为 8 至 28 位小写字母或数字")
    return value


def text(value, field, limit=100):
    if not isinstance(value, str):
        reject("invalid_text", f"{field}须为文本")
    value = value.strip()
    if not 1 <= len(value) <= limit or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in value):
        reject("invalid_text", f"{field}含无效字符或长度超限")
    try:
        value.encode("utf-8")
    except UnicodeError:
        reject("invalid_text", f"{field}须为有效 Unicode")
    return value


def integer(value, field, *, low=0, high=TIME_LIMIT):
    if type(value) is not int or not low <= value <= high:
        reject("invalid_number", f"{field}不在允许的整数区间内")
    return value


def revision(value):
    return integer(value, "版本", low=1, high=MAX_REVISION)


def boolean(value, field):
    if type(value) is not bool:
        reject("invalid_boolean", f"{field}须为布尔值")
    return value


def selection(value, options, field):
    if not isinstance(value, str) or value not in options:
        reject("invalid_choice", f"{field}不在允许范围内")
    return value


def equipment(value, *, required=False):
    if not isinstance(value, list) or not (int(required) <= len(value) <= len(EQUIPMENT)):
        reject("invalid_equipment", "装备要求不合法")
    items = sorted(selection(item, EQUIPMENT, "装备") for item in value)
    if len(set(items)) != len(items):
        reject("invalid_equipment", "装备不可重复")
    return items


def interval(data, lower_key, upper_key, *, maximum):
    lower = integer(data[lower_key], lower_key)
    upper = integer(data[upper_key], upper_key)
    if not lower < upper <= lower + maximum:
        reject("invalid_period", "有效期须为允许长度内的半开区间")
    return lower, upper


def hex_digest(value):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        reject("invalid_digest", "摘要须为 64 位小写十六进制")
    return value


def compact(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def fingerprint(data):
    return hashlib.sha256(compact(data).encode("utf-8")).hexdigest()


def parse(raw):
    def strict_pairs(pairs):
        result = {}
        for key, value in pairs:
            if key in result:
                reject("invalid_json", "JSON 不得含重复字段")
            result[key] = value
        return result

    def bad_number(_):
        reject("invalid_json", "JSON 不得含非有限数值")

    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=strict_pairs, parse_constant=bad_number)
        compact(data).encode("utf-8")
        return data
    except (UnicodeError, ValueError, RecursionError, TypeError):
        reject("invalid_json", "须提供有效的 UTF-8 JSON 数据")


@dataclass(frozen=True)
class Identity:
    """一次通过设备证明的人员身份。"""

    worker: str
    employer: str
    role: str
    badge: str
    credential_epoch: int
    certificate: str
