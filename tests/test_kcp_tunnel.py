import struct

from cloudedge.p2p.kcp_tunnel import (
    IVA_FRAME_SIZE,
    KCP_CMD_ACK,
    KCP_CMD_PUSH,
    KCP_HEADER_SIZE,
    KCP_WND,
    KcpTunnel,
    build_iva_handshake,
    build_iva_data_frame,
    build_kcp_segment,
    parse_iva_frame,
    parse_kcp_segment,
    parse_kcp_segments,
)


def test_iva_handshake_matches_android_xts_capture():
    frame = build_iva_handshake(0x070E8A6E, 0x06E9AFF6)

    assert frame == bytes.fromhex(
        "ff0100006e8a0e07f6afe9060003127000000000"
    )


def test_parse_kcp_segments_reads_compound_udp_datagram():
    first = build_kcp_segment(KCP_CMD_PUSH, sn=10, data=b"first")
    second = build_kcp_segment(KCP_CMD_ACK, sn=7)

    segments = parse_kcp_segments(first + second)

    assert [segment["cmd"] for segment in segments] == [KCP_CMD_PUSH, KCP_CMD_ACK]
    assert segments[0]["data"] == b"first"
    assert segments[1]["sn"] == 7
    assert parse_kcp_segment(first + second) == segments[0]


def test_parse_kcp_segments_rejects_truncated_payload():
    packet = bytearray(build_kcp_segment(KCP_CMD_PUSH, sn=1, data=b"short"))
    struct.pack_into("<I", packet, 0x14, 100)

    assert parse_kcp_segments(bytes(packet)) is None
    assert parse_kcp_segment(bytes(packet)) is None


def test_parse_kcp_segments_rejects_truncated_compound_header():
    valid = build_kcp_segment(KCP_CMD_ACK, sn=1)

    assert len(valid) == KCP_HEADER_SIZE
    assert parse_kcp_segments(valid + b"\x0c\x00") is None


def test_parse_iva_frame_rejects_truncated_declared_payload():
    frame = bytearray(build_iva_data_frame(b"ok", 1, 2))
    struct.pack_into("<I", frame, 0x10, 100)

    assert len(frame) == IVA_FRAME_SIZE + 2
    assert parse_iva_frame(bytes(frame)) is None


def test_process_input_delivers_all_pushes_in_compound_datagram():
    tunnel = KcpTunnel(lambda data: None)
    packet = b"".join(
        (
            build_kcp_segment(KCP_CMD_PUSH, sn=0, frg=0, data=b"first"),
            build_kcp_segment(KCP_CMD_PUSH, sn=1, frg=0, data=b"second"),
        )
    )

    assert tunnel.process_input(packet) == ("data", b"first")
    assert tunnel.poll_data() == b"second"
    assert tunnel.poll_data() is None
    assert tunnel.pending_acks == [(0, 0), (1, 0)]


def test_process_input_handles_all_acks_in_compound_datagram():
    tunnel = KcpTunnel(lambda data: None)
    tunnel.sent_segments = {3: (b"one", 0), 4: (b"two", 0)}
    packet = b"".join(
        (
            build_kcp_segment(KCP_CMD_ACK, sn=3),
            build_kcp_segment(KCP_CMD_ACK, sn=4),
        )
    )

    assert tunnel.process_input(packet) == ("ack", 3)
    assert tunnel.acked_sns == {3, 4}
    assert tunnel.sent_segments == {}


def test_process_input_rejects_entire_malformed_compound_datagram():
    tunnel = KcpTunnel(lambda data: None)
    valid = build_kcp_segment(KCP_CMD_PUSH, sn=0, data=b"must-not-arrive")
    truncated = bytearray(build_kcp_segment(KCP_CMD_PUSH, sn=1, data=b"bad"))
    struct.pack_into("<I", truncated, 0x14, 50)

    expected_sequence_before = tunnel.next_recv_sn
    assert tunnel.process_input(valid + bytes(truncated)) is None
    assert tunnel.next_recv_sn == expected_sequence_before
    assert tunnel.recv_buf == {}
    assert tunnel.pending_acks == []


def test_gap_skip_discards_damaged_fragmented_message():
    tunnel = KcpTunnel(lambda data: None)

    assert tunnel.process_input(
        build_kcp_segment(KCP_CMD_PUSH, sn=0, frg=1, data=b"before-gap")
    )[0] == "fragment"
    assert tunnel.process_input(
        build_kcp_segment(KCP_CMD_PUSH, sn=2, frg=0, data=b"truncated-tail")
    )[0] == "fragment"

    assert tunnel.skip_gap() is True
    assert tunnel.poll_data() is None
    assert tunnel.recv_frag_buf == []

    assert tunnel.process_input(
        build_kcp_segment(KCP_CMD_PUSH, sn=3, frg=0, data=b"clean-message")
    ) == ("data", b"clean-message")


