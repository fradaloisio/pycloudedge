"""PPCS, the video connection of older Meari cameras (firmware of about 2020).

The cloud lists these cameras with ``deviceP2P: "ppcs"``. They do not answer
the msgsvr signaling of newer cameras. Instead, rendezvous servers named in
the camera's ``p2pInit`` tell both sides where the other one is, and the two
then talk directly over UDP, on numbered channels with their own
acknowledgements: channel 0 carries VVP commands, channel 1 the media. The
vendor app can also go through a relay. This module cannot: the camera must be
reachable directly, which on the same network it is.

Adapted from Ha-CloudEdge-Meari
(https://github.com/ajeanney/Ha-CloudEdge-Meari), which is distributed under
this license:

    MIT License

    Copyright (c) 2026 Anthony Jeanney

    Permission is hereby granted, free of charge, to any person obtaining a copy
    of this software and associated documentation files (the "Software"), to deal
    in the Software without restriction, including without limitation the rights
    to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
    copies of the Software, and to permit persons to whom the Software is
    furnished to do so, subject to the following conditions:

    The above copyright notice and this permission notice shall be included in all
    copies or substantial portions of the Software.

    THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
    IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
    FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
    AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
    LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
    OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
    SOFTWARE.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import re
import socket
import string
import time
from collections import defaultdict
from collections.abc import Callable
from typing import NamedTuple

from .turn_client import _open_udp_socket

_LOGGER = logging.getLogger(__name__)

CONTROL_CHANNEL = 0
MEDIA_CHANNEL = 1

ROOT_PORT = 32100
LAN_SEARCH_ADDRESS = ("255.255.255.255", 32108)

# Packet types
_HELLO = 0x00
_FIND_CAMERA = 0x20
_FIND_CAMERA_ACK = 0x21
_LAN_SEARCH = 0x30
_CAMERA_ADDRESS = 0x40
_PUNCH = 0x41
_READY = 0x42
_DATA = 0xD0
_DATA_ACK = 0xD1
_ALIVE = 0xE0
_ALIVE_ACK = 0xE1
_CLOSE = 0xF0

_ASK_INTERVAL = 1.0
_PUNCH_INTERVAL = 0.25
_PUNCH_PORT_RADIUS = 3  # like the vendor app, also try the ports next to it
_ALIVE_INTERVAL = 2.0
_RETRANSMIT_INTERVAL = 0.2
_PEER_SILENCE_TIMEOUT = 20.0
_CHUNK_SIZE = 1024
_MAX_EARLY_CHUNKS = 2048
_MAX_ACKS = 128
_MAX_BATCH = 256

_SUBSTITUTION = bytes.fromhex(
    "7c9ce84a13dedcb22f2123e4307b3d8cbc0b270c3cf79ae7087196009785efc1"
    "1fc4dba1c2ebd901faba3b05b81587832872d18b5ad6da9358feaacc6e1bf0a3"
    "88ab43c00db545384f502266207f075b14981d9ba72ab9a8cbf1fc4947063eb1"
    "0e043a945eee541134dd4df9ecc7c9e3781a6f706ba4bda95dd5f8e5bb26af42"
    "37d8e1020aae5f1cc573094e6924906d12b319ad748a2940f52dbea559e0f479"
    "d24bce8982488425c6912ba2fb8fe9a6b09e3f65f603312eac0f952c5ced39b7"
    "336c567eb4a0fd7a815351868d9f77ff6a80dfe2bf10d775645776f355cdd0c8"
    "18e6364162cf99f2324c67606192cad3ea637d16b68ed46835c3529d46441e17"
)
_INIT_SEED = bytes.fromhex(
    "4959433db5bf6da347534f6165e371e9677f02030badb3892b2f35c16b8b9597"
    "11e5a70deff1050783fb9d3bc5c713171d1f2529d3df"
)
# deviceUUID holds the camera id with its letters and digits swapped around.
_UUID_LETTERS = str.maketrans(
    "ABCDEFGHIJ" + string.digits + string.ascii_lowercase + "KLMNOPQRSTUVWXYZ",
    string.digits + string.ascii_uppercase + string.ascii_lowercase,
)
_CAMERA_ID = re.compile(r"([A-Z]{1,8})-(\d{1,9})-([A-Z]{1,8})")

_VVP_MAGIC = bytes.fromhex("56565099")
_VVP_HEADER_SIZE = 52

Address = tuple[str, int]


class PacketCipher:
    """The substitution cipher of PPCS packets, chained byte by byte."""

    def __init__(self, key: bytes) -> None:
        added = divided = xored = 0
        for byte in key[:20]:
            added += byte
            divided += byte // 3
            xored ^= byte
        offsets = (added, -added, divided, xored)
        # Each byte is XORed with what this table gives for the encrypted byte
        # before it.
        self._table = bytes(
            _SUBSTITUTION[(byte + offsets[byte & 3]) & 0xFF] for byte in range(256)
        )

    def encrypt(self, data: bytes) -> bytes:
        output = bytearray()
        previous = 0
        for byte in data:
            previous = byte ^ self._table[previous]
            output.append(previous)
        return bytes(output)

    def decrypt(self, data: bytes) -> bytes:
        # All encrypted bytes are known here, so whole packets go through at
        # once: byte by byte, video would be heavy on a small computer.
        mask = (b"\x00" + data)[:-1].translate(self._table)
        plain = int.from_bytes(data, "big") ^ int.from_bytes(mask, "big")
        return plain.to_bytes(len(data), "big")


def decode_init_string(init_string: str) -> tuple[list[str], bytes]:
    """Return the rendezvous servers and the packet key of a ``p2pInit``."""
    letters, _, key = init_string.partition(":")
    if not key or not re.fullmatch(r"(?:[A-P]{2})+", letters):
        raise ValueError("unreadable p2pInit")
    decoded = bytearray()
    checksum = 0x39
    for index, (high, low) in enumerate(zip(letters[::2], letters[1::2])):
        byte = (ord(high) - ord("A")) << 4 | (ord(low) - ord("A"))
        byte ^= checksum ^ _INIT_SEED[index % len(_INIT_SEED)]
        decoded.append(byte)
        checksum ^= byte
    servers = [name.strip() for name in decoded.decode("latin-1").split(",")]
    return [name for name in servers if name], key.encode()


def decode_device_uuid(device_uuid: str) -> bytes:
    """Return the camera id in a ``deviceUUID``, as PPCS packets carry it."""
    # The scrambled form ends in B and may list more after a comma.
    decoded = device_uuid.removesuffix("B").translate(_UUID_LETTERS).split(",")[0]
    match = _CAMERA_ID.fullmatch(decoded) or _CAMERA_ID.fullmatch(device_uuid)
    if match is None:
        raise ValueError("deviceUUID holds no PPCS camera id")
    prefix, number, suffix = match.groups()
    return (
        prefix.encode().ljust(8, b"\x00")
        + int(number).to_bytes(4, "big")
        + suffix.encode().ljust(8, b"\x00")
    )


class MediaFrame(NamedTuple):
    """One frame of the media channel."""

    frame_type: int
    timestamp_ms: int
    data: bytes


class MediaParser:
    """Cuts the byte stream of the media channel into frames.

    ``protocol`` is the camera's, see
    :func:`~cloudedge.stream_profiles.ppcs_protocol`.
    """

    IFRAME = 0xF0
    PFRAME = 0xF1
    AUDIO = 0xFA

    _MAX_FRAME_SIZE = 8 * 1024 * 1024

    def __init__(self, protocol: int) -> None:
        # The longer header has more room for the picture size. Both start with
        # the frame number and type and end with the timestamp and data size.
        self._header_size = 44 if protocol > 1 else 32
        self._buffer = bytearray()
        self._seen_types: set[int] = set()

    def feed(self, data: bytes) -> list[MediaFrame]:
        self._buffer += data
        frames = []
        while len(self._buffer) >= self._header_size:
            if self._buffer.startswith(_VVP_MAGIC):
                # Not seen by us: another client also unwraps media sent as
                # VVP messages.
                if len(self._buffer) < _VVP_HEADER_SIZE:
                    break
                del self._buffer[:_VVP_HEADER_SIZE]
                continue
            header = bytes(self._buffer[: self._header_size])
            size = int.from_bytes(header[-4:], "little")
            if size > self._MAX_FRAME_SIZE:
                raise ValueError("lost track of the PPCS media frames")
            end = self._header_size + size
            if len(self._buffer) < end:
                break
            media = bytes(self._buffer[self._header_size : end])
            del self._buffer[:end]
            if header[16] not in self._seen_types:
                self._seen_types.add(header[16])
                _LOGGER.debug(
                    "First PPCS frame of type 0x%02x: header %s, data %s...",
                    header[16], header.hex(), media[:8].hex(),
                )
            frame_type = self._frame_type(header[16], media)
            timestamp_ms = int.from_bytes(header[-12:-8], "little")
            frames.append(MediaFrame(frame_type, timestamp_ms, media))
        return frames

    @classmethod
    def _frame_type(cls, named: int, media: bytes) -> int:
        """The type the header names or, without one, what H.264 data shows."""
        if named in (cls.IFRAME, cls.PFRAME, cls.AUDIO):
            return named
        if not media.startswith(b"\x00\x00\x00\x01"):
            return named
        starts_stream = media[4:5] in (b"\x27", b"\x47", b"\x67")  # an SPS
        return cls.IFRAME if starts_stream else cls.PFRAME


def _pack_address(ip: str, port: int) -> bytes:
    return (
        b"\x00\x02"
        + port.to_bytes(2, "little")
        + socket.inet_aton(ip)[::-1]
        + bytes(8)
    )


def _unpack_address(data: bytes) -> Address | None:
    if len(data) < 8 or data[:2] != b"\x00\x02":
        return None
    port = int.from_bytes(data[2:4], "little")
    ip = socket.inet_ntoa(data[4:8][::-1])
    return (ip, port) if port and ip != "0.0.0.0" else None


def _shown(address: Address) -> str:
    """An address for the log, which people post: no public one."""
    ip, port = address
    return f"{ip}:{port}" if ipaddress.ip_address(ip).is_private else "public"


def _resolve(servers: list[str]) -> list[Address]:
    addresses: list[Address] = []
    for server in servers:
        try:
            found = socket.getaddrinfo(
                server, ROOT_PORT, socket.AF_INET, socket.SOCK_DGRAM
            )
        except (OSError, UnicodeError):
            _LOGGER.debug("Could not resolve a PPCS rendezvous server")
            continue
        addresses += [info[4][:2] for info in found]
    return list(dict.fromkeys(addresses))


def _local_ip(towards: Address) -> str:
    """Our address as the camera should see it, see _get_local_ips()."""
    advertised = os.environ.get("CLOUDEDGE_P2P_ADVERTISE_IP", "").split(",")[0].strip()
    if advertised:
        return advertised
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.connect(towards)
            return probe.getsockname()[0]
    except OSError:  # no route to this server; the others may do
        return "0.0.0.0"


class PpcsTransport:
    """The connection to one camera. Belongs to the P2P session's thread."""

    def __init__(self, init_string: str, device_uuid: str) -> None:
        """Raises ValueError when the cloud's data names no PPCS camera."""
        self._servers, key = decode_init_string(init_string or "")
        self._camera_id = decode_device_uuid(device_uuid or "")
        self._cipher = PacketCipher(key)
        self._sock: socket.socket | None = None
        self._camera: Address | None = None
        self.closed = False
        self._noted: set[str] = set()
        self._alive_at = 0.0
        self._heard_at = 0.0
        self._next_send: defaultdict[int, int] = defaultdict(int)
        self._next_receive: defaultdict[int, int] = defaultdict(int)
        # Chunks that arrived before an earlier one, by channel and number.
        self._early: defaultdict[int, dict[int, bytes]] = defaultdict(dict)
        self._unacknowledged: dict[tuple[int, int], tuple[bytes, float]] = {}

    # ------------------------------------------------------------------
    # Packets
    # ------------------------------------------------------------------

    def _note(self, event: str) -> None:
        """Log an event the first time."""
        if event not in self._noted:
            self._noted.add(event)
            _LOGGER.debug("First PPCS %s", event)

    def _send(self, packet_type: int, payload: bytes, to: Address) -> bytes:
        header = bytes((0xF1, packet_type)) + len(payload).to_bytes(2, "big")
        packet = self._cipher.encrypt(header + payload)
        self._send_raw(packet, to)
        return packet

    def _send_raw(self, packet: bytes, to: Address) -> None:
        try:
            self._sock.sendto(packet, to)
        except OSError as exc:
            # One unreachable address must not end the search, and what is
            # lost on an open connection is sent again.
            self._note(f"packet not sent: {exc}")

    def _tell(self, packet_type: int, payload: bytes = b"") -> None:
        """Send the camera something that it does not acknowledge."""
        for _ in range(3):  # one may get lost
            self._send(packet_type, payload, self._camera)

    def _receive(self, timeout: float) -> tuple[int, bytes, Address] | None:
        self._sock.settimeout(timeout)
        try:
            packet, source = self._sock.recvfrom(65535)
        except OSError:  # includes the timeout
            return None
        packet = self._cipher.decrypt(packet)
        if (
            len(packet) < 4
            or packet[0] != 0xF1
            or len(packet) != 4 + int.from_bytes(packet[2:4], "big")
        ):
            return None
        return packet[1], packet[4:], source

    # ------------------------------------------------------------------
    # Finding the camera
    # ------------------------------------------------------------------

    def connect(self, timeout: float, wanted: Callable[[], bool]) -> bool:
        """Find the camera; False once ``wanted`` says to give up.

        Asks the rendezvous servers and the local network, then knocks at
        every address they give until the camera answers from one of them.
        Raises TimeoutError when it does not.
        """
        self._sock = _open_udp_socket()
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        servers = _resolve(self._servers)
        _LOGGER.debug("PPCS search with %d servers", len(servers))
        candidates: set[Address] = set()
        answers: set[int] = set()
        try:
            return self._search(servers, candidates, answers, timeout, wanted)
        finally:
            _LOGGER.debug(
                "PPCS search ended: camera %s, server answers %s, addresses %s",
                "found" if self._camera else "not found",
                sorted(answers), sorted(map(_shown, candidates)),
            )

    def _search(
        self,
        servers: list[Address],
        candidates: set[Address],
        answers: set[int],
        timeout: float,
        wanted: Callable[[], bool],
    ) -> bool:
        server_ips = {ip for ip, _ in servers}
        first = True
        ask_at = punch_at = 0.0
        deadline = time.monotonic() + timeout
        while wanted():
            now = time.monotonic()
            if now >= deadline:
                raise TimeoutError(
                    "the camera did not answer over PPCS "
                    f"({len(candidates)} addresses tried)"
                )
            if now >= ask_at:
                self._ask(servers, first)
                first = False
                ask_at = now + _ASK_INTERVAL
            if now >= punch_at:
                for address in candidates:
                    self._punch(address)
                punch_at = now + _PUNCH_INTERVAL

            received = self._receive(0.1)
            if received is None:
                continue
            packet_type, payload, source = received
            if packet_type == _CAMERA_ADDRESS and source[0] in server_ips:
                address = _unpack_address(payload)
                if address and address not in candidates:
                    candidates.add(address)
                    self._punch(address)
            elif packet_type == _FIND_CAMERA_ACK and payload:
                answers.add(payload[0])
            elif payload != self._camera_id:
                continue
            elif packet_type == _READY:
                _LOGGER.debug("PPCS connection open (%s)", _shown(source))
                self._camera = source
                self._heard_at = time.monotonic()
                self._tell(_READY, self._camera_id)  # it may wait for ours
                return True
            elif packet_type == _PUNCH:
                candidates.add(source)
                self._send(_PUNCH, self._camera_id, source)
        return False

    def _ask(self, servers: list[Address], first: bool) -> None:
        port = self._sock.getsockname()[1]
        for ip, server_port in servers:
            self._send(_HELLO, b"", (ip, server_port))
            here = self._camera_id + _pack_address(_local_ip((ip, server_port)), port)
            if first:
                unknown = self._camera_id + _pack_address("0.0.0.0", port)
                self._send(_FIND_CAMERA, unknown, (ip, server_port))
                self._send(_FIND_CAMERA, here, (ip, server_port + 1))
                self._send(_FIND_CAMERA, here, (ip, server_port + 2))
            self._send(_FIND_CAMERA, here, (ip, server_port))
        self._send(_LAN_SEARCH, b"", LAN_SEARCH_ADDRESS)

    def _punch(self, address: Address) -> None:
        ip, port = address
        for near in range(port - _PUNCH_PORT_RADIUS, port + _PUNCH_PORT_RADIUS + 1):
            if 0 < near <= 0xFFFF:
                self._send(_PUNCH, self._camera_id, (ip, near))

    # ------------------------------------------------------------------
    # The open connection
    # ------------------------------------------------------------------

    def send(self, channel: int, data: bytes) -> None:
        """Send data on a channel, again until the camera acknowledges it."""
        for offset in range(0, len(data), _CHUNK_SIZE):
            number = self._next_send[channel]
            self._next_send[channel] = (number + 1) & 0xFFFF
            packet = self._send(
                _DATA,
                bytes((0xD1, channel))
                + number.to_bytes(2, "big")
                + data[offset : offset + _CHUNK_SIZE],
                self._camera,
            )
            self._unacknowledged[channel, number] = (packet, time.monotonic())

    def poll(self, timeout: float) -> list[tuple[int, bytes]]:
        """Return new ``(channel, data)`` in order, waiting up to ``timeout``.

        Also keeps the connection up. ``closed`` is True once the camera
        ended it or went silent.
        """
        now = time.monotonic()
        for key, (packet, sent_at) in list(self._unacknowledged.items()):
            if now - sent_at >= _RETRANSMIT_INTERVAL:
                self._send_raw(packet, self._camera)
                self._unacknowledged[key] = (packet, now)
        if now >= self._alive_at:
            self._send(_ALIVE, b"", self._camera)
            self._alive_at = now + _ALIVE_INTERVAL

        output: list[tuple[int, bytes]] = []
        acknowledge: defaultdict[int, list[int]] = defaultdict(list)
        for _ in range(_MAX_BATCH):
            received = self._receive(timeout)
            if received is None:
                break
            timeout = 0  # then only what has already arrived
            packet_type, payload, source = received
            if source == self._camera:
                self._heard_at = time.monotonic()
                self._handle(packet_type, payload, output, acknowledge)

        for channel, numbers in acknowledge.items():
            for start in range(0, len(numbers), _MAX_ACKS):
                part = numbers[start : start + _MAX_ACKS]
                self._send(
                    _DATA_ACK,
                    bytes((0xD1, channel))
                    + len(part).to_bytes(2, "big")
                    + b"".join(number.to_bytes(2, "big") for number in part),
                    self._camera,
                )
        if time.monotonic() - self._heard_at > _PEER_SILENCE_TIMEOUT:
            self.closed = True
        return output

    def _handle(
        self,
        packet_type: int,
        payload: bytes,
        output: list[tuple[int, bytes]],
        acknowledge: dict[int, list[int]],
    ) -> None:
        self._note(f"packet of type 0x{packet_type:02x}")
        if packet_type == _ALIVE:
            self._send(_ALIVE_ACK, b"", self._camera)
        elif packet_type == _PUNCH:  # it has not heard us yet
            self._send(_PUNCH, self._camera_id, self._camera)
            self._send(_READY, self._camera_id, self._camera)
        elif packet_type == _CLOSE:
            self.closed = True
        elif len(payload) < 4 or payload[0] != 0xD1:
            return
        elif packet_type == _DATA_ACK:
            channel, count = payload[1], int.from_bytes(payload[2:4], "big")
            for offset in range(4, min(len(payload) - 1, 4 + count * 2), 2):
                number = int.from_bytes(payload[offset : offset + 2], "big")
                self._unacknowledged.pop((channel, number), None)
        elif packet_type == _DATA:
            channel, number = payload[1], int.from_bytes(payload[2:4], "big")
            self._note(f"data on channel {channel}")
            if self._take(channel, number, payload[4:], output):
                acknowledge[channel].append(number)

    def _take(
        self, channel: int, number: int, data: bytes, output: list[tuple[int, bytes]]
    ) -> bool:
        """Put a chunk in its place; False when it cannot be kept yet."""
        early = self._early[channel]
        ahead = (number - self._next_receive[channel]) & 0xFFFF
        if ahead >= 0x8000:
            return True  # a repeat: our acknowledgement got lost
        if ahead:
            if len(early) >= _MAX_EARLY_CHUNKS:
                return number in early
            early.setdefault(number, data)
            return True
        while data is not None:
            output.append((channel, data))
            number = (number + 1) & 0xFFFF
            data = early.pop(number, None)
        self._next_receive[channel] = number
        return True

    def close(self) -> None:
        """Tell the camera that we leave, so it can sleep, and free the port."""
        if self._sock is None:
            return
        if self._camera is not None:
            self._tell(_CLOSE)
        self._sock.close()
        self._sock = None
        self.closed = True
