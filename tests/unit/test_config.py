from pathlib import Path

import pytest

from cellwatch.agent.config import ConfigError, load_config

TOML = """
[can]
channel = "can0"
[mqtt]
host = "server.example"
device_id = "dev-1"
password = "from-file"
ca_file = "/ca.crt"
"""


def write(tmp_path: Path, text: str = TOML) -> Path:
    path = tmp_path / "agent.toml"
    path.write_text(text)
    return path


def test_file_and_defaults(tmp_path: Path) -> None:
    config = load_config(write(tmp_path), {})
    assert config.mqtt.port == 8883
    assert config.buffer.max_bytes == 500 * 1024 * 1024
    assert config.upload.ack_timeout_s == 15


def test_environment_wins(tmp_path: Path) -> None:
    env = {
        "CELLWATCH_AGENT_CAN_CHANNEL": "vcan0",
        "CELLWATCH_AGENT_MQTT_PORT": "1234",
        "CELLWATCH_AGENT_BUFFER_MAX_MB": "1",
    }
    config = load_config(write(tmp_path), env)
    assert (config.can.channel, config.mqtt.port) == ("vcan0", 1234)
    assert config.buffer.max_bytes == 1024 * 1024


@pytest.mark.parametrize(
    "text",
    [
        "",
        "not toml",
        TOML + "surprise = 1",
        TOML.replace('password = "from-file"', ""),
        TOML.replace("dev-1", "dev/+"),
    ],
)
def test_bad_configuration_is_refused(tmp_path: Path, text: str) -> None:
    with pytest.raises(ConfigError):
        load_config(write(tmp_path, text), {})


def test_password_is_not_shown(tmp_path: Path) -> None:
    assert "from-file" not in repr(load_config(write(tmp_path), {}))
