"""SD card queries and playback commands over a P2P session."""

import base64
from datetime import date, datetime

import pytest

from cloudedge.p2p.p2p_streamer import VvpMessage
from cloudedge.p2p.sd_card import (
    PLAYBACK_SEEK,
    PLAYBACK_START,
    PLAYBACK_STOP,
    VVP_CMD_HTTP,
    VVP_CMD_HTTP_REPLY,
    VVP_CMD_PLAYBACK,
    VVP_CMD_PLAYBACK_REPLY,
    Recording,
    SdCard,
    SdCardError,
    build_http_request,
    build_playback_command,
    parse_http_reply,
    parse_recordings,
)

HOST_KEY = "0123456789abcdef0123456789abcdef"


class FakeRequest:
    def __init__(self, reply):
        self.reply = reply

    def wait(self, timeout):
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


class FakeStreamer:
    """Answers each command from a script of replies."""

    def __init__(self, *replies):
        self.replies = list(replies)
        self.commands = []
        self.live_paused = False
        self.video_password = None
        self.closed = False

    def send_vvp_command(
        self, command, payload=b"", reply_command=None, *, pause_live=False
    ):
        if self.closed:
            raise ConnectionError("no P2P session is open")
        if pause_live:
            self.live_paused = True
        self.commands.append((command, payload, reply_command))
        return FakeRequest(self.replies.pop(0) if reply_command else None)


def http_reply(code, result):
    body = '{"http_code":%d,"http_result":"%s"}' % (code, result.replace('"', '\\"'))
    return VvpMessage(VVP_CMD_HTTP_REPLY, 0, b"\x00" + body.encode())


# ----------------------------------------------------------------------
# Wire format, as captured from the vendor app
# ----------------------------------------------------------------------


def test_http_request_matches_the_app():
    request = build_http_request(
        "/devices/record/search_by_month",
        {"rec_type": 0, "videoid": 0, "month": "202612"},
        HOST_KEY,
    )
    head, body = request.split(b"\r\n\r\n")

    assert head.split(b"\r\n")[0] == b"POST /devices/record/search_by_month HTTP/1.0"
    assert (
        b"Authorization: Basic " + base64.b64encode(b"admin:" + HOST_KEY.encode())
        in head
    )
    assert b"Content-Length: 126" in head
    assert body == (
        b'{"action":"POST","rec_type":0,"videoid":0,"month":"202612",'
        b'"deviceurl":"http:\\/\\/127.0.0.1\\/devices\\/record\\/search_by_month"}'
    )


def test_playback_start_matches_the_app():
    payload = build_playback_command(PLAYBACK_START, datetime(2026, 12, 17, 7, 38, 4))

    assert payload.hex() == "000000001000000000000000ea070c110007260401020000"


def test_playback_seek_and_stop_match_the_app():
    seek = build_playback_command(PLAYBACK_SEEK, datetime(2026, 12, 16, 10, 27, 33))

    assert seek.hex() == "000000000600000000000000ea070c10000a1b2100000000"
    assert build_playback_command(PLAYBACK_STOP).hex() == (
        "00000000" "01000000" + "00" * 16
    )


def test_http_reply_result_is_decoded():
    assert parse_http_reply(b'\x00{"http_code":200,"http_result":"[1,0,1]"}') == (
        200,
        [1, 0, 1],
    )


def test_recordings_are_sorted_and_may_run_past_midnight():
    day = date(2026, 12, 16)

    assert parse_recordings(["235955-000005", "075334-075344", "bad"], day) == [
        Recording(datetime(2026, 12, 16, 7, 53, 34), datetime(2026, 12, 16, 7, 53, 44)),
        Recording(datetime(2026, 12, 16, 23, 59, 55), datetime(2026, 12, 17, 0, 0, 5)),
    ]


# ----------------------------------------------------------------------
# SdCard
# ----------------------------------------------------------------------


@pytest.mark.parametrize("result", ["1", "{}", '"error"'])
def test_unexpected_search_result_raises_sd_card_error(result):
    streamer = FakeStreamer(http_reply(200, result), http_reply(200, result))
    card = SdCard(streamer, HOST_KEY)
    with pytest.raises(SdCardError):
        card.recording_days(2026, 12)
    with pytest.raises(SdCardError):
        card.recordings(date(2026, 12, 16))


def test_recording_days_of_a_month():
    streamer = FakeStreamer(http_reply(200, "[1,0,1" + ",0" * 28 + "]"))

    days = SdCard(streamer, HOST_KEY).recording_days(2026, 12)

    assert days == [date(2026, 12, 1), date(2026, 12, 3)]
    command, payload, reply = streamer.commands[0]
    assert (command, reply) == (VVP_CMD_HTTP, VVP_CMD_HTTP_REPLY)
    assert b'"month":"202612"' in payload


def test_recordings_of_a_day():
    streamer = FakeStreamer(http_reply(200, '["075334-075344","102733-102743"]'))

    recordings = SdCard(streamer, HOST_KEY).recordings(date(2026, 12, 16))

    assert [r.start.time().isoformat() for r in recordings] == ["07:53:34", "10:27:33"]
    assert recordings[0].duration.total_seconds() == 10
    assert b'"version":1,"day":"20261216"' in streamer.commands[0][1]


def test_a_day_without_recordings_answers_500():
    streamer = FakeStreamer(http_reply(500, ""))

    assert SdCard(streamer, HOST_KEY).recordings(date(2026, 12, 18)) == []


def test_playback_start_pauses_live_view_and_waits_for_the_ack():
    streamer = FakeStreamer(VvpMessage(VVP_CMD_PLAYBACK_REPLY, 0, b"\x10" + bytes(11)))

    SdCard(streamer, HOST_KEY).start_playback(datetime(2026, 12, 17, 7, 38, 4))

    assert streamer.live_paused
    command, payload, reply = streamer.commands[0]
    assert (command, reply) == (VVP_CMD_PLAYBACK, VVP_CMD_PLAYBACK_REPLY)
    assert payload == build_playback_command(
        PLAYBACK_START, datetime(2026, 12, 17, 7, 38, 4)
    )


def test_playback_stop_expects_no_ack():
    streamer = FakeStreamer()

    SdCard(streamer, HOST_KEY).stop_playback()

    assert streamer.commands == [
        (VVP_CMD_PLAYBACK, build_playback_command(PLAYBACK_STOP), None)
    ]


@pytest.mark.parametrize("error", [TimeoutError(), ConnectionError()])
def test_no_answer_raises_sd_card_error(error):
    streamer = FakeStreamer(error)

    with pytest.raises(SdCardError):
        SdCard(streamer, HOST_KEY).recordings(date(2026, 12, 16))


def test_playback_without_a_session_raises_sd_card_error():
    streamer = FakeStreamer()
    streamer.closed = True

    with pytest.raises(SdCardError):
        SdCard(streamer, HOST_KEY).start_playback(datetime(2026, 12, 17, 7, 38, 4))


def test_with_a_video_password_the_web_server_takes_it_before_the_host_key():
    streamer = FakeStreamer(http_reply(500, ""))
    streamer.video_password = "secret!"

    SdCard(streamer, HOST_KEY).recordings(date(2026, 12, 18))

    expected = base64.b64encode(b"admin:secret!" + HOST_KEY.encode())
    assert b"Authorization: Basic " + expected in streamer.commands[0][1]
