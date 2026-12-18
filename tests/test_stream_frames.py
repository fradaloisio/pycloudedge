"""Stream id and camera timestamp of media frames (on_frame)."""
import struct
from types import SimpleNamespace

import pytest

from cloudedge.p2p.p2p_streamer import (
    STREAM_ID_LIVE,
    STREAM_ID_PLAYBACK,
    STREAM_TYPE_AUDIO,
    STREAM_TYPE_IFRAME,
    STREAM_TYPE_PFRAME,
    P2PStreamer,
    StreamFrame,
    stream_frame_metadata,
)


def _frame(frame_type, stream_id, timestamp_ms):
    """Header fields as a camera sends them (after decryption)."""
    shift = 8 if frame_type == STREAM_TYPE_IFRAME else 0
    frame = bytearray(0x34 + shift)
    frame[:4] = bytes((0, 0, 1, frame_type))
    struct.pack_into(">I", frame, 0x0C + shift, stream_id)
    struct.pack_into("<II", frame, 0x28 + shift, timestamp_ms, 1797585699)
    return bytes(frame)


def _streamer(**callbacks):
    return P2PStreamer(
        SimpleNamespace(session_data={"userID": "1"}, country_code="IT"),
        {"serial_number": "ppsl0123456789", "host_key": "0" * 32},
        **callbacks,
    )


@pytest.mark.parametrize(
    "frame_type", [STREAM_TYPE_IFRAME, STREAM_TYPE_PFRAME, STREAM_TYPE_AUDIO]
)
def test_metadata_reads_stream_id_and_timestamp(frame_type):
    frame = _frame(frame_type, STREAM_ID_PLAYBACK, 32214)

    assert stream_frame_metadata(frame) == (STREAM_ID_PLAYBACK, 32214)


def test_metadata_of_a_live_p_frame_header_from_a_camera():
    # 640x360 live P-frame at 4005 ms.
    header = bytes.fromhex(
        "000001fd" "ab000000" "01000000" "00000001" "00000000" "01000000"
        "f1000000" "00000000" "80020000" "68010000" "a50f0000" "9bf8246b"
        "7f000000"
    )
    assert stream_frame_metadata(header) == (STREAM_ID_LIVE, 4005)


def test_live_frames_reach_on_video_and_on_frame():
    frames, video = [], []
    streamer = _streamer(on_frame=frames.append, on_video=video.append)

    streamer._deliver_frame(
        STREAM_TYPE_PFRAME, _frame(STREAM_TYPE_PFRAME, STREAM_ID_LIVE, 4005), b"au"
    )

    assert video == [b"au"]
    assert frames == [StreamFrame(STREAM_TYPE_PFRAME, b"au", 4005, STREAM_ID_LIVE)]


def test_playback_frames_reach_only_on_frame():
    frames, video, audio = [], [], []
    streamer = _streamer(
        on_frame=frames.append, on_video=video.append, on_audio=audio.append
    )

    for frame_type in (STREAM_TYPE_IFRAME, STREAM_TYPE_AUDIO):
        frame = _frame(frame_type, STREAM_ID_PLAYBACK, 100)
        streamer._deliver_frame(frame_type, frame, b"media")

    assert video == [] and audio == []
    assert [frame.stream_id for frame in frames] == [STREAM_ID_PLAYBACK] * 2
