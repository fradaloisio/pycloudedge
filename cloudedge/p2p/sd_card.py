"""SD card recordings over a running P2P session.

The vendor app lists and plays the recordings on the camera's SD card through
the same KCP/VVP session as live view:

* ``0x8000`` / ``0x8001`` tunnel an HTTP/1.0 request to the camera's own web
  server (``127.0.0.1``, Basic auth ``admin:<host_key>``). It answers JSON:
  ``search_by_month`` flags the days with recordings, ``search_by_day`` lists
  the day's recordings as ``"HHMMSS-HHMMSS"`` in camera local time.
* ``0x131A`` / ``0x131B`` control playback (start, seek, stop) and acknowledge
  it. Playback frames arrive like live frames, with stream id 2.

After a recording ends the camera continues with the next one, so a caller
that wants one recording stops playback after its duration.

Usage, with a running ``P2PStreamer``::

    sd_card = SdCard(streamer, device["host_key"])
    recordings = sd_card.recordings(date.today())
    if recordings:
        sd_card.start_playback(recordings[-1].start)  # pauses live view
        ...  # frames with stream id 2 reach on_frame
        sd_card.stop_playback()
"""

from __future__ import annotations

import base64
import json
import logging
import struct
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import TYPE_CHECKING, Any

from ..exceptions import CloudEdgeError

if TYPE_CHECKING:
    from .p2p_streamer import P2PStreamer, VvpMessage, VvpRequest

_LOGGER = logging.getLogger(__name__)

VVP_CMD_HTTP = 0x8000
VVP_CMD_HTTP_REPLY = 0x8001
VVP_CMD_PLAYBACK = 0x131A
VVP_CMD_PLAYBACK_REPLY = 0x131B

PLAYBACK_STOP = 0x01
PLAYBACK_SEEK = 0x06
PLAYBACK_START = 0x10

SEARCH_BY_MONTH = "/devices/record/search_by_month"
SEARCH_BY_DAY = "/devices/record/search_by_day"

# The app ends the start command with these two bytes; their meaning is
# unknown, the camera may need them.
_START_TRAILER = b"\x01\x02"


class SdCardError(CloudEdgeError):
    """The camera did not answer or refused an SD card request."""


@dataclass(frozen=True, order=True)
class Recording:
    """One recording on the SD card, in camera local time."""

    start: datetime
    end: datetime

    @property
    def duration(self) -> timedelta:
        return self.end - self.start


def build_http_request(
    path: str, fields: dict[str, Any], password: str, method: str = "POST"
) -> bytes:
    """Build the tunnelled HTTP request as the vendor app sends it."""
    url = f"http://127.0.0.1{path}"
    # The app escapes "/" in its JSON; keep the body byte-identical.
    body = (
        json.dumps(
            {"action": method, **fields, "deviceurl": url}, separators=(",", ":")
        )
        .replace("/", "\\/")
        .encode()
    )
    auth = base64.b64encode(f"admin:{password}".encode()).decode()
    head = (
        f"{method} {path} HTTP/1.0\r\n"
        "Host: 127.0.0.1\r\n"
        "User-Agent: Awesome HTTP Client\r\n"
        "Content-Type: text/plain, charset=us-ascii\r\n"
        "Connection: close\r\n"
        f"Authorization: Basic {auth}\r\n"
        f"Content-Length: {len(body)}\r\n\r\n"
    )
    return head.encode() + body


def build_playback_command(sub_command: int, when: datetime | None = None) -> bytes:
    """Build the 24-byte payload of a playback command (little endian)."""
    payload = struct.pack("<III", 0, sub_command, 0)
    if when is None:
        return payload + bytes(12)
    # The byte between day and hour is 0 in every command the app sent.
    timestamp = struct.pack(
        "<HBBBBBB",
        when.year,
        when.month,
        when.day,
        0,
        when.hour,
        when.minute,
        when.second,
    )
    trailer = _START_TRAILER if sub_command == PLAYBACK_START else bytes(2)
    return payload + timestamp + trailer + bytes(2)


