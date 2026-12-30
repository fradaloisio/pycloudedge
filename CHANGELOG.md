# Changelog

## Unreleased

- Recognise a pressed doorbell button. `CloudEdgeMqttListener` reports it with the event name `Doorbell` (`cloudedge.mqtt.DOORBELL_EVENT`), and every event has the number of its message in `extra["msgid"]`. The numbers come from the official app; nobody has tried them on a real doorbell yet.
- Tell when the account logs in elsewhere, for example in the phone app, which ends the library's session. The event name is `Login elsewhere` (`cloudedge.mqtt.LOGIN_ELSEWHERE_EVENT`), without a device.
- Start live view more reliably. When a request to the relay server or its answer gets lost, the library asks again after half a second. A single lost packet used to end the attempt.
- Give parameters 197 and 122 the names of the official app: `RGB_LIGHT_SWITCH` and `ONVIF_PASSWORD`. The earlier names `ABNORMAL_NOISE_DETECTION` and `ONVIF_PORT` still work.
- Hide keys and passwords in `cloudedge info` and in the debug log. `SECRET_PARAMETER_CODES` lists the parameters that hold them.
- Devices have their firmware in `firmware_code`, also when the cloud sends no configuration.
- Write relay messages to the debug log instead of the console.

## 0.6.1

### Faster live view

- Live view of newer cameras starts 2 seconds sooner: the library no longer waits for connection details that no camera sends.
- A camera that falls asleep while the connection starts holds it for 2 seconds instead of 10.

### Older cameras (experimental)

- Speak both protocols of older (PPCS) cameras, as the official app does. With the newer one, a camera wants its serial number in the signature of every request and puts a longer header before each frame. 0.6.0 knew only the older one, so these cameras accepted the connection and then sent nothing.
- Read the capabilities of older cameras that send them as invalid JSON. They tell which protocol and which streams a camera has.
- Ask an older camera that lists no streams for the sub stream first, like the app.
- No longer try other requests when a camera stays silent. One of them carried the camera's host key.

There is still no such camera at hand: this part is tested against a simulated one.

## 0.6.0

### Live video from older cameras (experimental)

