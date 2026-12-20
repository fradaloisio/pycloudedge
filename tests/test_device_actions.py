"""Direct 800-series action command regressions."""
import base64
import json
from unittest.mock import Mock

import pytest

from cloudedge import CloudEdgeClient, ConfigurationError
from cloudedge.iot_parameters import get_parameter_code_by_name, get_parameter_name


@pytest.fixture
def client(tmp_path):
    c = CloudEdgeClient(
        "user@example.test",
        "password",
        "US",
        "+1",
        session_cache_file=str(tmp_path / "session"),
    )
    c.OPENAPI_BASE_URL = "https://openapi.example.test"
    c.session_data = {
        "userToken": "token",
        "userID": "123",
        "iotPlatformKeys": {"accessid": "id", "accesskey": "key"},
    }
    c._save_session_cache = Mock()
    response = Mock(status_code=200)
    response.json.return_value = {"code": 100001}
    c._make_request = Mock(return_value=response)
    return c


def sent_params(client):
    return client._make_request.call_args.kwargs["params"]


def decoded_iot(client):
    payload = json.loads(base64.b64decode(sent_params(client)["params"]))
    return payload["iot"]


def test_ordinary_config_write_targets_server(client):
    assert client.set_device_config(
        "123456789", {"150": 1}, auto_wake=False
    ) is True
    assert sent_params(client)["target"] == "server"
    assert decoded_iot(client) == {"150": 1}


def test_direct_action_write_omits_target(client):
    assert client.set_device_config(
        "123456789", {"845": 1}, auto_wake=False, direct=True
    ) is True
    assert "target" not in sent_params(client)
    assert decoded_iot(client) == {"845": 1}


def test_send_device_action_uses_direct_write(client):
    client.find_device_by_name = Mock(return_value={
        "serial_number": "123456789",
        "device_id": 42,
    })
    client.set_device_config = Mock(return_value=True)

    assert client.send_device_action("Pet Camera", "PET_FEED") is True
    client.set_device_config.assert_called_once_with(
        "123456789",
        {"845": 1},
        auto_wake=True,
        device_id=42,
        direct=True,
    )


def test_send_device_action_rejects_configuration_code(client):
    client.find_device_by_name = Mock(return_value={
        "serial_number": "123456789",
        "device_id": 42,
    })
    with pytest.raises(ConfigurationError):
        client.send_device_action("Pet Camera", "150")


def test_trigger_pet_feed_sends_845(client):
    client.send_device_action = Mock(return_value=True)
    assert client.trigger_pet_feed("Pet Camera", auto_wake=False) is True
    client.send_device_action.assert_called_once_with(
        "Pet Camera", "PET_FEED", 1, auto_wake=False
    )


def test_dispense_pet_food_sends_parts_json(client):
    client.send_device_action = Mock(return_value=True)
    assert client.dispense_pet_food("Feeder", portions=2) is True
    client.send_device_action.assert_called_once_with(
        "Feeder", "PET_FEED_2", '{"parts":2}', auto_wake=True
    )


@pytest.mark.parametrize("portions", [0, -1, True, 1.5])
def test_dispense_pet_food_rejects_invalid_portions(client, portions):
    with pytest.raises(ConfigurationError):
        client.dispense_pet_food("Feeder", portions=portions)


def test_corrected_ptz2_names_keep_legacy_aliases():
    assert get_parameter_name("841") == "START_PTZ_2"
    assert get_parameter_name("842") == "STOP_PTZ_2"
    assert get_parameter_code_by_name("PET_FEEDER_STATUS") == "841"
    assert get_parameter_code_by_name("PET_FEEDER_CONTROL") == "842"


def test_direct_write_disables_http_retries(client):
    assert client.set_device_config(
        "123456789", {"845": 1}, auto_wake=False, direct=True
    ) is True
    assert client._make_request.call_args.kwargs["retry"] is False


def test_ordinary_write_keeps_http_retries(client):
    assert client.set_device_config(
        "123456789", {"150": 1}, auto_wake=False
    ) is True
    assert client._make_request.call_args.kwargs["retry"] is True


@pytest.mark.parametrize("name", ["", "   "])
def test_send_device_action_rejects_empty_device_name(client, name):
    client.find_device_by_name = Mock()
    with pytest.raises(Exception):
        client.send_device_action(name, "PET_FEED")
    client.find_device_by_name.assert_not_called()


def test_send_device_action_rejects_unknown_action_code(client):
    client.find_device_by_name = Mock(return_value={
        "serial_number": "123456789",
        "device_id": 42,
    })
    with pytest.raises(ConfigurationError):
        client.send_device_action("Pet Camera", "899")
