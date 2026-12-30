#!/usr/bin/env python3
"""
Minimal TURN/STUN client for Meari camera relay connections.

Implements just enough of RFC 5766 (TURN) to:
  1. Allocate a relay address
  2. Create permissions for the camera peer
  3. Bind a channel for efficient data transfer
  4. Send/receive data through the relay
  5. Renew the allocation, permissions and channel bindings before they
     expire (RFC 8656 sections 9 and 12)

The Meari Coturn server uses:
  - Realm: "hangzhou"
  - Username: "{timestamp}:mearicloud"
  - Password: provided by signaling server
  - Transport: UDP on port 9100
"""

import binascii
import hashlib
import hmac
import logging
import os
import socket
import struct
import time
from collections import deque

_LOGGER = logging.getLogger(__name__)

# STUN message types
BINDING_REQUEST = 0x0001
BINDING_INDICATION = 0x0011
BINDING_RESPONSE = 0x0101
ALLOCATE_REQUEST = 0x0003
ALLOCATE_RESPONSE = 0x0103
ALLOCATE_ERROR = 0x0113
CREATE_PERM_REQUEST = 0x0008
CREATE_PERM_RESPONSE = 0x0108
CREATE_PERM_ERROR = 0x0118
CHANNEL_BIND_REQUEST = 0x0009
CHANNEL_BIND_RESPONSE = 0x0109
BINDING_ERROR = 0x0111
REFRESH_REQUEST = 0x0004
REFRESH_RESPONSE = 0x0104
SEND_INDICATION = 0x0016
DATA_INDICATION = 0x0017

# Magic cookie (RFC 5389)
MAGIC_COOKIE = 0x2112A442
MAGIC_BYTES = struct.pack(">I", MAGIC_COOKIE)

# STUN attribute types
ATTR_MAPPED_ADDRESS = 0x0001
ATTR_USERNAME = 0x0006
ATTR_MESSAGE_INTEGRITY = 0x0008
ATTR_ERROR_CODE = 0x0009
ATTR_CHANNEL_NUMBER = 0x000C
ATTR_LIFETIME = 0x000D
ATTR_XOR_PEER_ADDRESS = 0x0012
ATTR_DATA = 0x0013
ATTR_REALM = 0x0014
ATTR_NONCE = 0x0015
ATTR_XOR_RELAYED_ADDRESS = 0x0016
ATTR_REQUESTED_TRANSPORT = 0x0019
ATTR_XOR_MAPPED_ADDRESS = 0x0020
ATTR_PRIORITY = 0x0024
ATTR_USE_CANDIDATE = 0x0025
ATTR_SOFTWARE = 0x8022
ATTR_FINGERPRINT = 0x8028
ATTR_ICE_CONTROLLING = 0x802A

XTS_ICE_PRIORITY = 0xFFFFFF7E
XTS_ICE_SOFTWARE = b"xts-ice-1.0.0"

UDP_TRANSPORT_VALUE = 17  # UDP protocol number
FINGERPRINT_XOR = 0x5354554E  # "STUN" in ASCII

# Renewal lifetimes (RFC 8656).  Permissions expire after 300 s (§9),
# channel bindings after 600 s (§12), and allocations after the lifetime
# granted by the server.  Everything is renewed RENEWAL_MARGIN seconds
# before it would actually expire.
PERMISSION_LIFETIME = 300
CHANNEL_BIND_LIFETIME = 600
DEFAULT_ALLOCATION_LIFETIME = 600
RENEWAL_MARGIN = 30.0
_MAX_PENDING_RELAY_BYTES = 4 * 1024 * 1024
# Bounds the preserved datagrams by count too: empty datagrams never reach
# the byte cap.
_MAX_PENDING_RELAY_DATAGRAMS = 4096
_PEER_STUN_TIMEOUT = 5.0
# UDP can lose a request or its reply: repeat the request this often until the
# reply arrives. The same transaction ID tells the server that it is a repeat.
_STUN_RESEND_INTERVAL = 0.5


class TurnError(RuntimeError):
    """TURN protocol failure that requires building a new session."""


class TurnRenewalRefusedError(TurnError):
    """The server refused to renew an allocation, permission or binding.

    The streaming loops end a relayed session on it.  Sessions whose media
    is direct no longer renew TURN at all, so they never see this error.
    """


def _renewal_delay(lifetime):
    """Seconds after a grant when the object must be renewed."""
    return lifetime - min(RENEWAL_MARGIN, lifetime / 2)


