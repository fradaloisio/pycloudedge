"""Per-account app settings on the wire and in the local session cache."""
import time
from unittest.mock import patch

import pytest

from cloudedge import AppProfile, CloudEdgeClient


def test_profile_scopes_discovery_login_inventory_and_cache(tmp_path):
    opts = {"session_cache_file": str(tmp_path / "session")}
    user = ("user@example.test", "password", "BR", "+55")
    default = CloudEdgeClient(*user, **opts)
    profile = AppProfile("82", "83", "84", "6.1.1", "611")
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
    assert redirect["partnerId"] == "83"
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
    {"p2p_brand": "NaN"}, {"app_version_code": 123},
])
def test_invalid_profile_fields_are_rejected(kwargs):
    with pytest.raises(ValueError):
        AppProfile(**kwargs)
