"""Agent configuration: a TOML file, overridden by environment variables, checked at start.

``CELLWATCH_AGENT_MQTT_HOST`` overrides ``host`` in the ``[mqtt]`` table, and so on.
"""

import os
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, SecretStr, ValidationError, model_validator

ENV_PREFIX = "CELLWATCH_AGENT_"
DEFAULT_CONFIG_PATH = Path("/etc/cellwatch/agent.toml")
MIB = 1024 * 1024


class ConfigError(Exception):
    pass


class _Section(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CanConfig(_Section):
    channel: Annotated[str, Field(min_length=1)] = "can0"


class MqttConfig(_Section):
    host: Annotated[str, Field(min_length=1)]
    port: Annotated[int, Field(ge=1, le=65535)] = 8883
    device_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$")]
    password: SecretStr | None = None
    password_file: Path | None = None
    ca_file: Path

    @model_validator(mode="after")
    def _one_password_source(self) -> Self:
        if (self.password is None) == (self.password_file is None):
            raise ValueError("set exactly one of password and password_file")
        return self

    def read_password(self) -> str:
        if self.password is not None:
            return self.password.get_secret_value()
        assert self.password_file is not None
        return self.password_file.read_text().strip()


class BufferConfig(_Section):
    path: Path = Path("/var/lib/cellwatch/outbox.db")
    max_mb: Annotated[float, Field(gt=0)] = 500.0

    @property
    def max_bytes(self) -> int:
        return int(self.max_mb * MIB)


class UploadConfig(_Section):
    batch_age_s: Annotated[float, Field(gt=0)] = 10.0
    ack_timeout_s: Annotated[float, Field(gt=0)] = 15.0
    backoff_min_s: Annotated[float, Field(gt=0)] = 1.0
    backoff_max_s: Annotated[float, Field(gt=0)] = 60.0
    health_interval_s: Annotated[float, Field(gt=0)] = 60.0


class AgentConfig(_Section):
    can: CanConfig = CanConfig()
    mqtt: MqttConfig
    buffer: BufferConfig = BufferConfig()
    upload: UploadConfig = UploadConfig()
    log_level: str = "INFO"

    @property
    def status_path(self) -> Path:
        return self.buffer.path.with_suffix(".status.json")


def _apply_environment(data: dict[str, Any], environ: Mapping[str, str]) -> None:
    for name, value in environ.items():
        if not name.startswith(ENV_PREFIX) or name == f"{ENV_PREFIX}CONFIG":
            continue
        key = name.removeprefix(ENV_PREFIX).lower()
        section, _, field = key.partition("_")
        if section in ("can", "mqtt", "buffer", "upload") and field:
            data.setdefault(section, {})[field] = value
        else:
            data[key] = value


def load_config(path: Path | None, environ: Mapping[str, str] | None = None) -> AgentConfig:
    environ = os.environ if environ is None else environ
    if path is None and f"{ENV_PREFIX}CONFIG" in environ:
        path = Path(environ[f"{ENV_PREFIX}CONFIG"])
    if path is None and DEFAULT_CONFIG_PATH.exists():
        path = DEFAULT_CONFIG_PATH
    data: dict[str, Any] = {}
    if path is not None:
        try:
            data = tomllib.loads(path.read_text())
        except (OSError, tomllib.TOMLDecodeError) as error:
            raise ConfigError(f"cannot read {path}: {error}") from error
    _apply_environment(data, environ)
    try:
        return AgentConfig.model_validate(data)
    except ValidationError as error:
        problems = "; ".join(
            f"{'.'.join(map(str, item['loc'])) or 'config'}: {item['msg']}"
            for item in error.errors(include_input=False)
        )
        raise ConfigError(problems) from error
