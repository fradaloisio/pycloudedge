"""Older cameras (PPCS): reading the cloud's data and a whole live session.

The session runs over real UDP sockets on loopback, against a rendezvous
server and a camera that lose, repeat and reorder packets.
"""

import logging
import select
import socket
import struct
import threading
from types import SimpleNamespace

import pytest

from cloudedge.p2p import p2p_streamer, ppcs
from cloudedge.p2p.p2p_streamer import (
    VVP_CMD_START_LIVE,
    VVP_CMD_STOP,
    P2PStreamer,
    build_vvp_auth_md5,
)
from cloudedge.p2p.sd_card import VVP_CMD_HTTP, VVP_CMD_HTTP_REPLY

HOST_KEY = "0123456789abcdef0123456789abcdef"
LICENCE_ID = "sample-licence"
CAMERA_ID = b"ABCD".ljust(8, b"\0") + (12345).to_bytes(4, "big") + b"EFGHI".ljust(8, b"\0")
DEVICE = {
    "serial_number": "ppsl0123456789",
    "device_id": 7,
    "host_key": HOST_KEY,
    "relay_license_id": LICENCE_ID,
    "device_p2p": "ppcs",
    "device_uuid": "0123-ABCDEF-45678,LysuNsuB",  # ABCD-012345-EFGHI,licence
    "p2p_init": "EBGDEOBOKGICGAIAFF:sample-key",  # 127.0.0.1
}
IFRAME = b"\0\0\0\1\x67" + bytes(range(256)) * 20
PFRAME = b"\0\0\0\1\x41" + b"p" * 300
AUDIO = b"\xff\x7f" * 80
NOBODY = ("127.0.0.1", 9)


def test_cloud_data_and_cipher():
    servers = "AACCEIAHKBMOGEMLECCGFGBNDHMFDCNJCDBHFLGDFJNBPPOLHLFBHM:sample-key"
    assert ppcs.decode_init_string(servers) == (
        ["p2p1.example.test", "192.0.2.7"],
        b"sample-key",
    )
    assert ppcs.decode_device_uuid(DEVICE["device_uuid"]) == CAMERA_ID
    assert ppcs.decode_device_uuid("ABCD-012345-EFGHI") == CAMERA_ID
    # The search packet that cameras with the key "camera" are known for.
    cipher = ppcs.PacketCipher(b"camera")
    assert cipher.encrypt(bytes.fromhex("f1300000")).hex() == "2cba5f5d"
    data = bytes(range(256)) * 3
    assert cipher.decrypt(cipher.encrypt(data)) == data
    assert cipher.decrypt(b"") == b""


def test_a_public_address_stays_out_of_the_log():
    assert ppcs._shown(("192.168.1.20", 5000)) == "192.168.1.20:5000"
    assert ppcs._shown(("8.8.8.8", 5000)) == "public"


def media(frame_type, timestamp, data):
    header = bytearray(32)
    header[16] = frame_type
    struct.pack_into("<I", header, 20, timestamp)
    struct.pack_into("<I", header, 28, len(data))
    return bytes(header) + data


def test_media_without_a_frame_type_and_inside_vvp_messages():
    parser = ppcs.MediaParser()
    data = bytes.fromhex("56565099") + bytes(48) + media(15, 40, IFRAME)
    data += media(15, 80, PFRAME) + media(15, 90, AUDIO)

    frames = [frame for byte in data for frame in parser.feed(bytes((byte,)))]

    assert frames == [(0xF0, 40, IFRAME), (0xF1, 80, PFRAME), (15, 90, AUDIO)]


