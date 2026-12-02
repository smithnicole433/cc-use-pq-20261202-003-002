"""以独占本机文件交付凭据，校验读取来源。"""

from dataclasses import dataclass
import os
from pathlib import Path
import secrets
import stat
from tempfile import NamedTemporaryFile

from ..contract import compact, hex_digest, identifier, integer, obj, parse, reject

MAX_INPUT = 1_048_576


def read_path(path, *, private, maximum=MAX_INPUT):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        data = os.fstat(stream.fileno())
        if not stat.S_ISREG(data.st_mode):
            reject("not_regular_file", "输入须为普通文件")
        if private and (data.st_uid != os.getuid() or data.st_mode & 0o077):
            reject("unsafe_file", "凭据文件须由当前本机用户独占")
        return limited(stream, maximum)


def limited(stream, maximum):
    content = stream.read(maximum + 1)
    if len(content) > maximum:
        reject("input_limit", "文件内容超过大小上限")
    return content


def exclusive(path, content):
    target = Path(path).absolute()
    temp = None
    try:
        with NamedTemporaryFile(dir=target.parent, prefix=".transferdesk-", delete=False) as stream:
            temp = Path(stream.name)
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            os.link(temp, target, follow_symlinks=False)
        except FileExistsError:
            reject("file_exists", "目标文件已经存在", 409)
        return target
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def create_master(path):
    return exclusive(path, secrets.token_bytes(32))


def load_master(path):
    value = read_path(path, private=True, maximum=32)
    if len(value) != 32:
        reject("invalid_master", "服务密钥格式有误")
    return value


@dataclass(frozen=True)
class Badge:
    """客户端使用的单设备签名凭据。"""

    code: str
    worker: str
    key: bytes
    valid_until: int


def decode_badge(data):
    obj(data, required=("badge", "worker", "key", "valid_until"))
    badge = identifier(data["badge"], "设备编号")
    worker = identifier(data["worker"], "人员编号")
    key = bytes.fromhex(hex_digest(data["key"]))
    end = integer(data["valid_until"], "设备到期时间")
    return Badge(badge, worker, key, end)


def read_badge(path):
    return decode_badge(parse(read_path(path, private=True, maximum=4096)))


def save_badge(path, bundle):
    decode_badge(bundle)
    return exclusive(path, compact(bundle).encode("utf-8"))
