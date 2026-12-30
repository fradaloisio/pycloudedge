"""CloudEdge MQTT event listener.

Subscribes to the Meari/CloudEdge MQTT broker and dispatches push events
(motion detection, camera wake, tamper, etc.) in real-time.

Requires ``paho-mqtt`` (optional dependency)::

    pip install paho-mqtt

Usage::

    from cloudedge import CloudEdgeClient
    from cloudedge.mqtt import CloudEdgeMqttListener

    client = CloudEdgeClient(...)
    client.authenticate()

    def on_event(device_id, event_name, event_type, is_motion):
        print(f"{device_id}: {event_name}  motion={is_motion}")

    listener = CloudEdgeMqttListener(client, on_event=on_event)
    listener.start()       # non-blocking (background thread)
    ...
    listener.stop()
"""

from __future__ import annotations

import inspect
import json
import logging
import ssl
from typing import Any, Callable, Dict, Optional

from .utils import _payload_shape

_LOGGER = logging.getLogger(__name__)

ALARM_TYPE_NAMES: Dict[int, str] = {
    1: "PIR",
    2: "Motion",
    3: "Visitor",
    6: "Noise",
    7: "Baby cry",
    8: "Face",
    9: "Call",
    10: "Tamper",
    11: "Human body",
    12: "Face detected",
    14: "Dog bark",
    17: "Cat",
    18: "Pet",
    19: "Package",
    20: "Person",
    21: "SD card removed",
    39: "Fire",
    41: "Cat meow",
}

MOTION_ALARM_TYPES: frozenset[int] = frozenset({1, 2, 11, 20})

# The number in ``msgid`` tells what a message is about. An alarm also carries
# its type; a pressed doorbell button has only one of these numbers.
DOORBELL_MESSAGE_IDS: frozenset[str] = frozenset({"111", "134", "201"})
DOORBELL_EVENT = "Doorbell"
# Another client logged in with the same account, which ends this session.
LOGIN_ELSEWHERE_MESSAGE_ID = "104"
LOGIN_ELSEWHERE_EVENT = "Login elsewhere"

OnEventCallback = Callable[[str, str, int, bool], None]
"""Signature: (device_id, event_name, event_type_int, is_motion) -> None"""

OnEventCallbackEx = Callable[[str, str, int, bool, dict], None]
"""Extended signature: (device_id, event_name, event_type_int, is_motion, extra) -> None

``extra`` contains optional fields from the payload such as
``url``, ``alert``, ``deviceName``, ``licenseID``, ``msgDate``, ``msgid``.
A pressed doorbell button arrives with the event name :data:`DOORBELL_EVENT`,
a login of the same account elsewhere with :data:`LOGIN_ELSEWHERE_EVENT` and an
empty ``device_id``.
"""