class FakeCamera(threading.Thread):
    """A rendezvous server and a camera; streams once asked the way it wants."""

    def __init__(
        self, licence_id=None, wants_http=False, known_to_server=True, leaves=False
    ):
        super().__init__(daemon=True)
        self.licence_id = licence_id
        self.wants_http = wants_http
        self.known_to_server = known_to_server
        self.leaves = leaves
        self.cipher = ppcs.PacketCipher(b"sample-key")
        self.server, self.sock = (
            socket.socket(socket.AF_INET, socket.SOCK_DGRAM) for _ in range(2)
        )
        for sock in (self.server, self.sock):
            sock.bind(("127.0.0.1", 0))
        self.commands = []
        self.replies = 0
        self.ready = False
        self.lost = None
        self.left = threading.Event()

    def reply(self, sock, client, packet_type, payload=b""):
        header = bytes((0xF1, packet_type)) + len(payload).to_bytes(2, "big")
        sock.sendto(self.cipher.encrypt(header + payload), client)

    def run(self):
        while not self.left.is_set():
            for sock in select.select([self.server, self.sock], [], [], 0.05)[0]:
                data, client = sock.recvfrom(65535)
                data = self.cipher.decrypt(data)
                if sock is self.server:
                    if data[1] == 0x20 and self.known_to_server:
                        assert data[4:24] == CAMERA_ID
                        # Off by one: the camera must be found next to it.
                        port = self.sock.getsockname()[1] - 1
                        address = b"\0\2" + port.to_bytes(2, "little")
                        address += bytes((1, 0, 0, 127)) + bytes(8)
                        self.reply(sock, client, 0x40, address)
                else:
                    self.answer(client, data[1], data[4:])
        self.server.close()
        self.sock.close()

    def answer(self, client, packet_type, payload):
        if packet_type == 0x30:
            self.reply(self.sock, client, 0x41, CAMERA_ID)
        elif packet_type == 0x41:
            self.reply(self.sock, client, 0x42, CAMERA_ID)
        elif packet_type == 0x42:
            self.ready = True
        elif packet_type == 0xF0:
            self.left.set()
        elif packet_type == 0xD1 and self.lost:
            # Everything but the lost chunk is acknowledged: send it again.
            self.reply(self.sock, client, 0xD0, self.lost)
            self.lost = None
            if self.leaves:
                self.reply(self.sock, client, 0xF0)
        elif packet_type == 0xD0 and payload[1] == 0:
            number, command = payload[2:4], payload[4:]
            self.reply(self.sock, client, 0xD1, b"\xd1\0\0\1" + number)
            sequence, name = struct.unpack_from(">II", command, 8)
            length = struct.unpack_from(">I", command, 0x30)[0]
            assert len(command) == 52 + length
            signed = [
                command[0x10:0x30].decode()
                == build_vvp_auth_md5(HOST_KEY, sequence, name, length, licence_id)
                for licence_id in (self.licence_id, None, LICENCE_ID)
            ]
            assert any(signed)
            video_id = command[0x38] if name != VVP_CMD_HTTP else None
            self.commands.append((name, video_id, signed[0]))
            if name == VVP_CMD_HTTP:
                assert command[52:].startswith(b"GET /devices/storage HTTP/1.0\r\n")
                reply = bytearray(command[:52]) + b"HTTP/1.0 200 OK\r\nprivate"
                struct.pack_into(">I", reply, 12, VVP_CMD_HTTP_REPLY)
                header = b"\xd1\0" + self.replies.to_bytes(2, "big")
                self.reply(self.sock, client, 0xD0, header + reply)
                self.replies += 1
            wanted = VVP_CMD_HTTP if self.wants_http else VVP_CMD_START_LIVE
            if name == wanted and signed[0] and self.ready:
                self.stream(client)

    def stream(self, client):
        stream = media(0xF0, 1674, IFRAME) + media(0xFA, 1680, AUDIO)
        stream += media(0xF1, 1724, PFRAME)
        chunks = [
            b"\xd1\1" + index.to_bytes(2, "big") + stream[start : start + 1024]
            for index, start in enumerate(range(0, len(stream), 1024))
        ]
        self.lost = chunks.pop(1)
        for chunk in (chunks[0], *reversed(chunks)):  # the first one twice
            self.reply(self.sock, client, 0xD0, chunk)


