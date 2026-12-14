"""Per-account app settings on the wire and in the local session cache."""
import time
from unittest.mock import patch

import pytest

from cloudedge import AppProfile, CLOUDEDGE_PROFILE, COCOCAM_PROFILE, CloudEdgeClient


@pytest.mark.parametrize("profile", [AppProfile("82", "83", "84", "6.1.1", "611"), COCOCAM_PROFILE])
def test_profile_scopes_discovery_login_inventory_and_cache(tmp_path, profile):
    opts = {"session_cache_file": str(tmp_path / "session")}
    user = ("user@example.test", "password", "BR", "+55")
    default = CloudEdgeClient(*user, **opts)
    custom = CloudEdgeClient(*user, **opts, app_profile=profile)
    default._save_session_cache({"loginTime": time.time(), "userID": "u", "userToken": "t"})
    assert default._load_session_cache()
    assert custom._load_session_cache() is None

    with (
        patch.object(custom._session, "get") as discover,
        patch.object(custom._session, "post") as login,
        patch.object(custom, "_fetch_iot_config"),
    ):
        discover.return_value.json.return_value = {
            "resultCode": "1001", "result": {"apiServer": "https://api.example.test"}
        }
        login.return_value.status_code = 200
        login.return_value.json.return_value = {
            "resultCode": "1001", "result": {"userID": "u", "userToken": "t"}
        }
        assert custom.authenticate()
    redirect = discover.call_args.kwargs["params"]
    assert redirect["partnerId"] == profile.partner_id
    assert redirect["countryCode"] == "BR" and redirect["phoneCode"] == "55"
    for body in (redirect, login.call_args.kwargs["data"], custom._generate_device_body()):
        assert body["sourceApp"] == "82"
        assert body["appVer"] == "6.1.1"
        assert body["appVerCode"] == "611"
    assert custom._load_session_cache()
    assert default._load_session_cache() is None
    assert default.app_profile == AppProfile()
    assert "app_profile" not in default._cache_identity()
    with patch.object(custom, "_make_request") as request:
        request.return_value.json.return_value = {"resultCode": "1001", "result": {"homes": []}}
        custom.get_homes()
        assert "sourceApp=82&" in request.call_args.args[1]


@pytest.mark.parametrize("kwargs", [
    {"source_app": "8&other=1"}, {"app_version": "1?x"}, {"partner_id": ""},
    {"p2p_app_version": "6&other=1"}, {"p2p_brand": "NaN"}, {"app_version_code": 123},
])
def test_invalid_profile_fields_are_rejected(kwargs):
    with pytest.raises(ValueError):
        AppProfile(**kwargs)


def test_explicit_none_preserves_cloudedge_defaults(tmp_path):
    opts = {"session_cache_file": str(tmp_path / "session")}
    user = ("user@example.test", "password", "BR", "+55")
    client = CloudEdgeClient(*user, **opts, app_profile=None)
    assert client.app_profile == AppProfile()
    assert client._cache_identity() == CloudEdgeClient(*user, **opts)._cache_identity()
    with pytest.raises(TypeError, match="app_profile"):
        CloudEdgeClient(*user, **opts, app_profile="8")


@pytest.mark.parametrize("partner", ["8", "82", "83"])
def test_platform_config_uses_account_partner_for_mqtt_and_openapi(tmp_path, partner):
    import base64
    import json
    from Crypto.Cipher import AES
    from Crypto.Util.Padding import pad

    client = CloudEdgeClient(
        "user@example.test", "password", "BR", "+55",
        app_profile=COCOCAM_PROFILE if partner == "82" else AppProfile(partner_id=partner),
        session_cache_file=str(tmp_path / "session"),
    )
    client.BASE_URL = "https://api.example.test"
    client.session_data = {"userID": "123", "userToken": "fake"}
    expiry = int((time.time() + 3600) * 1000)
    # Construct an offline response with fake values for this partner only.
    expected = {"accessid": "test-id", "accesskey": "test-key"}
    payload = base64.b64encode(json.dumps(expected).encode()) + b"-signature"
    key = base64.b64encode(f"123{partner}a{expiry}".encode())[:16]
    cipher = AES.new(key, AES.MODE_CBC, key)
    signature = base64.b64encode(cipher.encrypt(pad(payload, AES.block_size))).decode()
    with patch.object(client._session, "get") as fetch:
        fetch.return_value.json.return_value = {"resultCode": "1001", "result": {
            "pfApi": {"platform": {"signature": signature, "expireTime": expiry},
                      "mqtt": {"host": "mqtt.example.test", "port": "1883"}}
        }}
        client._fetch_iot_config(force_refresh=True)
    assert client.session_data["iotPlatformKeys"] == expected
    assert client.session_data["mqtt"]["mqtt_access_id"] == expected["accessid"]
    assert client.session_data["mqtt"]["mqtt_access_key"] == expected["accesskey"]


def test_application_presets_are_independent_and_match_their_protocols():
    assert COCOCAM_PROFILE == AppProfile("82", "82", "82", "6.1.1", "611", "6.1.1a8.0.0")
    assert CLOUDEDGE_PROFILE == AppProfile("8", "8", "77", "6.2.8", "643", "5.9.2a16")