- Connect to older cameras over PPCS, the connection they were built for. The cloud lists them with `deviceP2P: "ppcs"`; many are battery cameras and doorbells of 2020 and 2021, and they do not answer the signaling of newer cameras. `create_streamer()` picks the connection by itself and `uses_ppcs(device)` tells which cameras take the new one.
- Live view only, on a direct connection: no SD card playback and no relay. See the [notes in the README](https://github.com/fradaloisio/pycloudedge#older-cameras-experimental).
- Developed without such a camera at hand and tested against a simulated one. Reports are welcome in [cloudedge-ha #27](https://github.com/fradaloisio/cloudedge-ha/issues/27).

The connection is adapted from [Ha-CloudEdge-Meari](https://github.com/ajeanney/Ha-CloudEdge-Meari) by Anthony Jeanney (MIT license).

All other cameras keep their connection. Python 3.10 or newer is required.

## 0.5.0

### Direct device actions

Thanks to @bedmndsn for implementing direct device actions in [#24](https://github.com/fradaloisio/pycloudedge/pull/24) and testing treat dispensing on a pet camera.

- Add direct 800-series device actions. `send_device_action()` omits
  `target=server`, matching the official app, so action codes reach the
  device instead of only updating server-side configuration.
- Add `trigger_pet_feed()` for thrower-style pet cameras (`PET_FEED`, 845)
  and `dispense_pet_food()` for portion feeders (`PET_FEED_2`, 850).
- Accept `START_PTZ_2` and `STOP_PTZ_2` as aliases for codes 841 and 842.
  Keep the original table names to preserve Home Assistant sensor IDs.
- Skip redirects and automatic retries for direct actions. The experimental
  850 command sends an integer portion count and is unverified on hardware.
- Replace captured device and network values in streaming tests with sample data.

Existing configuration writes and live streams keep their current behavior. Python 3.10 or newer is required.

## 0.4.0

### SD card playback and video passwords

Thanks to [@jojeji](https://github.com/jojeji) for implementing SD card access in [#21](https://github.com/fradaloisio/pycloudedge/pull/21) and video password support in [#22](https://github.com/fradaloisio/pycloudedge/pull/22).

- List recording days and clips, play from a camera-local timestamp, seek and return to live view in the same P2P session. SD card support is experimental and may vary by firmware.
- Use `on_frame` to receive timestamps and stream IDs. SD playback frames stay separate from the live `on_video` and `on_audio` callbacks.
- Pass `video_password` to `create_streamer()` only for cameras that require a separate video password.
- Queue VVP commands from another thread and receive unmatched messages through `on_vvp_message`.
- Improve recovery from missing KCP segments and playback timeouts. Resuming live view after a long pause no longer sends duplicate start commands.

**Upgrading from 0.3.0** — Existing live viewers need no configuration changes. SD queries and playback require explicit calls. Python 3.10 or newer is required.

**Security** — SD listing requests carry the full camera host key and any configured video password in an unencrypted HTTP Basic header. A TURN relay can read this header even when `remote=False`. Use these queries only on trusted paths. See the [usage example and security notes](https://github.com/fradaloisio/pycloudedge/blob/v0.4.0/README.md#live-view-and-optional-sd-card-playback).

## 0.3.0

- Add the Cococam account preset from [PR #6](https://github.com/fradaloisio/pycloudedge/pull/6) including its P2P registration version.
- Support per-account Meari app settings for login, platform configuration,
  wake and P2P registration. Existing CloudEdge sessions keep their defaults.
- Use the bound LAN media port during signaling wake and sign the REST wake.
- After an initial status timeout (0xC7), check OpenAPI and skip the second
  signaling wait when a sleeping device comes online. Keep authentication
  failures distinct from timeouts.
- Handle plain JPEGs and encrypted alarm photos in thumbnail paths or query fields.

Requires Python 3.10 or newer. Cococam support is experimental.

## 0.2.0

- The `homes` and `list` CLI commands now retry once with a fresh login when the API rejects the cached session with code 1023.
- An HTTP 401 during login now raises `AuthenticationError`, allowing callers to distinguish rejected credentials from a temporary network failure.
- During P2P startup, registration, WebRTC hello and camera status requests now wait for the matching reply when other frames arrive first. Signaling timeouts identify the outstanding command.

Requires Python 3.10 or newer.

## 0.1.13

Fixes fragmented video, MQTT listener lifecycle and authentication recovery after temporary credential-renewal failures. This is the library required by CloudEdge Home Assistant 1.5.0.

Changes:
- Fix corrupt video frames when a camera abandons a fragmented message: its fragments are no longer joined to the next message.
- Harden the MQTT listener: a second `start()` no longer leaves two connections open, an error in an `on_connect`/`on_disconnect` callback no longer stops push events, and an event callback that raises `TypeError` is no longer called twice.
- Tolerate devices without a name in `find_device_by_name()`, a malformed fps in a stream profile and relayed ICE checks without an IPv4 peer address; restore the signaling timeout after waiting for a camera to wake; deliver frames that arrive together with a camera keepalive without delay.
- A renewal of the OpenAPI credentials that fails (for example on a network error) no longer drops every device's signature, and no longer holds the next renewal back for a minute: one transient error used to fail the other devices' requests as rejected credentials.
- `get_device_status()` and `refresh_mqtt_config()` raise `AuthenticationError` when the server rejects the session (code 1023), as the home and device lists already did.
- Fix the README examples: import `cloudedge`, the package that `pip install pycloudedge` installs.

Requires Python 3.10 or newer. No public API changes are required for existing callers.

## 0.1.12

Relayed live streams that negotiated successfully but never delivered video now work: the P2P transport handles the extra XTS relay byte in both directions while retaining strict validation of direct KCP packets.

Changes:
- Fix device discovery for accounts with owned/default homes and shared homes; malformed or failed inventories no longer silently remove devices.
- Improve P2P recovery, signaling frame buffering, camera wake status handling, KCP acknowledgements, and TURN renewal/media handling.
- Refresh MQTT credentials on reconnect and preserve dormant battery-camera status.
- Redact credentials and signed URLs from diagnostics and debug logging.
- Opening a live stream no longer toggles the camera floodlight setting.

Requires Python 3.10 or newer. Live verification covered three cameras, including a relayed H.264 stream at 2304×1296 through Home Assistant. The library regression suite contains 331 passing tests.