@pytest.fixture
def play(monkeypatch):
    """Run a session against a FakeCamera; return what reached the callbacks."""

    def run(camera, status="dormancy"):
        monkeypatch.setattr(ppcs, "ROOT_PORT", camera.server.getsockname()[1])
        monkeypatch.setattr(
            ppcs,
            "LAN_SEARCH_ADDRESS",
            NOBODY if camera.known_to_server else camera.sock.getsockname(),
        )
        monkeypatch.setattr(ppcs, "_PUNCH_PORT_RADIUS", 1)
        monkeypatch.setattr(p2p_streamer, "_PPCS_START_RETRY", 0.2)
        monkeypatch.setattr(
            p2p_streamer,
            "_resolve_signaling_candidates",
            lambda *args: pytest.fail("an older camera has no signaling"),
        )
        seen = SimpleNamespace(video=[], audio=[], frames=[], logins=0, wakes=[])

        def on_login():
            seen.logins += 1

        def on_frame(frame):
            seen.frames.append((frame.frame_type, frame.timestamp_ms, frame.stream_id))
            if frame.data == PFRAME and not camera.leaves:
                streamer.request_stop()

        streamer = P2PStreamer(
            SimpleNamespace(
                get_device_online_status=lambda serial: status,
                wake_device=lambda *args: seen.wakes.append(args),
            ),
            dict(DEVICE),
            video_id=1,
            on_video=seen.video.append,
            on_audio=seen.audio.append,
            on_login=on_login,
            on_frame=on_frame,
        )
        camera.start()
        seen.result = streamer.run_session()
        assert camera.left.wait(5), "the camera was not told that we left"
        return seen

    return run


@pytest.mark.parametrize("wants_http", [False, True])
@pytest.mark.parametrize("licence_id", [None, LICENCE_ID])
def test_live_view_despite_lost_repeated_and_reordered_packets(
    play, licence_id, wants_http, caplog
):
    caplog.set_level(logging.DEBUG, logger="cloudedge")
    camera = FakeCamera(licence_id, wants_http)

    seen = play(camera)

    assert seen.video == [IFRAME, PFRAME]
    assert seen.audio == [AUDIO]
    assert seen.frames == [(0xFC, 1674, 1), (0xFA, 1680, 1), (0xFD, 1724, 1)]
    assert seen.result == (2, len(IFRAME) + len(PFRAME))
    assert seen.logins == 1
    assert seen.wakes == [("ppsl0123456789", 7)]
    asked, *_, stopped = camera.commands
    assert asked == (VVP_CMD_START_LIVE, 1, licence_id is None)
    assert stopped == (VVP_CMD_STOP, 0, True)
    # The log tells how the camera answered, but nothing private.
    assert "HTTP/1.0 200 OK" in caplog.text or not wants_http
    assert "private" not in caplog.text and HOST_KEY[:16] not in caplog.text


def test_camera_found_on_the_local_network_ends_the_session(play):
    camera = FakeCamera(known_to_server=False, leaves=True)

    seen = play(camera, status="online")

    assert seen.video == [IFRAME, PFRAME]
    assert seen.wakes == []
    assert VVP_CMD_STOP not in [name for name, *_ in camera.commands]


def test_a_camera_that_is_not_found_ends_the_attempt(monkeypatch, caplog):
    monkeypatch.setattr(ppcs, "_resolve", lambda servers: [])
    monkeypatch.setattr(ppcs, "LAN_SEARCH_ADDRESS", NOBODY)
    monkeypatch.setattr(p2p_streamer, "_PPCS_CONNECT_TIMEOUT", 0.2)
    api = SimpleNamespace(
        get_device_online_status=lambda serial: "online", wake_device=None
    )

    assert P2PStreamer(api, dict(DEVICE)).run_session() == (0, 0)

    assert "the camera did not answer over PPCS (0 addresses tried)" in caplog.text


@pytest.mark.parametrize(
    "fields",
    [
        {"device_p2p": None},
        {"device_p2p": "other"},
        # Listed as PPCS, but identified like a camera with signaling.
        {"device_uuid": "0012345678901234"},
        {"p2p_init": None},
    ],
)
def test_all_other_cameras_keep_the_signaling_path(monkeypatch, fields):
    asked = []
    monkeypatch.setattr(
        p2p_streamer,
        "_resolve_signaling_candidates",
        lambda api, device: asked.append(device) or [],
    )
    monkeypatch.setattr(
        P2PStreamer, "_do_ppcs_stream", lambda *args: pytest.fail("not PPCS")
    )

    P2PStreamer(SimpleNamespace(), {**DEVICE, **fields}).run_session()

    assert len(asked) == 1
