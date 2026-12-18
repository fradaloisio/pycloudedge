# Changelog

## Unreleased

- Support cameras with a video password: pass it as `video_password` to
  `create_streamer()`. The camera then accepts only commands signed with the
  password followed by the full host key, and its web server (SD card
  queries) takes the same password. Without it such a camera never answers
  the VVP login.
- List and play SD card recordings over the running P2P session: `SdCard`
  queries the days and recordings through the camera's HTTP tunnel (0x8000)
  and starts, seeks and stops playback (0x131A). A day without recordings
  returns an empty list.
- `P2PStreamer.send_vvp_command()` queues a VVP command from any thread and
  matches the camera's reply by sequence number. `pause_live()` and
  `resume_live()` switch live view off and on without ending the session.
- New `on_frame` callback: every media frame as a `StreamFrame` with its
  stream id (1 live view, 2 playback) and the camera's millisecond timestamp.
  Playback frames do not reach `on_video` or `on_audio`. `on_vvp_message`
  receives the other VVP messages from the camera.
- Heartbeats take their sequence number from the session counter, so commands
  sent from other threads cannot collide with them.
- A missing KCP segment is skipped only after it has been missing for 5 s.
  Before, a fresh gap was skipped whenever no video had flowed for 5 s, which
  lost command replies while live view was paused.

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
