"""Direct 800-series action command regressions."""
import base64
import json
from unittest.mock import Mock

import pytest
import requests

from cloudedge import (
    AuthenticationError,
    CloudEdgeClient,
    ConfigurationError,
    DeviceNotFoundError,
    NetworkError,
)
from cloudedge.iot_parameters import IOT_PARAMETERS, get_parameter_code_by_name, get_parameter_name


@pytest.fixture
def api_client(tmp_path):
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
    c._device_token_params = Mock(return_value={})
    return c


@pytest.fixture
def client(api_client):
    response = Mock(status_code=200)
    response.json.return_value = {"code": 100001}
    api_client._make_request = Mock(return_value=response)
    return api_client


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


def test_dispense_pet_food_sends_integer_portions(client):
    client.find_device_by_name = Mock(return_value={"serial_number": "123456789"})
    assert client.dispense_pet_food("Feeder", portions=2, auto_wake=False)
    assert decoded_iot(client) == {"850": 2}
    assert "target" not in sent_params(client)


@pytest.mark.parametrize("portions", [0, -1, True, 1.5])
def test_dispense_pet_food_rejects_invalid_portions(client, portions):
    with pytest.raises(ConfigurationError):
        client.dispense_pet_food("Feeder", portions=portions)


@pytest.mark.parametrize(
    ("code", "legacy", "ptz"),
    [
        ("841", "PET_FEEDER_STATUS", "START_PTZ_2"),
        ("842", "PET_FEEDER_CONTROL", "STOP_PTZ_2"),
    ],
)
def test_ptz2_aliases_preserve_existing_sensor_ids(client, code, legacy, ptz):
    assert IOT_PARAMETERS[code]["name"] == get_parameter_name(code) == legacy
    assert get_parameter_code_by_name(legacy) == get_parameter_code_by_name(ptz) == code
    client.find_device_by_name = Mock(return_value={"serial_number": "123456789"})
    assert client.send_device_action("Camera", ptz, auto_wake=False)
    assert decoded_iot(client) == {code: 1}
    assert "target" not in sent_params(client)


def test_corrected_names_keep_the_earlier_ones_working():
    for code, name, earlier in (
        ("197", "RGB_LIGHT_SWITCH", "ABNORMAL_NOISE_DETECTION"),
        ("122", "ONVIF_PASSWORD", "ONVIF_PORT"),
    ):
        assert get_parameter_name(code) == name
        assert {get_parameter_code_by_name(n) for n in (name, earlier)} == {code}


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
    with pytest.raises(DeviceNotFoundError):
        client.send_device_action(name, "PET_FEED")
    client.find_device_by_name.assert_not_called()


def test_send_device_action_rejects_unknown_action_code(client):
    client.find_device_by_name = Mock(return_value={
        "serial_number": "123456789",
        "device_id": 42,
    })
    with pytest.raises(ConfigurationError):
        client.send_device_action("Pet Camera", "899")


@pytest.fixture
def transport(api_client, monkeypatch):
    """Keep Requests' redirect handling, but never contact a real device."""
    api_client._renew_openapi_credentials = Mock()
    api_client._session.trust_env = False
    send = Mock()
    monkeypatch.setattr(api_client._session.get_adapter(api_client.OPENAPI_BASE_URL), "send", send)
    monkeypatch.setattr("time.sleep", lambda _: None)
    return send


def response(request, status, body):
    reply = requests.Response()
    reply.status_code = status
    reply.request = request
    reply.url = request.url
    reply._content = json.dumps(body).encode()
    reply._content_consumed = True
    return reply


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_direct_actions_never_follow_redirects(api_client, transport, status):
    def redirect(request, **kwargs):
        reply = response(request, status, {"code": 100001})
        reply.headers["Location"] = request.url
        return reply

    transport.side_effect = redirect
    with pytest.raises(NetworkError, match="redirect") as exc:
        api_client.set_device_config("123456789", {"845": 1}, auto_wake=False, direct=True)
    assert "signature" not in str(exc.value)
    assert transport.call_count == 1


def test_regular_config_still_follows_redirects(api_client, transport):
    def redirect_once(request, **kwargs):
        if transport.call_count == 1:
            reply = response(request, 307, {})
            reply.headers["Location"] = request.url
            return reply
        return response(request, 200, {"code": 100001})

    transport.side_effect = redirect_once
    assert api_client.set_device_config("123456789", {"150": 1}, auto_wake=False)
    assert transport.call_count == 2


@pytest.mark.parametrize("failure", ["timeout", "connection", 502, 503, 504, 401, "body401"])
def test_direct_action_transport_never_replays(api_client, transport, failure):
    def fail(request, **kwargs):
        if failure == "timeout":
            raise requests.ReadTimeout()
        if failure == "connection":
            raise requests.ConnectionError()
        if failure == "body401":
            return response(request, 200, {"errid": 401})
        return response(request, failure, {})

    transport.side_effect = fail
    error = AuthenticationError if failure in (401, "body401") else NetworkError
    with pytest.raises(error):
        api_client.set_device_config("123456789", {"845": 1}, auto_wake=False, direct=True)
    assert transport.call_count == 1
    api_client._renew_openapi_credentials.assert_not_called()
