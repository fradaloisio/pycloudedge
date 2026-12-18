"""VVP commands sent from other threads and the routing of their replies."""

import hashlib
import struct
from datetime import datetime
from types import SimpleNamespace

import pytest

from cloudedge.p2p import SdCard, SdCardError
from cloudedge.p2p.p2p_streamer import (
    VVP_CMD_START_LIVE,
    VVP_CMD_STOP,
    VVP_MAGIC,
    P2PStreamer,
    build_vvp_auth_md5,
    build_vvp_command,
    parse_vvp_messages,
)

HOST_KEY = "0123456789abcdef0123456789abcdef"
LICENCE_ID = "PPSL-012345-ABCDE"


class RecordingKcp:
    def __init__(self):
        self.sent = []

    def send_iva_data(self, data):
        self.sent.append(data)


def _session(kcp, next_sequence=4):
    return {
        "kcp": kcp,
        "host_key": HOST_KEY,
        "licence_id": LICENCE_ID,
        "video_id": 0,
        "next_sequence": next_sequence,
    }


def _streamer(**callbacks):
    streamer = P2PStreamer(
        SimpleNamespace(session_data={"userID": "1"}, country_code="IT"),
        {"serial_number": "ppsl0123456789", "host_key": HOST_KEY},
        **callbacks,
    )
    kcp = RecordingKcp()
    streamer._open_vvp_session(_session(kcp))
    return streamer, kcp


def _header(packet):
    magic, version, sequence, command = struct.unpack_from(">IIII", packet)
    length = struct.unpack_from(">I", packet, 0x30)[0]
    return magic, version, sequence, command, length


# ----------------------------------------------------------------------
# Wire format
# ----------------------------------------------------------------------


def test_command_header_carries_the_payload_length_and_its_auth():
    payload = bytes(24)
    packet = build_vvp_command(0x131A, 6, HOST_KEY, payload, LICENCE_ID)

    assert _header(packet) == (VVP_MAGIC, 1, 6, 0x131A, 24)
    assert packet[0x10:0x30].decode() == build_vvp_auth_md5(
        HOST_KEY, 6, 0x131A, 24, LICENCE_ID
    )
    assert packet[52:] == payload


def test_parse_splits_messages_and_reads_an_http_reply_to_the_end():
    ack = build_vvp_command(0x131B, 6, HOST_KEY, b"\x10" + bytes(11))
    http = bytearray(build_vvp_command(0x8001, 7, HOST_KEY, b'{"http_code":200}'))
    struct.pack_into(">I", http, 0x30, 0)  # the camera sends length 0

    messages = parse_vvp_messages(ack + bytes(http))

    assert [(m.command, m.sequence) for m in messages] == [(0x131B, 6), (0x8001, 7)]
    assert messages[0].payload == b"\x10" + bytes(11)
    assert messages[1].payload == b'{"http_code":200}'


def test_truncated_reply_does_not_complete_a_request():
    streamer, _ = _streamer()
    request = streamer.send_vvp_command(0x131A, b"start", reply_command=0x131B)
    streamer._send_vvp_commands(now=10.0)
    ack = build_vvp_command(0x131B, request.sequence, HOST_KEY, b"\x10" + bytes(11))

    streamer._handle_vvp_payload(ack[:-12])
    streamer._handle_vvp_payload(ack)
    assert request.wait(0).payload == b"\x10" + bytes(11)


def test_empty_reply_does_not_swallow_the_next_message():
    empty = build_vvp_command(0x131B, 4, HOST_KEY)
    full = build_vvp_command(0x131B, 5, HOST_KEY, b"ack")
    assert [m.payload for m in parse_vvp_messages(empty + full)] == [b"", b"ack"]


def test_parse_ignores_media_frames():
    assert parse_vvp_messages(b"\x00\x00\x01\xfd" + bytes(60)) == []


# ----------------------------------------------------------------------
# Commands and replies
# ----------------------------------------------------------------------


def test_the_session_loop_sends_queued_commands_with_the_next_sequence():
    streamer, kcp = _streamer()
    request = streamer.send_vvp_command(0x8000, b"query", reply_command=0x8001)

    assert kcp.sent == [], "only the session loop sends"
    streamer._send_vvp_commands(now=10.0)

    assert request.sequence == 4
    assert _header(kcp.sent[0])[2:] == (4, 0x8000, 5)
    assert streamer._next_vvp_sequence() == 5, "the next heartbeat goes on from it"


def test_a_reply_is_matched_by_sequence_and_command():
    unsolicited = []
    streamer, _ = _streamer(on_vvp_message=unsolicited.append)
    first = streamer.send_vvp_command(0x8000, b"a", reply_command=0x8001)
    second = streamer.send_vvp_command(0x8000, b"b", reply_command=0x8001)
    streamer._send_vvp_commands(now=10.0)

    # Replies in reverse order, plus one nobody asked for.
    streamer._handle_vvp_payload(build_vvp_command(0x8001, 5, HOST_KEY, b"two"))
    streamer._handle_vvp_payload(build_vvp_command(0x131B, 4, HOST_KEY, b"other"))
    streamer._handle_vvp_payload(build_vvp_command(0x8001, 4, HOST_KEY, b"one"))

    assert first.wait(0).payload == b"one"
    assert second.wait(0).payload == b"two"
    assert [(m.command, m.sequence) for m in unsolicited] == [(0x131B, 4)]