def _pack_kcp_push(sn, data):
    """Hand-pack one single-fragment KCP PUSH segment (24-byte header).

    Built from the documented wire format instead of the library's own
    encoder so the input frames are independent of the code under test.
    """
    return struct.pack(
        "<IBBHIIII",
        0x0C,  # conv
        81,    # cmd PUSH
        0,     # frg: last/only fragment
        32,    # wnd
        0,     # ts
        sn,
        0,     # una
        len(data),
    ) + data


def test_delivery_order_gap_then_compound_datagram():
    tunnel = KcpTunnel(lambda data: None)
    delivered = []

    def receive(datagram):
        # Consumer contract: the process_input() return value is handled
        # first, then the queue is drained via poll_data().
        result = tunnel.process_input(datagram)
        if result and result[0] == "data":
            delivered.append(result[1])
        while True:
            message = tunnel.poll_data()
            if message is None:
                break
            delivered.append(message)

    receive(_pack_kcp_push(0, b"initial"))
    # Out-of-order segment buffered behind the gap at sn1/sn2.
    receive(_pack_kcp_push(3, b"C"))
    # One datagram carrying both gap-filling segments: sn1 completes A
    # immediately, sn2 completes B and releases the buffered C.
    receive(_pack_kcp_push(1, b"A") + _pack_kcp_push(2, b"B"))

    assert delivered == [b"initial", b"A", b"B", b"C"]


def test_advertised_window_matches_android_client_capture():
    segment = parse_kcp_segment(build_kcp_segment(KCP_CMD_ACK, sn=1))

    assert KCP_WND == 1024
    assert segment["wnd"] == 1024


def test_first_fragmented_message_survives_reverse_datagram_order():
    tunnel = KcpTunnel(lambda data: None)
    pieces = [b"first-", b"middle-", b"last"]
    packets = [struct.pack("<IBBHIIII", 12, 81, 2 - sn, 1024, 0, sn, 0, len(data)) + data
               for sn, data in enumerate(pieces)]
    delivered = []
    for packet in reversed(packets):
        result = tunnel.process_input(packet)
        if result and result[0] == "data":
            delivered.append(result[1])
        while (message := tunnel.poll_data()) is not None:
            delivered.append(message)
    assert delivered == [b"first-middle-last"]


def test_abandoned_fragmented_message_is_not_spliced_into_the_next_one():
    # A camera can abandon a fragmented message it is still sending: the
    # remaining fragments (frg=0 included) never get a sequence number, so
    # sn stays contiguous while frg stops counting down (C110).
    tunnel = KcpTunnel(lambda data: None)
    fragments = [
        (2, b"abandoned-"), (1, b"frame-"),  # of three: frg=0 never comes
        (1, b"next-"), (0, b"frame"),        # a complete message of two
        (0, b"single"),
    ]
    delivered = []
    for sn, (frg, data) in enumerate(fragments):
        packet = struct.pack("<IBBHIIII", 12, 81, frg, 1024, 0, sn, 0, len(data)) + data
        result = tunnel.process_input(packet)
        if result and result[0] == "data":
            delivered.append(result[1])
        while (message := tunnel.poll_data()) is not None:
            delivered.append(message)
    assert delivered == [b"next-frame", b"single"]


def test_gap_age_counts_from_when_the_same_segment_went_missing():
    tunnel = KcpTunnel(lambda data: None)
    tunnel.process_input(_pack_kcp_push(0, b"a"))
    assert tunnel.gap_age(10.0) == 0.0

    tunnel.process_input(_pack_kcp_push(2, b"c"))
    assert tunnel.gap_age(11.0) == 0.0
    assert tunnel.gap_age(14.5) == 3.5

    tunnel.process_input(_pack_kcp_push(1, b"b"))
    assert tunnel.gap_age(15.0) == 0.0


def test_skipping_an_old_gap_preserves_the_next_gap_for_retransmission():
    tunnel = KcpTunnel(lambda data: None)
    tunnel.process_input(_pack_kcp_push(0, b"start"))
    tunnel.process_input(_pack_kcp_push(2, b"damaged tail"))
    assert tunnel.gap_age(10.0) == 0.0

    # A second gap opens just as the first one expires.
    tunnel.process_input(_pack_kcp_push(4, b"next"))
    assert tunnel.gap_age(15.1) > 5
    assert tunnel.skip_gap()
    assert tunnel.gap_age(15.1) == 0.0
    assert tunnel.poll_data() is None

    reply = _pack_kcp_push(3, b"command reply")
    assert tunnel.process_input(reply) == ("data", b"command reply")
    assert tunnel.poll_data() == b"next"