def parse_http_reply(payload: bytes) -> tuple[int | None, Any]:
    """Return ``(http_code, http_result)`` from a tunnelled HTTP reply.

    ``http_result`` is a JSON string inside the JSON reply; it is decoded.
    """
    start = payload.find(b"{")
    if start < 0:
        raise SdCardError("camera reply contains no JSON")
    try:
        reply, _ = json.JSONDecoder().raw_decode(payload[start:].decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise SdCardError(f"camera reply is not valid JSON: {exc}") from exc
    result = reply.get("http_result")
    if isinstance(result, str) and result.strip():
        try:
            result = json.loads(result)
        except ValueError as exc:
            raise SdCardError(f"camera result is not valid JSON: {exc}") from exc
    return reply.get("http_code"), result


def parse_recording_days(result: list, year: int, month: int) -> list[date]:
    """Return the days flagged in a ``search_by_month`` result."""
    days = []
    for day, flag in enumerate(result, start=1):
        if flag:
            try:
                days.append(date(year, month, day))
            except ValueError:
                break
    return days


def parse_recordings(result: list, day: date) -> list[Recording]:
    """Return the recordings of a ``search_by_day`` result, sorted by start."""
    recordings = []
    for item in result:
        try:
            first, last = str(item).split("-", 1)
            start = datetime.combine(day, datetime.strptime(first, "%H%M%S").time())
            end = datetime.combine(day, datetime.strptime(last, "%H%M%S").time())
        except ValueError:
            _LOGGER.debug("Skipping unreadable recording entry %r", item)
            continue
        if end < start:  # the recording runs past midnight
            end += timedelta(days=1)
        recordings.append(Recording(start, end))
    return sorted(recordings)


class SdCard:
    """Lists and plays SD card recordings through a running ``P2PStreamer``.

    Blocking: call from a thread other than the streamer's. ``host_key`` is
    the device's ``host_key``; the camera's web server takes it as password,
    after the streamer's video password if one is set.
    Raises SdCardError when the camera does not answer or no session is open.
    """

    def __init__(
        self, streamer: P2PStreamer, host_key: str, *, timeout: float = 10.0
    ) -> None:
        self._streamer = streamer
        self._host_key = host_key
        self._timeout = timeout

    def recording_days(self, year: int, month: int) -> list[date]:
        """Return the days of a month that have recordings."""
        code, result = self._http(
            SEARCH_BY_MONTH,
            {
                "rec_type": 0,
                "videoid": 0,
                "month": f"{year:04d}{month:02d}",
            },
        )
        if code != 200:
            raise SdCardError(f"search_by_month answered HTTP {code}")
        return parse_recording_days(result or [], year, month)

    def recordings(self, day: date) -> list[Recording]:
        """Return the recordings of a day; empty while the day has none yet."""
        code, result = self._http(
            SEARCH_BY_DAY,
            {
                "rec_type": 0,
                "videoid": 0,
                "version": 1,
                "day": day.strftime("%Y%m%d"),
            },
        )
        # A day without recordings answers 500 rather than an empty list.
        if code == 500:
            return []
        if code != 200:
            raise SdCardError(f"search_by_day answered HTTP {code}")
        return parse_recordings(result or [], day)

    def start_playback(self, start: datetime) -> None:
        """Play from ``start`` (camera local time); pauses live view first."""
        self._playback(PLAYBACK_START, start)

    def seek(self, when: datetime) -> None:
        """Jump within the running playback."""
        self._playback(PLAYBACK_SEEK, when)

    def stop_playback(self) -> None:
        """Stop playback. Live view stays paused until ``resume_live``.

        The camera does not acknowledge a stop; this returns once it is sent.
        """
        self._command(
            VVP_CMD_PLAYBACK, build_playback_command(PLAYBACK_STOP), None, "stop"
        )

    def _password(self) -> str:
        return (self._streamer.video_password or "") + self._host_key

    def _http(self, path: str, fields: dict[str, Any]) -> tuple[int | None, Any]:
        reply = self._command(
            VVP_CMD_HTTP,
            build_http_request(path, fields, self._password()),
            VVP_CMD_HTTP_REPLY,
            path,
        )
        code, result = parse_http_reply(reply.payload)
        if code == 200 and not isinstance(result, list):
            raise SdCardError(f"{path} returned an invalid recording list")
        return code, result

    def _playback(self, sub_command: int, when: datetime | None = None) -> None:
        self._command(
            VVP_CMD_PLAYBACK,
            build_playback_command(sub_command, when),
            VVP_CMD_PLAYBACK_REPLY,
            f"playback command 0x{sub_command:02x}",
            pause_live=sub_command == PLAYBACK_START,
        )

    def _command(
        self,
        command: int,
        payload: bytes,
        reply_command: int | None,
        what: str,
        *,
        pause_live: bool = False,
    ) -> VvpMessage | None:
        try:
            request = self._streamer.send_vvp_command(
                command, payload, reply_command, pause_live=pause_live
            )
            return request.wait(self._timeout)
        except TimeoutError as exc:
            raise SdCardError(f"camera did not answer {what}") from exc
        except ConnectionError as exc:
            raise SdCardError(f"no P2P session for {what}") from exc