def _error_code(resp):
    """Return (code, reason) parsed from a STUN error response."""
    err = resp.get("attrs", {}).get(ATTR_ERROR_CODE, b"")
    if len(err) >= 4:
        return err[2] * 100 + err[3], err[4:].decode("utf-8", errors="replace")
    return 0, ""


def _pad4(data):
    """Pad to 4-byte boundary."""
    r = len(data) % 4
    return data + b'\x00' * ((4 - r) % 4)


def _encode_attr(attr_type, value):
    """Encode a STUN attribute (type + length + value + padding)."""
    return struct.pack(">HH", attr_type, len(value)) + _pad4(value)


def _encode_xor_address(ip, port):
    """Encode XOR-PEER-ADDRESS / XOR-MAPPED-ADDRESS for IPv4."""
    xor_port = port ^ (MAGIC_COOKIE >> 16)
    ip_bytes = socket.inet_aton(ip)
    xor_ip = bytes(a ^ b for a, b in zip(ip_bytes, MAGIC_BYTES))
    return struct.pack(">BBH", 0, 1, xor_port) + xor_ip


def _decode_xor_address(data):
    """Decode an XOR address attribute."""
    if len(data) < 8:
        return None, None
    family = data[1]
    port = struct.unpack(">H", data[2:4])[0] ^ (MAGIC_COOKIE >> 16)
    if family == 1:  # IPv4
        ip_bytes = bytes(a ^ b for a, b in zip(data[4:8], MAGIC_BYTES))
        return socket.inet_ntoa(ip_bytes), port
    return None, port


def _build_stun(msg_type, attrs_bytes, txn_id=None):
    """Build a STUN message. Returns (message_bytes, txn_id)."""
    if txn_id is None:
        txn_id = os.urandom(12)
    header = struct.pack(">HHI", msg_type, len(attrs_bytes), MAGIC_COOKIE) + txn_id
    return header + attrs_bytes, txn_id


def _add_integrity(msg_type, attrs_bytes, txn_id, key):
    """Add MESSAGE-INTEGRITY to a STUN message."""
    # Compute length including the integrity attribute (4 header + 20 HMAC = 24)
    total_attr_len = len(attrs_bytes) + 24
    header = struct.pack(">HHI", msg_type, total_attr_len, MAGIC_COOKIE) + txn_id
    hmac_val = hmac.new(key, header + attrs_bytes, hashlib.sha1).digest()
    attrs_bytes += _encode_attr(ATTR_MESSAGE_INTEGRITY, hmac_val)
    return attrs_bytes


def _check_integrity(data, key):
    """True when ``data`` carries a MESSAGE-INTEGRITY valid for ``key``.

    The HMAC-SHA1 covers the message up to the attribute, with the header
    length counting through it (RFC 8489 §14.5).  ICE checks use the
    receiver's ice-pwd as key; every camera check in the app capture
    verifies this way.
    """
    if len(data) < 20:
        return False
    length = struct.unpack_from(">H", data, 2)[0]
    pos = 20
    while pos + 4 <= min(len(data), 20 + length):
        attr_type, attr_length = struct.unpack_from(">HH", data, pos)
        if attr_type == ATTR_MESSAGE_INTEGRITY:
            if attr_length != 20 or pos + 24 > len(data):
                return False
            header = data[:2] + struct.pack(">H", pos - 20 + 24) + data[4:20]
            expected = hmac.new(key, header + data[20:pos], hashlib.sha1).digest()
            return hmac.compare_digest(expected, data[pos + 4:pos + 24])
        pos += 4 + ((attr_length + 3) & ~3)
    return False


def _build_xts_ice_binding_request(
    local_ufrag, remote_ufrag, remote_pwd, txn_id=None
):
    """Build the proprietary ICE check emitted by the Android XTS client."""
    if txn_id is None:
        txn_id = os.urandom(12)

    # Attribute order and the duplicate USERNAME are intentional.  The camera
    # uses the XTS ICE dialect seen in the official Android application's
    # packet capture, rather than the usual libwebrtc connectivity check.
    attrs = _encode_attr(ATTR_PRIORITY, struct.pack(">I", XTS_ICE_PRIORITY))
    attrs += _encode_attr(ATTR_USE_CANDIDATE, b"")
    attrs += _encode_attr(ATTR_ICE_CONTROLLING, b"\x00" * 8)
    attrs += _encode_attr(ATTR_SOFTWARE, XTS_ICE_SOFTWARE)
    attrs += _encode_attr(ATTR_USERNAME, remote_ufrag.encode())
    attrs += _encode_attr(
        ATTR_USERNAME, f"{remote_ufrag}:{local_ufrag}".encode()
    )
    attrs = _add_integrity(
        BINDING_REQUEST, attrs, txn_id, remote_pwd.encode()
    )
    return _build_stun(BINDING_REQUEST, attrs, txn_id)[0]