def test_a_command_without_reply_is_done_once_sent():
    streamer, _ = _streamer()
    request = streamer.send_vvp_command(0x131A, b"stop")
    streamer._send_vvp_commands(now=10.0)

    assert request.wait(0) is None


def test_a_reply_after_the_timeout_goes_to_on_vvp_message():
    unsolicited = []
    streamer, _ = _streamer(on_vvp_message=unsolicited.append)
    request = streamer.send_vvp_command(0x8000, b"a", reply_command=0x8001)
    streamer._send_vvp_commands(now=10.0)

    with pytest.raises(TimeoutError):
        request.wait(0)
    streamer._handle_vvp_payload(build_vvp_command(0x8001, 4, HOST_KEY, b"late"))

    assert [m.payload for m in unsolicited] == [b"late"]


def test_a_command_that_timed_out_before_sending_is_not_sent():
    streamer, kcp = _streamer()
    request = streamer.send_vvp_command(0x8000, b"a", reply_command=0x8001)

    with pytest.raises(TimeoutError):
        request.wait(0)
    streamer._send_vvp_commands(now=10.0)

    assert kcp.sent == []


def test_waiting_requests_fail_when_the_session_ends():
    streamer, _ = _streamer()
    sent = streamer.send_vvp_command(0x8000, b"a", reply_command=0x8001)
    streamer._send_vvp_commands(now=10.0)
    queued = streamer.send_vvp_command(0x8000, b"b", reply_command=0x8001)

    streamer._close_vvp_session()

    for request in (sent, queued):
        with pytest.raises(ConnectionError):
            request.wait(0)


def test_commands_need_an_open_session():
    streamer, _ = _streamer()
    streamer._close_vvp_session()

    with pytest.raises(ConnectionError):
        streamer.send_vvp_command(0x8000)
    with pytest.raises(ConnectionError):
        streamer.pause_live()


def test_nothing_from_an_ended_session_reaches_the_next_one():
    streamer, _ = _streamer()
    streamer.pause_live()
    streamer.send_vvp_command(0x131A, b"start", reply_command=0x131B)
    streamer._close_vvp_session()

    kcp = RecordingKcp()
    streamer._open_vvp_session(_session(kcp, next_sequence=1))
    streamer._send_vvp_commands(now=10.0)

    assert kcp.sent == []
    assert not streamer.live_paused


# ----------------------------------------------------------------------
# Live view paused for playback
# ----------------------------------------------------------------------


def test_pause_sends_stop_once_and_turns_off_the_live_restart():
    streamer, kcp = _streamer()
    streamer.pause_live()
    streamer._send_vvp_commands(now=10.0)
    streamer._send_vvp_commands(now=11.0)

    assert [_header(packet)[2:4] for packet in kcp.sent] == [(4, VVP_CMD_STOP)]
    assert streamer._restart_active_vvp_stream() is False
    assert len(kcp.sent) == 1


def test_pause_goes_out_before_the_commands_queued_after_it():
    streamer, kcp = _streamer()
    streamer.pause_live()
    streamer.send_vvp_command(0x131A, b"start", reply_command=0x131B)
    streamer._send_vvp_commands(now=10.0)

    assert [_header(packet)[3] for packet in kcp.sent] == [VVP_CMD_STOP, 0x131A]


def test_cancelled_command_cannot_let_playback_overtake_stop():
    streamer, kcp = _streamer()
    streamer.send_vvp_command(0x8000, b"first")
    expiring = streamer.send_vvp_command(0x8000, b"second", 0x8001)
    send = kcp.send_iva_data

    def send_and_replace_next(packet):
        send(packet)
        if len(kcp.sent) == 1:
            # Model the caller thread replacing the next command while
            # the session thread is sending the first one.
            with pytest.raises(TimeoutError):
                expiring.wait(0)
            streamer.pause_live()
            streamer.send_vvp_command(0x131A, b"start", 0x131B)

    kcp.send_iva_data = send_and_replace_next
    streamer._send_vvp_commands(now=10.0)
    streamer._send_vvp_commands(now=11.0)
    assert [_header(p)[3] for p in kcp.sent] == [0x8000, VVP_CMD_STOP, 0x131A]


@pytest.mark.parametrize("already_paused", [False, True])
def test_playback_timeout_before_dispatch_restores_previous_state(already_paused):
    streamer, kcp = _streamer()
    if already_paused:
        streamer.pause_live()
    with pytest.raises(SdCardError):
        SdCard(streamer, HOST_KEY, timeout=0).start_playback(datetime(2026, 1, 1))
    streamer._send_vvp_commands(now=10.0)
    assert streamer.live_paused is already_paused
    expected = [VVP_CMD_STOP] if already_paused else []
    assert [_header(p)[3] for p in kcp.sent] == expected


