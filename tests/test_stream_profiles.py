import json

import pytest

from cloudedge.client import _extract_app_streaming_metadata
from cloudedge.p2p.p2p_streamer import P2PStreamer
from cloudedge.stream_profiles import (
    get_available_live_stream_ids,
    get_live_stream_profiles,
    ppcs_protocol,
    select_default_live_stream_id,
    select_live_stream_id,
    supports_adaptive_live_stream,
)


def _raw_device(caps, version=80):
    return {
        "deviceUUID": "device-uuid",
        "capability": json.dumps(
            {
                "ver": version,
                "caps": json.dumps(caps, separators=(",", ":")),
            }
        ),
    }


def test_preserves_streaming_metadata_alongside_device_region():
    metadata = _extract_app_streaming_metadata({
        "deviceUUID": "uuid", "p2pInit": "init", "deviceP2P": "ppcs",
        "relayLicenseID": "relay", "hostKey1": "key", "shareAccessSign": "sign",
        "asFriend": 1, "factory": 9, "region": "Europe/Rome",
        "deviceVersionID": "vendor-b8-model-1.2.3",
    })
    assert metadata.items() >= {
        "device_uuid": "uuid", "p2p_init": "init", "device_p2p": "ppcs",
        "relay_license_id": "relay", "host_key1": "key", "share_access_sign": "sign",
        "as_friend": 1, "factory": 9, "device_region": "Europe/Rome",
        "firmware_code": "vendor-b8-model-1.2.3",
    }.items()


def test_extracts_nested_android_stream_capabilities():
    raw = _raw_device(
        {
            "vst": 2,
            "bps2": json.dumps({"0": "2304x1296@15", "2": "640x360@15"}),
            "msc": json.dumps([{"v_id": 2, "bps2": {"2": "640x360@15"}}]),
            "adb": 1,
            "sfi": 2,
            "mcps": 65536,
        },
        version=81,
    )

    metadata = _extract_app_streaming_metadata(raw)

    assert metadata["device_uuid"] == "device-uuid"
    assert metadata["capability_version"] == 81
    assert metadata["bps2"] == {"0": "2304x1296@15", "2": "640x360@15"}
    assert metadata["msc"][0]["v_id"] == 2
    assert metadata["adb"] == 1
    assert metadata["sfi"] == 2
    assert metadata["mcps"] == 65536


def test_older_camera_with_unescaped_quotes_keeps_its_capabilities():
    raw = {
        "deviceP2P": "ppcs",
        "capability": '{"ver":15,"caps":"{"bps2":{"2":"640x360"},"p2p":2}","cat":"snap"}',
    }

    device = _extract_app_streaming_metadata(raw)

    assert device["capability_version"] == 15
    assert select_default_live_stream_id(device) == 102
    assert ppcs_protocol(device) == 2
    # All other cameras stay as they are.
    other = _extract_app_streaming_metadata({**raw, "deviceP2P": "other"})
    assert "capabilities" not in other


def test_older_camera_without_capabilities_gets_the_sub_stream_like_in_the_app():
    device = {"device_p2p": "ppcs"}

    assert select_default_live_stream_id(device) == 1
    assert ppcs_protocol(device) is None


def test_adaptive_camera_prefers_stream_105_and_exposes_fixed_profiles():
    device = _extract_app_streaming_metadata(
        _raw_device(
            {
                "bps2": {"0": "2304x1296@15", "2": "640x360@15"},
                "adb": 1,
            },
            version=81,
        )
    )

    assert supports_adaptive_live_stream(device) is True
    assert get_available_live_stream_ids(device) == [105, 100, 102]
    assert select_default_live_stream_id(device) == 105
    assert select_live_stream_id(device, prefer_low=True) == 102

    profiles = get_live_stream_profiles(device)
    assert profiles[1] == {
        "video_id": 100,
        "profile_key": 0,
        "adaptive": False,
        "description": "2304x1296@15",
        "width": 2304,
        "height": 1296,
        "fps": 15,
    }


def test_fixed_profile_selection_maps_bps2_key_to_100_family():
    device = _extract_app_streaming_metadata(
        _raw_device({"bps2": {"2": "1280x720@12"}})
    )

    assert select_default_live_stream_id(device) == 102
    assert get_available_live_stream_ids(device) == [102]


def test_multi_sensor_profiles_use_lowest_video_channel_like_android():
    device = _extract_app_streaming_metadata(
        _raw_device(
            {
                "msc": [
                    {"v_id": 4, "bps2": {"0": "1920x1080@15"}},
                    {"v_id": 1, "bps2": {"3": "320x180@10"}},
                ]
            }
        )
    )

    assert select_default_live_stream_id(device) == 103
    assert get_available_live_stream_ids(device) == [103]


def test_legacy_bitrate_mask_uses_android_default_priority():
    device = {"bps": (1 << 0) | (1 << 2)}

    assert select_default_live_stream_id(device) == 2
    assert get_available_live_stream_ids(device) == [0, 2]