def _add_fingerprint(msg_type, attrs_bytes, txn_id):
    """Add FINGERPRINT attribute to a STUN message.

    FINGERPRINT = CRC-32(message up to FINGERPRINT) XOR 0x5354554E.
    The message length in the header includes FINGERPRINT (8 bytes).
    """
    # Build message with length including FINGERPRINT (4 header + 4 CRC = 8)
    total_attr_len = len(attrs_bytes) + 8
    header = struct.pack(">HHI", msg_type, total_attr_len, MAGIC_COOKIE) + txn_id
    msg_so_far = header + attrs_bytes
    crc = binascii.crc32(msg_so_far) & 0xFFFFFFFF
    fp_value = crc ^ FINGERPRINT_XOR
    attrs_bytes += _encode_attr(ATTR_FINGERPRINT, struct.pack(">I", fp_value))
    return attrs_bytes


def _parse_stun(data):
    """Parse a STUN message into type, txn_id, and attributes dict."""
    if len(data) < 20:
        return None
    msg_type, msg_len, cookie = struct.unpack(">HHI", data[:8])
    # STUN magic cookie (RFC 5389) - must be present
    if cookie != MAGIC_COOKIE:
        return None
    txn_id = data[8:20]

    attrs = {}
    pos = 20
    while pos + 4 <= len(data) and pos < 20 + msg_len:
        attr_type, attr_len = struct.unpack(">HH", data[pos:pos + 4])
        attr_value = data[pos + 4:pos + 4 + attr_len]
        attrs[attr_type] = attr_value
        pos += 4 + ((attr_len + 3) & ~3)

    return {"type": msg_type, "txn_id": txn_id, "attrs": attrs}


