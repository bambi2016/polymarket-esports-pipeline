"""核心领域记录及旧版映射接口兼容层。"""
from collections.abc import Iterator, Mapping
from dataclasses import fields, is_dataclass
from typing import Any


def to_dict(value: Any) -> Any:
    """在 JSON、数据库或旧接口边界递归转换，保留原始字段名。"""
    if is_dataclass(value) and not isinstance(value, type):
        return {
            f.name: to_dict(getattr(value, f.name))
            for f in fields(value)
            if not (f.metadata.get("omit_none") and getattr(value, f.name) is None)
        }
    if isinstance(value, Mapping):
        return {key: to_dict(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [to_dict(item) for item in value]
    return value


class LegacyMapping(Mapping[str, Any]):
    """为迁移期旧调用方保留只读下标和 get；新业务代码使用属性。"""

    def __getitem__(self, key: str) -> Any:
        for item in fields(self):
            if item.name == key:
                value = getattr(self, key)
                if item.metadata.get("omit_none") and value is None:
                    break
                return to_dict(value)
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(to_dict(self))

    def __len__(self) -> int:
        return len(to_dict(self))

    def get(self, key: str, default: Any = None) -> Any:
        """兼容旧字典调用方读取领域模型字段。"""
        try:
            return self[key]
        except KeyError:
            return default