class CloudEdgeMqttListener:
    """Subscribe to the CloudEdge/Meari MQTT broker for push events.

    Args:
        client: An authenticated :class:`~cloudedge.client.CloudEdgeClient`.
        on_event: Callback invoked for **every** event.
        on_motion: Callback invoked only for motion-related events.
        on_connect: Called when the MQTT connection is established.
        on_disconnect: Called when the MQTT connection drops.
        verify_tls: Verify the broker's TLS certificate (default ``True``).
            Only set ``False`` if your regional broker presents an
            unverifiable certificate — this exposes the connection to MITM.
    """

    def __init__(
        self,
        client: Any,
        *,
        on_event: Optional[OnEventCallback] = None,
        on_motion: Optional[OnEventCallback] = None,
        on_connect: Optional[Callable[[], None]] = None,
        on_disconnect: Optional[Callable[[], None]] = None,
        verify_tls: bool = True,
    ) -> None:
        mqtt_cfg = client.get_mqtt_config()
        if not mqtt_cfg:
            raise RuntimeError(
                "MQTT config not available — call client.authenticate() first"
            )

        self._host = mqtt_cfg["mqtt_host"]
        self._port = mqtt_cfg["mqtt_port"]
        self._username = mqtt_cfg["mqtt_access_id"]
        self._password = mqtt_cfg["mqtt_signature"]
        self._user_id = str(mqtt_cfg["user_id"])
        self._topic = (
            f"$bsssvr/iot/{self._user_id}/{self._user_id}/event/update/accepted"
        )

        self.on_event = on_event
        self.on_motion = on_motion
        self._on_connect_cb = on_connect
        self._on_disconnect_cb = on_disconnect

        self._client: Any = None
        self._connected = False
        self._verify_tls = verify_tls
        self._ce_client = client
        self._stopping = False

    def _renew_credentials(self, paho_client: Any) -> None:
        """Before paho reconnects, pick up credentials renewed by the client.

        Platform credentials expire and are replaced by the CloudEdge client
        (401 renewal, refresh_mqtt_config). paho reconnects with whatever was
        last passed to username_pw_set, so stale ones would be refused forever.
        Runs in the paho thread while disconnected; refresh_mqtt_config only
        performs I/O (throttled) when the cached config is unusable. Skipped
        once :meth:`stop` began: a deliberate disconnect needs no renewal.
        Never call :meth:`stop` while holding the CloudEdge client's lock.
        """
        if self._stopping:
            return
        try:
            refresh = getattr(self._ce_client, "refresh_mqtt_config", None)
            cfg = refresh() if callable(refresh) else self._ce_client.get_mqtt_config()
        except Exception as exc:
            _LOGGER.debug("MQTT credential renewal failed: %s", exc)
            return
        if not cfg:
            return
        creds = (cfg.get("mqtt_access_id"), cfg.get("mqtt_signature"))
        if all(creds) and creds != (self._username, self._password):
            self._username, self._password = creds
            paho_client.username_pw_set(*creds)
            _LOGGER.info("MQTT credentials renewed; next reconnect uses them")

    @property
    def connected(self) -> bool:
        """``True`` if the MQTT connection is active."""
        return self._connected

    @property
    def topic(self) -> str:
        """The MQTT topic being subscribed to."""
        return self._topic

    def start(self) -> bool:
        """Start the MQTT background loop (non-blocking).

        Calling it on a listener that is already started restarts it: the
        previous client is stopped first, as :meth:`stop` does (waiting for
        its network thread to end), so a listener never keeps more than one
        connection open under its client id.

        Returns ``True`` if the connection was initiated successfully.
        Raises ``ImportError`` if ``paho-mqtt`` is not installed.
        """
        try:
            import paho.mqtt.client as mqtt
        except ImportError:
            raise ImportError(
                "paho-mqtt is required for MQTT support: pip install paho-mqtt"
            )
        # A second client with the same client id takes the broker session
        # over from the first, whose loop reconnects and takes it back; and
        # stop() could only ever reach the newer one.
        self.stop()
        self._stopping = False

        def _on_connect(client, userdata, flags, rc, *args):
            # paho-mqtt v2 passes rc as ReasonCode object, not int
            rc_ok = (rc == 0) if isinstance(rc, int) else rc.is_failure is False
            if rc_ok:
                self._connected = True
                client.subscribe(self._topic, qos=2)
                _LOGGER.info("MQTT connected — topic: %s", self._topic)
                self._call_host(self._on_connect_cb, "on_connect")
            else:
                _LOGGER.warning("MQTT connect failed: rc=%s", rc)

        def _on_disconnect(client, userdata, *args):
            # paho v2: (flags, reason_code, properties); v1: (rc,)
            self._connected = False
            reason = args[1] if len(args) >= 2 else (args[0] if args else None)
            from_server = (
                getattr(args[0], "is_disconnect_packet_from_server", None)
                if args
                else None
            )
            _LOGGER.info(
                "MQTT disconnected: reason=%s from_server_packet=%s",
                reason,
                from_server,
            )
            self._renew_credentials(client)
            self._call_host(self._on_disconnect_cb, "on_disconnect")

        def _on_message(client, userdata, msg):
            try:
                self._dispatch(msg.payload)
            except Exception as exc:
                _LOGGER.debug("MQTT message parse error: %s", exc)

        try:
            client = mqtt.Client(
                callback_api_version=mqtt.CallbackAPIVersion.VERSION2,
                client_id=self._user_id,
                clean_session=True,
                protocol=mqtt.MQTTv311,
            )
        except (AttributeError, TypeError):
            client = mqtt.Client(
                client_id=self._user_id,
                clean_session=True,
                protocol=mqtt.MQTTv311,
            )

        client.username_pw_set(self._username, self._password)

        client.tls_set_context(self._build_ssl_context())

        client.on_connect = _on_connect
        client.on_disconnect = _on_disconnect
        client.on_message = _on_message
        # The EU broker ends every connection ~300 s after CONNECT; reconnect
        # quickly so the push-event gap stays ~1 s instead of ~3 s.
        client.reconnect_delay_set(min_delay=1, max_delay=60)
        client.enable_logger(logging.getLogger(f"{__name__}.paho"))

        self._client = client

        try:
            # The app pings after 120 s; a 300 s keepalive never sends a
            # PINGREQ before the broker's ~300 s cutoff.
            client.connect_async(self._host, self._port, keepalive=60)
            client.loop_start()
            return True
        except Exception as exc:
            _LOGGER.error("MQTT connection failed: %s", exc)
            self._connected = False
            return False

    def _build_ssl_context(self) -> ssl.SSLContext:
        """Return the TLS context for the broker connection.

        Certificate verification is ON by default: the broker credentials
        travel over this connection and unverified TLS allows MITM. If a
        regional broker really presents an unverifiable certificate,
        construct the listener with ``verify_tls=False`` (a warning is
        logged); there is no silent automatic downgrade.
        """
        ctx = ssl.create_default_context()
        if not self._verify_tls:
            _LOGGER.warning(
                "MQTT TLS certificate verification DISABLED for %s:%s — "
                "connection is exposed to man-in-the-middle attacks",
                self._host, self._port,
            )
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def stop(self) -> None:
        """Stop the MQTT background loop and disconnect."""
        if self._client:
            self._stopping = True
            try:
                self._client.loop_stop()
                self._client.disconnect()
            except Exception:
                pass
            self._client = None
            self._connected = False

    def _dispatch(self, payload: bytes) -> None:
        """Parse an MQTT payload and invoke callbacks."""
        try:
            data: dict = json.loads(payload.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return

        # Structure only: alarm pushes carry signed snapshot URLs, which are
        # bearer links. The decoded event, device and bool(url) follow below.
        _LOGGER.debug("MQTT payload shape: %s", str(_payload_shape(data))[:2000])

        original = data

        # Unwrap nested envelope — walk into nested dicts looking for the event
        # Real payload: { "event": "alarm", "params": { "result": { "evt": "1", "deviceID": "...", ... } } }
        # Doorbell call: { "msgid": 111, "t": ..., "data": { "deviceID": "...", ... } }, also inside "msg"
        message_id = data.get("msgid")
        for key in (
            "msg", "params", "result", "data", "state", "reported", "msg",
            "alarm", "alarmInfo",
        ):
            if key in data and isinstance(data[key], dict):
                data = data[key]
                message_id = data.get("msgid", message_id)

        evt_raw = (
            data.get("evt")
            or data.get("eventType")
            or data.get("alarmType")
            or data.get("type")
            or ""
        )
        device_id = str(
            data.get("deviceID")
            or data.get("deviceId")
            or data.get("devID")
            or data.get("did")
            or original.get("state", {}).get("reported", {}).get("deviceID", "")
            or ""
        )

        try:
            evt_int = int(evt_raw)
        except (ValueError, TypeError):
            evt_int = -1

        evt_name = ALARM_TYPE_NAMES.get(evt_int, f"type={evt_raw}")
        is_motion = evt_int in MOTION_ALARM_TYPES
        if str(message_id) in DOORBELL_MESSAGE_IDS:
            evt_name, is_motion = DOORBELL_EVENT, False
        elif str(message_id) == LOGIN_ELSEWHERE_MESSAGE_ID:
            evt_name = LOGIN_ELSEWHERE_EVENT

        extra: dict = {}
        if message_id is not None:
            extra["msgid"] = str(message_id)
        for field in ("url", "alert", "deviceName", "licenseID", "msgDate", "title"):
            val = data.get(field)
            if val:
                extra[field] = str(val)

        _LOGGER.debug(
            "MQTT event: %s  msgid=%s  device=%s  motion=%s  url=%s",
            evt_name, message_id, device_id, is_motion, bool(extra.get("url")),
        )

        args = (device_id, evt_name, evt_int, is_motion, extra)
        if self.on_event:
            self._call_event_callback(self.on_event, args, "on_event")

        if is_motion and self.on_motion:
            self._call_event_callback(self.on_motion, args, "on_motion")

    @staticmethod
    def _call_event_callback(
        callback: Callable[..., Any], args: tuple, name: str
    ) -> None:
        """Call an event callback exactly once, in the form it takes.

        ``extra`` is passed only if the callback's signature accepts a fifth
        argument. The form is read from the signature instead of retrying
        with four arguments on ``TypeError``: a ``TypeError`` raised inside
        the callback would then process the event twice.
        """
        try:
            inspect.signature(callback).bind(*args)
        except TypeError:
            args = args[:4]  # legacy four-argument callback
        except Exception:
            # No readable signature (some builtins; from Python 3.14 an
            # annotation naming an undefined type): assume the extended form.
            pass
        try:
            callback(*args)
        except Exception as exc:
            _LOGGER.debug("%s callback error: %s", name, exc)

    @staticmethod
    def _call_host(callback: Optional[Callable[[], None]], name: str) -> None:
        """Run the host's on_connect/on_disconnect callback, if any.

        It runs in paho's network thread, and paho 2.x re-raises there what
        a callback raises: the thread would end, and with it every later
        event and reconnect, while ``connected`` kept its last value.
        """
        if not callback:
            return
        try:
            callback()
        except Exception as exc:
            _LOGGER.warning("MQTT %s callback error: %s", name, exc)