@pytest.mark.parametrize("explicit_pause", [False, True])
def test_playback_timeout_after_stop_only_undoes_its_own_pause(explicit_pause):
    streamer, kcp = _streamer()
    request = streamer.send_vvp_command(0x131A, b"start", 0x131B, pause_live=True)
    streamer._send_vvp_commands(now=10.0)
    if explicit_pause:
        streamer.pause_live()
    with pytest.raises(TimeoutError):
        request.wait(0)
    streamer._send_vvp_commands(now=11.0)
    assert streamer.live_paused is explicit_pause
    expected = [VVP_CMD_STOP, 0x131A]
    if not explicit_pause:
        expected.append(VVP_CMD_START_LIVE)
    assert [_header(p)[3] for p in kcp.sent] == expected


def test_one_timeout_cannot_undo_another_pending_playback_start():
    streamer, kcp = _streamer()
    first = streamer.send_vvp_command(0x131A, b"one", 0x131B, pause_live=True)
    second = streamer.send_vvp_command(0x131A, b"two", 0x131B, pause_live=True)
    with pytest.raises(TimeoutError):
        second.wait(0)
    streamer._send_vvp_commands(now=10.0)
    assert [_header(p)[3] for p in kcp.sent] == [VVP_CMD_STOP, 0x131A]
    with pytest.raises(TimeoutError):
        first.wait(0)
    assert not streamer.live_paused


def test_successful_playback_keeps_pause_after_another_start_times_out():
    streamer, _ = _streamer()
    first = streamer.send_vvp_command(0x131A, b"one", 0x131B, pause_live=True)
    second = streamer.send_vvp_command(0x131A, b"two", 0x131B, pause_live=True)
    streamer._send_vvp_commands(now=10.0)
    reply = build_vvp_command(0x131B, first.sequence, HOST_KEY, b"\x10" + bytes(11))
    streamer._handle_vvp_payload(reply)
    assert first.wait(0).sequence == first.sequence
    with pytest.raises(TimeoutError):
        second.wait(0)
    assert streamer.live_paused


def test_failed_stop_is_retried_before_playback():
    streamer, kcp = _streamer()
    send = kcp.send_iva_data

    def fail_once(packet):
        kcp.send_iva_data = send
        raise OSError("test send failure")

    kcp.send_iva_data = fail_once
    streamer.send_vvp_command(0x131A, b"start", 0x131B, pause_live=True)
    streamer._send_vvp_commands(now=10.0)
    assert not kcp.sent
    streamer._send_vvp_commands(now=11.0)
    assert [_header(p)[3] for p in kcp.sent] == [VVP_CMD_STOP, 0x131A]


def test_resume_sends_start():
    streamer, kcp = _streamer()
    streamer.pause_live()
    streamer._send_vvp_commands(now=10.0)
    streamer.resume_live()
    streamer._send_vvp_commands(now=11.0)

    assert [_header(packet)[3] for packet in kcp.sent] == [
        VVP_CMD_STOP,
        VVP_CMD_START_LIVE,
    ]


def test_commands_keep_a_paused_session_alive():
    streamer, _ = _streamer()
    assert streamer._media_idle_since(last_video_time=5.0, start=0.0) == 5.0

    streamer.pause_live()
    streamer._send_vvp_commands(now=30.0)

    assert streamer._media_idle_since(last_video_time=5.0, start=0.0) == 30.0
    streamer.resume_live()
    streamer._send_vvp_commands(now=40.0)
    assert (
        streamer._media_idle_since(last_video_time=5.0, start=0.0) == 40.0
    ), "live view gets its time from the resume on"


# ----------------------------------------------------------------------
# Video password
# ----------------------------------------------------------------------


def _token(secret, sequence, command, param):
    text = f"admin|{secret}|{VVP_MAGIC}|{sequence}|{command}|{param}|meari.p2p.ppcs"
    return hashlib.md5(f"{text}|{LICENCE_ID}".encode()).hexdigest().encode()


def test_without_a_video_password_commands_are_signed_with_the_host_key():
    streamer, kcp = _streamer()
    streamer.send_vvp_command(0x8000, b"query")
    streamer._send_vvp_commands(now=10.0)

    assert kcp.sent[0][0x10:0x30] == _token(HOST_KEY[:16], 4, 0x8000, 5)


def test_a_video_password_signs_every_command_with_password_and_host_key():
    # As the vendor app does once the password is entered: password followed
    # by the whole host key, not only its first 16 characters.
    streamer = P2PStreamer(
        SimpleNamespace(session_data={"userID": "1"}, country_code="IT"),
        {"serial_number": "ppsl0123456789", "host_key": HOST_KEY},
        video_password="secret!",
    )
    kcp = RecordingKcp()
    session = _session(kcp)
    session["host_key"] = streamer._vvp_key()
    streamer._open_vvp_session(session)

    streamer.send_vvp_command(0x8000, b"query")
    streamer.pause_live()
    streamer._send_vvp_commands(now=10.0)

    secret = "secret!" + HOST_KEY
    assert kcp.sent[0][0x10:0x30] == _token(secret, 4, VVP_CMD_STOP, 8)
    assert kcp.sent[1][0x10:0x30] == _token(secret, 5, 0x8000, 5)