def test_device_type_16_forces_stream_zero():
    device = {
        "type_id": 16,
        "capability_version": 81,
        "adb": 1,
        "bps2": {"2": "640x360@15"},
    }

    assert select_default_live_stream_id(device) == 0
    assert select_live_stream_id(device, prefer_low=True) == 0
    assert get_available_live_stream_ids(device) == [0]


def test_single_stream_vst_device_defaults_to_its_only_stream():
    device = {"vst": 1}

    assert get_available_live_stream_ids(device) == [0]
    assert select_default_live_stream_id(device) == 0
    assert select_live_stream_id(device, prefer_low=True) == 0


def test_dual_stream_vst_device_prefers_sub_stream():
    device = {"vst": 2}

    assert get_available_live_stream_ids(device) == [0, 1]
    assert select_default_live_stream_id(device) == 1
    assert select_live_stream_id(device, prefer_low=True) == 1


def test_profile_key_four_is_default_when_it_is_the_only_profile():
    device = {"bps2": {"4": "640x360@15"}}

    assert get_available_live_stream_ids(device) == [104]
    assert select_default_live_stream_id(device) == 104
    assert select_live_stream_id(device, prefer_low=True) == 104


def test_profile_key_four_stays_selectable_below_lower_keys():
    device = {"bps2": {"0": "2304x1296@15", "4": "512x288@10"}}

    assert get_available_live_stream_ids(device) == [100, 104]
    assert select_default_live_stream_id(device) == 100
    assert select_live_stream_id(device, prefer_low=True) == 104


def test_malformed_profile_fps_does_not_break_stream_selection():
    # "640x360@1.2.3": the fps is unusable, but the profile is still a
    # stream the camera offers and keeps its resolution (C48).
    device = {"bps2": {"0": "2304x1296@15", "2": "640x360@1.2.3"}}

    assert get_available_live_stream_ids(device) == [100, 102]
    assert select_live_stream_id(device, prefer_low=True) == 102
    malformed = get_live_stream_profiles(device)[1]
    assert (malformed["width"], malformed["height"]) == (640, 360)
    assert "fps" not in malformed


def test_bitrate_mask_without_usable_bits_falls_back_to_legacy_streams():
    device = {"bps": 1 << 10}

    assert get_available_live_stream_ids(device) == [0, 1]
    assert select_default_live_stream_id(device) == 0
    assert select_live_stream_id(device, prefer_low=True) == 1


@pytest.mark.parametrize(
    "device",
    [
        {},
        {"vst": 1},
        {"vst": 2},
        {"bps": (1 << 0) | (1 << 2)},
        {"bps": 1 << 1},
        {"bps": 1 << 10},
        {"bps": (1 << 1) | (1 << 10)},
        {
            "type_id": 16,
            "capability_version": 81,
            "adb": 1,
            "bps2": {"2": "640x360@15"},
        },
        {"type_id": 16, "bps2": {"0": "1920x1080@15", "2": "640x360@15"}},
        {"bps2": {"2": "1280x720@15"}},
        {"bps2": {"4": "640x360@15"}},
        {"bps2": {"0": "2304x1296@15", "4": "512x288@10"}},
        {
            "capability_version": 81,
            "adb": 1,
            "bps2": {"0": "2304x1296@15", "2": "640x360@15"},
        },
        {"msc": [{"v_id": 1, "bps2": {"3": "320x180@10"}}]},
        {"msc": json.dumps([{"v_id": 2, "bps2": {"4": "640x360@15"}}])},
        {"bps2": json.dumps({"4": "640x360@15"})},
    ],
)
def test_selected_stream_always_belongs_to_available_streams(device):
    available = get_available_live_stream_ids(device)

    assert select_default_live_stream_id(device) in available
    assert select_live_stream_id(device, prefer_low=True) in available


class _RefreshCapabilityApi:
    def refresh_streaming_metadata(self, device):
        device.update(
            {
                "capability_version": 81,
                "adb": 1,
                "bps2": {"0": "1920x1080@15"},
            }
        )
        return device

    def get_device_online_status(self, serial_number):
        return "online"


def test_streamer_reselects_automatic_video_id_after_metadata_refresh(monkeypatch):
    streamer = P2PStreamer(
        api=_RefreshCapabilityApi(),
        device={
            "serial_number": "ppsl123",
            "device_uuid": "device-uuid",
            "host_key": "host-key",
            "name": "Camera",
        },
    )
    selected = []

    monkeypatch.setattr(
        "cloudedge.p2p.p2p_streamer._resolve_signaling_candidates",
        lambda api, device=None: [("signaling.example", 28974)],
    )

    class _Sig:
        def __init__(self, host, port):
            pass

        def connect(self):
            pass

        def send_logout(self, device_uuid):
            pass

        def close(self):
            pass

    monkeypatch.setattr("cloudedge.p2p.p2p_streamer.MsgSvrClient", _Sig)

    def capture_video_id(self, sig):
        selected.append(self._video_id)
        self.request_stop()
        return (1, 1)

    monkeypatch.setattr(P2PStreamer, "_do_stream", capture_video_id)

    assert streamer._video_id == 0
    assert streamer.run_session() == (1, 1)
    assert selected == [105]
