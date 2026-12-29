"""区分一次模型调用、调用内容与外部业务动作。"""

from __future__ import annotations

from collections.abc import Mapping
from copy import deepcopy
from dataclasses import asdict, dataclass
from typing import Any, Final, Literal

from .. import artifacts
from ..artifacts import ReplayDivergence
from ..tools.registry import SideEffect, Tool

CURRENT_PROTOCOL_VERSION: Final[int] = 2
OperationSource = Literal["business", "runtime"]


def protocol_version(spec: Mapping[str, Any]) -> int:
    version = spec.get("protocol_version", 1)
    if type(version) is not int or version not in (1, CURRENT_PROTOCOL_VERSION):
        raise ReplayDivergence(f"任务协议版本不受支持：{version!r}")
    return version


def _call_id(task_id: str, response_seq: int, call_index: int) -> str:
    return artifacts.tool_call_id(
        artifacts.content_hash(
            ["call", CURRENT_PROTOCOL_VERSION, task_id, response_seq, call_index]
        )
    )


def _fingerprint(name: str, args: Mapping[str, Any], digest: str, scope: str) -> str:
    return artifacts.content_hash(
        ["fingerprint", CURRENT_PROTOCOL_VERSION, name, args, digest, scope]
    )


@dataclass(frozen=True, slots=True)
class CallIdentity:
    call_id: str
    fingerprint: str
    contract_digest: str
    resource_scope: str
    response_seq: int
    call_index: int
    side_effect: SideEffect
    operation_id: str | None
    operation_source: OperationSource | None

    @property
    def effect_key(self) -> str:
        if self.operation_id is None:
            return self.call_id
        return artifacts.content_hash(["operation", CURRENT_PROTOCOL_VERSION, self.operation_id])

    def as_payload(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def create(
        cls, task_id: str, response_seq: int, tool: Tool, args: dict[str, Any]
    ) -> CallIdentity:
        tool.validate_args(args)
        scope = tool.scope()
        digest = tool.contract_digest(scope)
        call_id = _call_id(task_id, response_seq, 0)
        operation_id = None
        source: OperationSource | None = None
        if tool.side_effect == "write":
            operation_id = (
                None if tool.operation_key is None else tool.operation_key(deepcopy(args))
            )
            if operation_id is None:
                source = "runtime"
                operation_id = "harness:" + call_id
            else:
                source = "business"
                if (
                    not isinstance(operation_id, str)
                    or not operation_id.strip()
                    or operation_id.startswith("harness:")
                ):
                    raise ValueError(f"工具 {tool.name} 的业务键无效或使用了保留前缀 harness:")
        return cls(
            call_id,
            _fingerprint(tool.name, args, digest, scope),
            digest,
            scope,
            response_seq,
            0,
            tool.side_effect,
            operation_id,
            source,
        )

    @classmethod
    def from_payload(cls, payload: Mapping[str, Any]) -> CallIdentity:
        try:
            return cls(**{name: payload[name] for name in cls.__dataclass_fields__})
        except KeyError as exc:
            raise ReplayDivergence(f"调用身份缺少 {exc.args[0]}") from exc

    def verify(self, task_id: str, response_seq: int, name: str, args: dict[str, Any]) -> None:
        if (
            type(self.response_seq) is not int
            or self.response_seq != response_seq
            or type(self.call_index) is not int
            or self.call_index != 0
            or self.call_id != _call_id(task_id, response_seq, self.call_index)
        ):
            raise ReplayDivergence(f"工具 {name} 的调用 ID 与模型响应序号不一致")
        if (
            not isinstance(self.contract_digest, str)
            or not isinstance(self.resource_scope, str)
            or self.fingerprint
            != _fingerprint(name, args, self.contract_digest, self.resource_scope)
        ):
            raise ReplayDivergence(f"工具 {name} 的调用内容摘要不一致")
        if (
            self.side_effect == "read"
            and self.operation_id is None
            and self.operation_source is None
        ):
            return
        if self.side_effect == "write" and isinstance(self.operation_id, str):
            if (
                self.operation_source == "runtime"
                and self.operation_id == "harness:" + self.call_id
            ):
                return
            if (
                self.operation_source == "business"
                and self.operation_id.strip()
                and not self.operation_id.startswith("harness:")
            ):
                return
        raise ReplayDivergence(f"工具 {name} 的副作用类型与业务键不一致")