def _open_udp_socket() -> socket.socket:
    """Bind a UDP socket before its port can be advertised."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.settimeout(5.0)
        sock.bind(("", 0))
    except OSError:
        sock.close()
        raise
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4 * 1024 * 1024)
    except OSError:
        pass
    return sock


class TurnClient:
    """Minimal TURN relay client."""

    def __init__(
        self,
        server_ip,
        server_port,
        username,
        password,
        realm="hangzhou",
        clock=time.monotonic,
    ):
        self.server_ip = server_ip
        self.server_port = server_port
        self.username = username
        self.password = password
        self.realm = realm
        self.sock = None
        self.peer_sock = None
        # Control transactions share the relay socket with media and ICE.
        # Preserve unrelated datagrams until the streaming owner reads them.
        self._pending_datagrams = deque()
        self._pending_datagram_bytes = 0
        # Datagrams from anyone but the TURN server, dropped by transactions.
        self.foreign_datagrams = 0
        self.nonce = None
        self.relay_ip = None
        self.relay_port = None
        self.mapped_ip = None
        self.mapped_port = None
        self.local_port = None
        self.peer_local_port = None
        self.peer_mapped_ip = None
        self.peer_mapped_port = None
        self._channel_counter = 0x4000
        self.channels = {}  # (ip, port) -> channel_number
        self.reverse_channels = {}  # channel_number -> (ip, port)
        # Separate renewal deadlines for the allocation, permissions and
        # channel bindings (RFC 8656 §9/§12), read from `clock` so long
        # sessions can be driven deterministically.
        self._clock = clock
        self._allocation_renew_at = None
        self._last_allocation_refresh = None
        self._permission_renew_at = {}  # peer_ip -> deadline
        self._binding_renew_at = {}  # (ip, port) -> deadline

    @property
    def _key(self):
        """TURN long-term credential HMAC key = MD5(user:realm:pass)."""
        return hashlib.md5(
            f"{self.username}:{self.realm}:{self.password}".encode()
        ).digest()

    def connect(self, *, peer_sock: socket.socket | None = None):
        """Open the TURN socket, taking ownership of any pre-bound media socket."""
        self.peer_sock = peer_sock
        self.sock = _open_udp_socket()
        self.local_port = self.sock.getsockname()[1]

        # The Android SDK never multiplexes TURN allocation and ICE/KCP on the
        # same local socket.  The second socket supplies the host/srflx SDP
        # candidates and remains the direct media path for the whole session.
        if self.peer_sock is None:
            self.peer_sock = _open_udp_socket()
        self.peer_local_port = self.peer_sock.getsockname()[1]

    def _send(self, data):
        self.sock.sendto(data, (self.server_ip, self.server_port))

    def _recv_datagram(self, timeout=5.0):
        self.sock.settimeout(timeout)
        return self.sock.recvfrom(65536)

    def drain_pending_datagrams(self, limit=2000):
        """Return relay datagrams preserved during control I/O, in wire order."""
        packets = []
        while self._pending_datagrams and len(packets) < limit:
            packet = self._pending_datagrams.popleft()
            self._pending_datagram_bytes -= len(packet[0])
            packets.append(packet)
        return packets

    def _preserve_datagram(self, data, addr):
        self._pending_datagrams.append((data, addr))
        self._pending_datagram_bytes += len(data)

    def _drop_foreign_datagram(self, addr):
        self.foreign_datagrams += 1
        if self.foreign_datagrams <= 32:
            _LOGGER.debug(
                "Dropped TURN-socket datagram from unexpected source %s:%s",
                addr[0],
                addr[1],
            )

    def drain_socket(self):
        """Drain any buffered packets from the socket (non-blocking)."""
        drained = 0
        self.sock.setblocking(False)
        try:
            for _ in range(200):
                try:
                    self.sock.recvfrom(65536)
                    drained += 1
                except (BlockingIOError, OSError):
                    break
        finally:
            self.sock.setblocking(True)
            self.sock.settimeout(5.0)
        if drained:
            _LOGGER.debug("Drained %d buffered TURN packets", drained)

    def _stun_request(self, msg_type, extra_attrs=b"", auth=True):
        """Run a STUN/TURN request, renewing a nonce the server rotated.

        RFC 8489 §9.2: a 438 (Stale Nonce) error, or a 401 that carries a
        NONCE, means the server no longer accepts our nonce (coturn rotates
        it every 600 s by default).  Adopt the new NONCE and REALM and repeat
        the request once, with a new transaction ID and MESSAGE-INTEGRITY.
        The caller sees the error only if the repeated request fails too.
        """
        resp = self._stun_transaction(msg_type, extra_attrs, auth)
        if auth and self.nonce and self._adopt_renewed_nonce(msg_type, resp):
            resp = self._stun_transaction(msg_type, extra_attrs, auth)
        return resp

    def _adopt_renewed_nonce(self, msg_type, resp):
        """Take the NONCE/REALM of a 438 or 401 error; True if renewed."""
        if not resp or resp["type"] != msg_type | 0x0110:
            return False
        code, _ = _error_code(resp)
        nonce = resp["attrs"].get(ATTR_NONCE)
        if code not in (401, 438) or not nonce:
            return False
        self.nonce = nonce
        realm = resp["attrs"].get(ATTR_REALM)
        if realm:
            self.realm = realm.rstrip(b"\x00").decode("utf-8", errors="replace")
        return True

    def _stun_transaction(self, msg_type, extra_attrs=b"", auth=True):
        """Build, send, and receive a STUN request with optional auth.

        Preserves unrelated media and ICE datagrams for the streaming owner.
        Matches responses by transaction ID and bounds the complete wait,
        including time spent receiving unrelated traffic.
        """
        attrs = extra_attrs
        if auth and self.nonce:
            attrs += _encode_attr(ATTR_USERNAME, self.username.encode())
            attrs += _encode_attr(ATTR_REALM, self.realm.encode())
            attrs += _encode_attr(ATTR_NONCE, self.nonce)

        txn_id = os.urandom(12)
        if auth and self.nonce:
            attrs = _add_integrity(msg_type, attrs, txn_id, self._key)

        msg, txn_id = _build_stun(msg_type, attrs, txn_id)
        self._send(msg)

        # Expected response type: success = msg_type | 0x0100, error = msg_type | 0x0110
        expected_success = msg_type | 0x0100
        expected_error = msg_type | 0x0110

        # Bound the entire transaction, including continuous media traffic.
        now = self._clock()
        deadline, resend_at = now + 3.0, now + _STUN_RESEND_INTERVAL
        while (now := self._clock()) < deadline:
            # Back off control I/O before it monopolizes the relay receive
            # buffer. Every datagram already consumed remains deliverable;
            # unread packets stay on the socket for the media owner.
            if (
                self._pending_datagram_bytes >= _MAX_PENDING_RELAY_BYTES
                or len(self._pending_datagrams) >= _MAX_PENDING_RELAY_DATAGRAMS
            ):
                return None
            if now >= resend_at:
                self._send(msg)
                resend_at = now + _STUN_RESEND_INTERVAL
            try:
                resp_data, addr = self._recv_datagram(
                    timeout=min(deadline, resend_at) - now
                )
            except socket.timeout:
                continue
            if (addr[0], addr[1]) != (self.server_ip, self.server_port):
                # Only the TURN server talks on this socket: neither a
                # response nor relayed media can come from anywhere else.
                self._drop_foreign_datagram(addr)
                continue
            parsed = _parse_stun(resp_data)
            if parsed is None:
                self._preserve_datagram(resp_data, addr)
                continue  # ChannelData belongs to the media receiver
            if parsed["type"] in (expected_success, expected_error):
                # Match by transaction ID to avoid consuming wrong responses
                if parsed["txn_id"] == txn_id:
                    return parsed
                # Wrong txn_id — stale/duplicate response, skip it
                continue
            # Also match binding request/response (different categories)
            if msg_type == BINDING_REQUEST and parsed["type"] in (
                    BINDING_RESPONSE, BINDING_ERROR):
                if parsed["txn_id"] == txn_id:
                    return parsed
                continue
            # ICE checks and Data Indications belong to the media receiver.
            self._preserve_datagram(resp_data, addr)
        return None

    def stun_binding(self):
        """STUN Binding request to discover public IP."""
        resp = self._stun_request(BINDING_REQUEST, auth=False)
        if resp and resp["type"] == BINDING_RESPONSE:
            if ATTR_XOR_MAPPED_ADDRESS in resp["attrs"]:
                self.mapped_ip, self.mapped_port = _decode_xor_address(
                    resp["attrs"][ATTR_XOR_MAPPED_ADDRESS])
            elif ATTR_MAPPED_ADDRESS in resp["attrs"]:
                data = resp["attrs"][ATTR_MAPPED_ADDRESS]
                self.mapped_port = struct.unpack(">H", data[2:4])[0]
                self.mapped_ip = socket.inet_ntoa(data[4:8])
            return True
        return False

    def peer_stun_binding(self):
        """Discover the public mapping of the dedicated ICE/media socket."""
        txn_id = os.urandom(12)
        request, _ = _build_stun(BINDING_REQUEST, b"", txn_id)
        server = (self.server_ip, self.server_port)
        self.peer_sock.sendto(request, server)

        now = self._clock()
        deadline, resend_at = now + _PEER_STUN_TIMEOUT, now + _STUN_RESEND_INTERVAL
        previous_timeout = self.peer_sock.gettimeout()
        skipped = 0
        first_source = None
        try:
            while (now := self._clock()) < deadline:
                if now >= resend_at:
                    self.peer_sock.sendto(request, server)
                    resend_at = now + _STUN_RESEND_INTERVAL
                self.peer_sock.settimeout(min(deadline, resend_at) - now)
                try:
                    raw, addr = self.peer_sock.recvfrom(65536)
                except socket.timeout:
                    continue
                if addr != server:
                    # A camera woken with this port can send here before the
                    # STUN response. No SDP offer is out yet: none of it is media.
                    skipped += 1
                    first_source = first_source or addr
                    continue
                response = _parse_stun(raw)
                if (
                    response
                    and response["type"] == BINDING_RESPONSE
                    and response["txn_id"] == txn_id
                ):
                    break
            else:
                return False
        finally:
            self.peer_sock.settimeout(previous_timeout)
            if skipped:
                _LOGGER.debug(
                    "Skipped %d datagrams on the media socket during STUN "
                    "discovery (first from %s:%s)",
                    skipped,
                    first_source[0],
                    first_source[1],
                )

        if ATTR_XOR_MAPPED_ADDRESS in response["attrs"]:
            self.peer_mapped_ip, self.peer_mapped_port = _decode_xor_address(
                response["attrs"][ATTR_XOR_MAPPED_ADDRESS]
            )
        elif ATTR_MAPPED_ADDRESS in response["attrs"]:
            data = response["attrs"][ATTR_MAPPED_ADDRESS]
            self.peer_mapped_port = struct.unpack(">H", data[2:4])[0]
            self.peer_mapped_ip = socket.inet_ntoa(data[4:8])
        return bool(self.peer_mapped_ip and self.peer_mapped_port)

    def allocate(self):
        """TURN Allocate - get a relay address.

        Does the two-step auth dance: first request gets 401 + nonce,
        second request includes credentials.
        """
        transport_attr = _encode_attr(
            ATTR_REQUESTED_TRANSPORT,
            struct.pack(">I", UDP_TRANSPORT_VALUE << 24),
        )

        # Step 1: unauthenticated request to get nonce
        resp = self._stun_request(ALLOCATE_REQUEST, transport_attr, auth=False)
        if resp and resp["type"] == ALLOCATE_ERROR:
            if ATTR_NONCE in resp["attrs"]:
                self.nonce = resp["attrs"][ATTR_NONCE]
            if ATTR_REALM in resp["attrs"]:
                self.realm = resp["attrs"][ATTR_REALM].rstrip(b'\x00').decode()

        if not self.nonce:
            raise RuntimeError("TURN server did not provide nonce")

        # Step 2: authenticated request
        resp = self._stun_request(ALLOCATE_REQUEST, transport_attr, auth=True)
        if resp and resp["type"] == ALLOCATE_RESPONSE:
            if ATTR_XOR_RELAYED_ADDRESS in resp["attrs"]:
                self.relay_ip, self.relay_port = _decode_xor_address(
                    resp["attrs"][ATTR_XOR_RELAYED_ADDRESS])
            if ATTR_XOR_MAPPED_ADDRESS in resp["attrs"]:
                self.mapped_ip, self.mapped_port = _decode_xor_address(
                    resp["attrs"][ATTR_XOR_MAPPED_ADDRESS])
            granted = DEFAULT_ALLOCATION_LIFETIME
            lifetime_attr = resp["attrs"].get(ATTR_LIFETIME)
            if lifetime_attr and len(lifetime_attr) >= 4:
                granted = struct.unpack(">I", lifetime_attr)[0]
            self._last_allocation_refresh = self._clock()
            self._allocation_renew_at = (
                self._clock() + _renewal_delay(granted)
            )
            return True
        elif resp:
            err = resp["attrs"].get(ATTR_ERROR_CODE, b"")
            if len(err) >= 4:
                code = err[2] * 100 + err[3]
                reason = err[4:].decode("utf-8", errors="replace")
                raise RuntimeError(f"TURN Allocate error {code}: {reason}")

        return False

    def create_permission(self, peer_ip, *, renewal=False):
        """Create (or renew) a permission for a peer IP (RFC 8656 §9).

        Returns True on success and False when the server cannot be reached.
        When `renewal` is true, a server refusal raises
        TurnRenewalRefusedError instead of returning False so the caller can
        tear down and rebuild the session.
        """
        addr_attr = _encode_attr(ATTR_XOR_PEER_ADDRESS,
                                 _encode_xor_address(peer_ip, 0))
        resp = self._stun_request(CREATE_PERM_REQUEST, addr_attr)
        if resp:
            if resp["type"] == CREATE_PERM_RESPONSE:
                self._permission_renew_at[peer_ip] = (
                    self._clock() + _renewal_delay(PERMISSION_LIFETIME)
                )
                return True
            code, reason = _error_code(resp)
            if renewal:
                raise TurnRenewalRefusedError(
                    f"CreatePermission renewal for {peer_ip} refused: "
                    f"{code} {reason}"
                )
            if code:
                _LOGGER.debug("TURN refused the permission for %s: %s", peer_ip, code)
            return False
        _LOGGER.debug("No TURN reply to the permission for %s", peer_ip)
        return False

    def refresh(self, lifetime=DEFAULT_ALLOCATION_LIFETIME):
        """Refresh the TURN allocation (RFC 8656 §7).

        Returns the granted lifetime in seconds, or None when the server
        could not be reached (the caller should retry).  Raises
        TurnRenewalRefusedError when the server actively refuses the
        refresh, so a dead allocation is observable instead of silently
        ignored.
        """
        attrs = _encode_attr(ATTR_LIFETIME, struct.pack(">I", lifetime))
        resp = self._stun_request(REFRESH_REQUEST, attrs)
        if resp and resp["type"] == REFRESH_RESPONSE:
            granted = lifetime
            lifetime_attr = resp["attrs"].get(ATTR_LIFETIME)
            if lifetime_attr and len(lifetime_attr) >= 4:
                granted = struct.unpack(">I", lifetime_attr)[0]
            self._last_allocation_refresh = self._clock()
            self._allocation_renew_at = (
                self._clock() + _renewal_delay(granted)
            )
            return granted
        if resp:
            code, reason = _error_code(resp)
            raise TurnRenewalRefusedError(
                f"TURN Refresh refused: {code} {reason}"
            )
        _LOGGER.debug("No TURN reply to the allocation refresh")
        return None

    def channel_bind(self, peer_ip, peer_port, *, renewal=False):
        """Bind (or renew) a channel for a peer address (RFC 8656 §12).

        Re-binding a peer that already holds a channel reuses that channel
        number: repeating the identical (channel, peer) pair refreshes the
        binding, while allocating a new number would orphan the old binding
        until it expires.

        When `renewal` is true, a server refusal raises
        TurnRenewalRefusedError instead of returning None.

        Retries if the first response is not a ChannelBind response
        (can happen when ICE checks arrive interleaved).
        """
        key = (peer_ip, peer_port)
        ch = self.channels.get(key)
        if ch is None:
            ch = self._channel_counter
            self._channel_counter += 1

        attrs = _encode_attr(ATTR_CHANNEL_NUMBER, struct.pack(">HH", ch, 0))
        attrs += _encode_attr(ATTR_XOR_PEER_ADDRESS,
                              _encode_xor_address(peer_ip, peer_port))

        for attempt in range(3):
            resp = self._stun_request(CHANNEL_BIND_REQUEST, attrs)
            if resp and resp["type"] == CHANNEL_BIND_RESPONSE:
                self.channels[key] = ch
                self.reverse_channels[ch] = key
                self._binding_renew_at[key] = (
                    self._clock() + _renewal_delay(CHANNEL_BIND_LIFETIME)
                )
                return ch
            if resp:
                rtype = resp["type"]
                if renewal and rtype == CHANNEL_BIND_REQUEST | 0x0110:
                    code, reason = _error_code(resp)
                    raise TurnRenewalRefusedError(
                        f"ChannelBind renewal for {peer_ip}:{peer_port} "
                        f"refused: {code} {reason}"
                    )
                # Check for error response
                err_attr = resp.get("attrs", {}).get(ATTR_ERROR_CODE, b"")
                if len(err_attr) >= 4:
                    err_code = err_attr[2] * 100 + err_attr[3]
                    err_reason = err_attr[4:].decode("utf-8", errors="replace")
                    _LOGGER.debug(
                        "TURN refused the channel for %s:%s: %s %s (type=0x%04X)",
                        peer_ip, peer_port, err_code, err_reason, rtype,
                    )
                elif rtype != CHANNEL_BIND_RESPONSE:
                    _LOGGER.debug(
                        "Unexpected TURN reply type=0x%04X to the channel for %s:%s "
                        "(attempt %d)", rtype, peer_ip, peer_port, attempt + 1,
                    )
                if rtype in (CHANNEL_BIND_RESPONSE, 0x0119):
                    break  # Real response (success or error), don't retry
            else:
                _LOGGER.debug(
                    "No TURN reply to the channel for %s:%s (attempt %d)",
                    peer_ip, peer_port, attempt + 1,
                )
        return None

    def renew_due(self, allocation_refresh_interval=60.0):
        """Renew everything whose expiry is due and report the next wait.

        Refreshes the allocation when it comes within RENEWAL_MARGIN of its
        granted lifetime or when `allocation_refresh_interval` seconds have
        passed since the last refresh (whichever comes first), permissions
        within RENEWAL_MARGIN of their 300 s expiry, and channel bindings
        within RENEWAL_MARGIN of their 600 s expiry — reusing the channel
        number already bound to each peer.

        Returns the number of seconds after which renew_due() should be
        called again (short when a request timed out and must be retried).
        Raises TurnRenewalRefusedError when the server refuses a renewal, so
        the caller can rebuild the session instead of ignoring it forever.

        The P2P streaming loops call this only while media is relayed: once
        the confirmed media path is direct they stop renewing (like the
        vendor app, which releases TURN then) and let the allocation expire,
        so a refusal ends relay sessions only.  Requests can block for up to
        3 s each; callers count the returned delay from when this returns.
        """
        now = self._clock()
        retry_soon = False

        if self.nonce and (
            (
                self._allocation_renew_at is not None
                and now >= self._allocation_renew_at
            )
            or (
                self._last_allocation_refresh is not None
                and now - self._last_allocation_refresh
                >= allocation_refresh_interval
            )
        ):
            if self.refresh() is None:
                retry_soon = True

        for peer_ip, renew_at in sorted(self._permission_renew_at.items()):
            if now >= renew_at and not self.create_permission(
                peer_ip, renewal=True
            ):
                retry_soon = True

        for (peer_ip, peer_port), renew_at in sorted(
            self._binding_renew_at.items()
        ):
            if now >= renew_at and self.channel_bind(
                peer_ip, peer_port, renewal=True
            ) is None:
                retry_soon = True

        if retry_soon:
            return 5.0
        return self.seconds_until_renewal(allocation_refresh_interval)

    def seconds_until_renewal(self, allocation_refresh_interval=60.0):
        """Seconds to wait before the next renew_due() call is necessary."""
        now = self._clock()
        waits = [allocation_refresh_interval]
        if self._allocation_renew_at is not None:
            waits.append(max(0.0, self._allocation_renew_at - now))
        if self._last_allocation_refresh is not None:
            waits.append(
                max(
                    0.0,
                    allocation_refresh_interval
                    - (now - self._last_allocation_refresh),
                )
            )
        waits.extend(
            max(0.0, renew_at - now)
            for renew_at in self._permission_renew_at.values()
        )
        waits.extend(
            max(0.0, renew_at - now)
            for renew_at in self._binding_renew_at.values()
        )
        return min(waits)

    def send_to_peer(self, peer_ip, peer_port, data):
        """Send data to a peer through the TURN relay."""
        key = (peer_ip, peer_port)
        if key in self.channels:
            # ChannelData: [channel:2][length:2][data][padding]
            ch = self.channels[key]
            frame = struct.pack(">HH", ch, len(data)) + data
            if len(frame) % 4:
                frame += b'\x00' * (4 - len(frame) % 4)
            self._send(frame)
        else:
            # Send Indication (no auth needed for indications)
            attrs = _encode_attr(ATTR_XOR_PEER_ADDRESS,
                                 _encode_xor_address(peer_ip, peer_port))
            attrs += _encode_attr(ATTR_DATA, data)
            msg, _ = _build_stun(SEND_INDICATION, attrs)
            self._send(msg)

    def recv_data(self, timeout=5.0):
        """Receive data from TURN relay.

        Returns (data_bytes, peer_ip, peer_port) or (None, None, None) on timeout.
        """
        if self._pending_datagrams:
            raw, addr = self._pending_datagrams.popleft()
            self._pending_datagram_bytes -= len(raw)
        else:
            try:
                raw, addr = self._recv_datagram(timeout)
            except socket.timeout:
                return None, None, None

        if len(raw) < 4:
            return raw, None, None

        # ChannelData: first 2 bits = 01 (channel numbers 0x4000-0x7FFF)
        if (raw[0] & 0xC0) == 0x40:
            ch, length = struct.unpack(">HH", raw[:4])
            peer = self.reverse_channels.get(ch)
            peer_ip = peer[0] if peer else None
            peer_port = peer[1] if peer else None
            return raw[4:4 + length], peer_ip, peer_port

        # STUN Data Indication
        msg = _parse_stun(raw)
        if msg and msg["type"] == DATA_INDICATION:
            data = msg["attrs"].get(ATTR_DATA, b"")
            peer_ip, peer_port = None, None
            if ATTR_XOR_PEER_ADDRESS in msg["attrs"]:
                peer_ip, peer_port = _decode_xor_address(
                    msg["attrs"][ATTR_XOR_PEER_ADDRESS])
            return data, peer_ip, peer_port

        # STUN response (e.g., binding response for ICE)
        if msg:
            return raw, None, None

        return raw, None, None

    def send_ice_binding(self, peer_ip, peer_port, local_ufrag, remote_ufrag,
                         remote_pwd, use_candidate=True):
        """Send ICE STUN Binding request through TURN relay.

        This is used for ICE connectivity checks. The binding request is
        sent as TURN data to the peer's address.
        """
        msg = _build_xts_ice_binding_request(
            local_ufrag, remote_ufrag, remote_pwd
        )

        # Send through TURN relay
        self.send_to_peer(peer_ip, peer_port, msg)

    def close(self):
        self._pending_datagrams.clear()
        self._pending_datagram_bytes = 0
        if self.sock:
            try:
                self.sock.close()
            except Exception:
                pass
            self.sock = None
        if self.peer_sock:
            try:
                self.peer_sock.close()
            except Exception:
                pass
            self.peer_sock = None
