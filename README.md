# PyCloudEdge

> **Disclaimer**: This library is currently in **beta**. While it provides an interface for interacting with CloudEdge cameras, there are some known and unknown issues (see the Beta Notice section) that will be addressed in future versions.

A Python library for interacting with CloudEdge cameras. This library provides a simple and intuitive interface for authentication, device management, status monitoring, and configuration of CloudEdge cameras.

## Support the Project

If you find this library useful, consider supporting its development! Your contributions help maintain and improve the project.

[![ko-fi](https://ko-fi.com/img/githubbutton_sm.svg)](https://ko-fi.com/I3I71LBUUU)

## Features

- 🔐 **Secure Authentication** - Handle CloudEdge API authentication with automatic session management
- 🏠 **Multi-Home Support** - Manage devices across multiple homes/locations
- 📱 **Device Discovery** - List and discover devices from specific homes or all homes
- 📊 **Status Monitoring** - Check device online status and connectivity
- ⚙️ **Configuration Management** - Get and set device parameters (LED, motion detection, etc.)
- 🔍 **Device Search** - Find devices by name with fuzzy matching across all homes
- 📝 **Comprehensive Logging** - Debug mode for troubleshooting
- 💾 **Session Caching** - Automatic session persistence to avoid repeated logins
- **Direct device actions** - Trigger a supported pet camera explicitly. Direct commands are off by default.
- **P2P streaming** - Watch live video and optionally [list and play SD card recordings](#live-view-and-optional-sd-card-playback) on supported cameras.

## Installation

### From PyPI (Recommended)

```bash
# Install the library with core dependencies
pip install pycloudedge

# Or install with example dependencies (includes python-dotenv)
pip install pycloudedge[examples]

# For development (includes testing and formatting tools)
pip install pycloudedge[dev]
```

### From Source

```bash
git clone https://github.com/fradaloisio/pycloudedge.git
cd pycloudedge
pip install -e .

# Or with optional dependencies
pip install -e .[examples,dev]
```

### Dependencies

Python **3.10+** is required.

The library requires:
- **requests** (≥2.25.0) - For HTTP API communication
- **cryptography** (≥3.4.0) - For credential encryption
- **pycryptodome** (≥3.15.0) - For response decryption

Optional dependencies:
- **python-dotenv** (≥0.19.0) - For loading environment variables in examples
- **paho-mqtt** (≥2.0.0) - For the MQTT push-event listener (`pip install pycloudedge[mqtt]`)

### Other Meari applications

Select the profile of the app in which the user registered the account.
Camera model, factory, country and phone prefix do not select an app.
Omitting the keyword-only `app_profile` argument to `CloudEdgeClient`, or
passing `None`, uses the standard CloudEdge profile.

For Cococam, pass `app_profile=COCOCAM_PROFILE` when constructing
`CloudEdgeClient`. Both presets are immutable, so accounts from both
applications can run in the same process. The Cococam settings come from
[PR #6](https://github.com/fradaloisio/pycloudedge/pull/6).

| AppProfile field | CLOUDEDGE_PROFILE | COCOCAM_PROFILE |
|---|---|---|
| `source_app` | `8` | `82` |
| `partner_id` | `8` | `82` |
| `p2p_brand` | `77` | `82` |
| `app_version` | `6.2.8` | `6.1.1` |
| `app_version_code` | `643` | `611` |
| `p2p_app_version` | `5.9.2a16` | `6.1.1a8.0.0` |

For another application, pass an `AppProfile` with its verified IDs as strings.
Use a distinct cache path per account and profile. A profile change invalidates
the cached login on that path. The default profile can reuse existing CloudEdge
sessions. A 1018 response alone cannot identify the app or its IDs. No
Fondail preset has been verified.

### Doorbell startup

When the initial status request (0xC7) times out, the streamer checks the
same device through OpenAPI. An online camera can continue to TURN
negotiation. A sleeping camera follows the HTTP wake sequence. If OpenAPI
cannot confirm either status, the original timeout reaches the normal
signaling server retry logic.

### Operational contract

- **Thread safety**: one `CloudEdgeClient` may be shared across threads (the
  Home Assistant integration calls it from multiple executor threads);
  authentication, inventory and OpenAPI operations are serialized internally. The
  internal lock is never held while sleeping in wake-polling loops.
  `refresh_streaming_metadata()` (run before every P2P stream attempt) reads
  plain device listings only, one locked request at a time, starting with the
  listing the device came from; it never pings, reads configuration or
  changes the caller's `online`.
  Callers must not mutate `session_data` or the internal HTTP session.
- **Session cache**: the cache file is bound to the account (username +
  region) that wrote it; another account on the same path cannot adopt the
  token. Legacy caches without identity are invalidated on load.
- **Error taxonomy**: rejected credentials raise `AuthenticationError`,
  transport failures raise `NetworkError`, rate limiting raises
  `RateLimitError` (with the server's `Retry-After` hint in seconds, when
  provided). Direct requests raise immediately; wake polling waits only
  within its remaining budget. Error messages never
  include signed URLs or response bodies.
- **MQTT recovery**: `get_mqtt_config()` is a read-only snapshot;
  `refresh_mqtt_config()` may fetch missing/expired platform credentials,
  at most once per minute. Run it in a worker and retry on later refreshes
  if it returns `None`; no new account login is needed. A running
  `CloudEdgeMqttListener` calls it whenever the broker connection drops, so
  its reconnects use renewed credentials.
- **Wake deadlines**: `wait_for_online()` shares its remaining monotonic
  budget across HTTP timeouts, retries, token discovery and lock waits.
  Requests cannot strictly bound DNS resolution or trickling response bodies.
  Authentication failures propagate immediately.
- **Inventory failures fail the refresh**: `get_devices()` raises rather than
  returning a partial inventory, so callers never mistake a network blip, an
  unknown result code or a malformed reply for removed devices. This holds
  for the owned-device listing (`getDevice.action`) too, even after the homes
  answered. The only exception: when that legacy endpoint answers HTTP
  404/410 (`CloudEdgeError.details["endpoint_unavailable"]`) and the homes
  listed at least one device, those devices are returned on their own.
- **Online state**: `online` is the cloud's flag. With `enable_network_ping`
  (the default) a camera on the host's /24 that answers a ping is reported
  online; a missing reply never turns a cloud-online camera offline, since
  sleeping battery cameras do not answer.
- **P2P session keepalives**: while a stream runs, the streamer sends the
  keepalives of the official app (a msgsvr heartbeat every register-reply
  `hb` seconds, 30 so far, a webrtcsvr hello about every 21 s and, on a
  direct path, a STUN indication to the camera every 30 s). They are on by default and keep a battery camera
  streaming while a viewer is attached; switched off, the camera ends its
  live window after about 2 minutes. Pass `keepalive=False` to
  `create_streamer()` or `P2PStreamer`, or, when the argument is left out,
  set `CLOUDEDGE_P2P_KEEPALIVE=0` (or `false`, `no`, `off`).
- **TURN renewals**: the TURN allocation, permissions and channel bindings
  are renewed only while media is relayed. Once ICE confirms a direct path,
  renewals stop (the official app releases TURN at that point) and the
  allocation expires on the server. A refused renewal
  (`TurnRenewalRefusedError`) therefore ends relay sessions only; a TURN
  refusal or outage does not end a session whose media is direct.

### Live view and optional SD card playback

With pycloudedge 0.4.0, existing live viewers can keep calling
`client.create_streamer(device, on_video=..., on_audio=...)`. A normal live
session sends no SD card queries or playback commands. The new callbacks and
`video_password` default to `None`. Live view still uses the existing P2P
keepalives, and the library handles sequence numbers and missing KCP segments
for every session.

If you set a **video password** for the camera in the app, pass it to
`create_streamer` using `video_password=`. This is a separate credential
from the CloudEdge account password. Without it, a protected camera may
leave the P2P login unanswered.

#### SD card recordings (experimental)

> **Security warning** — Listing days or recordings sends the full camera
> host key and, if configured, the video password in an HTTP Basic header.
> The P2P tunnel carries this header without encryption. Anyone who can
> read the UDP payload, including a TURN relay, can recover these credentials.
> The address `127.0.0.1` refers to the HTTP server inside the camera.
> Even with `remote=False`, a session can use a relay. Only use these
> queries if you trust the network path and any relay involved.

The example below assumes an authenticated `client` and a `device` from its
device list. It counts playback frames for up to ten seconds without saving
media. Choose a day in the camera's local time zone. Pass a video password
only for a camera that requires one.

```python
from datetime import date
from threading import Event, Thread

from cloudedge.p2p import SdCard, SdCardError


def preview_latest(client, device, day, *, video_password=None):
    ready = Event()
    ended = Event()
    frame_count = 0

    def on_frame(frame):
        nonlocal frame_count
        if frame.stream_id == 2:
            frame_count += 1

    streamer = client.create_streamer(
        device, on_login=ready.set, on_disconnect=ended.set,
        on_frame=on_frame, video_password=video_password,
    )
    worker = Thread(target=streamer.run_session)
    worker.start()
    try:
        if not ready.wait(60):
            raise TimeoutError("Camera did not complete P2P login")
        card = SdCard(streamer, device["host_key"])
        clips = card.recordings(day)
        if not clips:
            return 0
        clip = clips[-1]
        card.start_playback(clip.start)
        try:
            ended.wait(min(10, clip.duration.total_seconds()))
        finally:
            if not ended.is_set():
                card.stop_playback()
    finally:
        streamer.request_stop()
        worker.join()
    return frame_count


try:
    # Use date.today() when the camera and this machine share a local date.
    print(preview_latest(client, device, date.today()))
except (SdCardError, TimeoutError) as exc:
    print(f"Preview failed: {exc}")
```

- Call the blocking `SdCard` methods from a different thread than
  `run_session()`. Keep callbacks short so the session can process replies.
- `recording_days(year, month)` returns dates. `recordings(day)` returns
  clips sorted by start time. Each `Recording` has `start`, `end` and
  `duration`. A day with no recordings returns an empty list.
- `start_playback(when)` pauses live view. Use `seek(when)` to move within
  playback. Timeline behavior can vary by firmware. The camera may continue
  into the next clip, so stop explicitly at the desired time.
- The example ends the session. To keep watching live video instead, call
  `stop_playback()` followed by `streamer.resume_live()` on the same session.
  A paused session can time out if neither frames nor commands arrive.
- `on_frame` receives audio and video with `stream_id` (1 for live, 2 for
  playback) and `timestamp_ms` from the camera. Playback frames stay out of
  the live `on_video` and `on_audio` callbacks.
- For custom commands, `send_vvp_command()` queues a request on the session
  thread. Use `request.wait(timeout)` from another thread for its result.
  Unmatched messages go to `on_vvp_message`.


### Older cameras (experimental)

Some cameras, many of them battery cameras and doorbells of 2020 and 2021, do
not answer the signaling of newer ones. The cloud lists them with
`deviceP2P: "ppcs"`, and `uses_ppcs(device)` returns `True` for them.
`create_streamer()` then connects over PPCS, the connection these cameras were
built for. The callbacks are the same. All other cameras are not affected.

- Live view only: no SD card playback, and `send_vvp_command()`, `remote` and
  `keepalive` have no effect.
- The camera must be reachable directly over UDP, as on the same network.
  Relays are not supported.
- PPCS only scrambles what it carries, video included.
- No such camera was at hand during development. The code follows the official
  app and other open source clients and is tested against a simulated camera.
  With debug logging, the lines with `PPCS` tell how far a connection gets.

## Quick Start

### Basic Usage

```python
import os
from dotenv import load_dotenv
from cloudedge import CloudEdgeClient

def main():
    # Initialize the client
    client = CloudEdgeClient(
        username="your-email@example.com",
        password="your-password",
        country_code="US",  # Your country code
        phone_code="+1",    # Your phone country code
        debug=True          # Enable debug logging
    )
    
    # Authenticate
    success = client.authenticate()
    if not success:
        print("Authentication failed!")
        return
    
    # Get all homes
    homes = client.get_homes()
    for home in homes:
        print(f"Home: {home['name']} (ID: {home['home_id']})")
        print(f"  Devices: {home['device_count']}, Rooms: {home['rooms']}")
    
    # Get devices from all homes (recommended for multi-home setups)
    all_devices = client.get_all_devices()
    for device in all_devices:
        home_info = f" (Home: {device.get('home_id', 'Default')})" if device.get('home_id') else ""
        print(f"Device: {device['name']} - Online: {device['online']}{home_info}")
    
    # Get devices from specific home
    if homes:
        home_devices = client.get_devices_by_home(homes[0]['home_id'])
        print(f"Devices in {homes[0]['name']}: {len(home_devices)}")
    
    # Get devices from default home API
    default_devices = client.get_devices()
    print(f"Default home devices: {len(default_devices)}")

if __name__ == "__main__":
    main()
```

### Multi-Home Device Management

```python
from cloudedge import CloudEdgeClient

def manage_multi_home():
    client = CloudEdgeClient("user@example.com", "password", "US", "+1")
    success = client.authenticate()
    if not success:
        print("Authentication failed!")
        return
    
    # Method 1: Get all devices from all homes (recommended)
    all_devices = client.get_all_devices()
    print(f"Total devices across all homes: {len(all_devices)}")
    
    # Method 2: Get devices by specific home
    homes = client.get_homes()
    for home in homes:
        home_devices = client.get_devices_by_home(home['home_id'])
        print(f"Home '{home['name']}': {len(home_devices)} devices")
    
    # Method 3: Get devices from default home API
    default_devices = client.get_devices()
    print(f"Default home devices: {len(default_devices)}")

manage_multi_home()
```

### Device Control

```python
from cloudedge import CloudEdgeClient

def control_devices():
    client = CloudEdgeClient("user@example.com", "password", "US", "+1")
    success = client.authenticate()
    if not success:
        print("Authentication failed!")
        return
    
    # Turn on front light
    success = client.set_device_parameter("Front Door Camera", "FRONT_LIGHT_SWITCH", 1)
    if success:
        print("Front light turned on")
    
    # Enable motion detection
    success = client.set_device_parameter("Front Door Camera", "MOTION_DET_ENABLE", 1)
    if success:
        print("Motion detection enabled")
    
    # Set speaker volume to 50%
    success = client.set_device_parameter("Front Door Camera", "SPEAK_VOLUME", 50)
    if success:
        print("Volume set to 50%")

control_devices()
```

### Environment Variables

Create a `.env` file in your project root:

```env
CLOUDEDGE_USERNAME=your-email@example.com
CLOUDEDGE_PASSWORD=your-password
CLOUDEDGE_COUNTRY_CODE=US
CLOUDEDGE_PHONE_CODE=+1
```

Then use environment variables in your code:

```python
import os
from dotenv import load_dotenv
from cloudedge import CloudEdgeClient

load_dotenv()

client = CloudEdgeClient(
    username=os.getenv("CLOUDEDGE_USERNAME"),
    password=os.getenv("CLOUDEDGE_PASSWORD"),
    country_code=os.getenv("CLOUDEDGE_COUNTRY_CODE"),
    phone_code=os.getenv("CLOUDEDGE_PHONE_CODE")
)
```

## Command Line Interface

The library includes a command-line interface for common operations:

### Installation and Setup

After installing the library, the `cloudedge` command will be available:

```bash
# Set up your credentials in environment variables
export CLOUDEDGE_USERNAME="your-email@example.com"
export CLOUDEDGE_PASSWORD="your-password"
export CLOUDEDGE_COUNTRY_CODE="IT"
export CLOUDEDGE_PHONE_CODE="+39"
```

### CLI Commands

#### List Homes

```bash
# List all homes in your account
cloudedge homes
```

#### List Devices

```bash
# List devices from default home
cloudedge list

# List devices from all homes (recommended for multi-home setups)
cloudedge list --all-homes

# List devices from specific home
cloudedge list --home-id YOUR_HOME_ID
```

#### Device Information

```bash
# Get detailed device information
cloudedge info "Front Door Camera"
```

#### Device Control

```bash
# Set device parameters
cloudedge set "Front Door Camera" FRONT_LIGHT_SWITCH 1
cloudedge set "Front Door Camera" MOTION_DET_ENABLE 1
cloudedge set "Front Door Camera" SPEAK_VOLUME 75
```

#### CLI Help

```bash
# Show all available commands
cloudedge --help

# Show help for specific command
cloudedge list --help
```

## API Reference

### CloudEdgeClient

The main client class for interacting with CloudEdge devices.

#### Constructor

```python
CloudEdgeClient(
    username: str,
    password: str,
    country_code: str,
    phone_code: str,
    debug: bool = False,
    session_cache_file: str = ".cloudedge_session_cache",
    enable_network_ping: bool = True,
    ping_timeout: float = 2.0
)
```

**Parameters:**
- `username`: CloudEdge account email
- `password`: CloudEdge account password
- `country_code`: ISO country code (e.g., "US", "IT", "DE")
- `phone_code`: International phone code (e.g., "+1", "+39", "+49")
- `debug`: Enable debug logging (default: False)
- `session_cache_file`: Path to session cache file (default: ".cloudedge_session_cache")
- `enable_network_ping`: Ping cameras on the host's /24 during `get_devices()`
  to report a camera that answers as online (default: True). Each check reads
  the camera's configuration and runs one ping; pass `False` to skip them.
- `ping_timeout`: Seconds to wait for a ping reply (default: 2.0)

#### Methods

##### `authenticate() -> bool`

Authenticate with the CloudEdge API. Returns `True` if successful.

```python
success = client.authenticate()
if success:
    print("Authentication successful!")
```

##### `get_devices() -> List[Dict]`

Get a list of all devices from the default home. For multi-home setups, use `get_all_devices()` instead.

```python
devices = client.get_devices()
for device in devices:
    print(f"Name: {device['name']}")
    print(f"Serial: {device['serial_number']}")
    print(f"Online: {device['online']}")
```

**Returns:** List of device dictionaries with keys:
- `device_id`: Internal device ID
- `serial_number`: Device serial number
- `name`: Device name
- `type`: Device type description
- `type_id`: Device type ID
- `host_key`: Device host key
- `online`: Boolean indicating if device is online
- `firmware_code`: Platform, model and version of the firmware

##### `get_device_status(device_id: str) -> Optional[Dict]`

Get the online status of a specific device.

```python
status = client.get_device_status("device123")
if status:
    print(f"Online: {status['online']}")
    print(f"Last seen: {status['last_seen']}")
```

##### `get_device_config(device_serial: str, parameter_codes: Optional[List[str]] = None) -> Optional[Dict]`

Get device configuration parameters.

```python
# Get all configuration
config = client.get_device_config("ABC123456789")

# Get specific parameters
config = client.get_device_config("ABC123456789", ["167", "103", "106"])
```

##### `set_device_config(device_serial: str, parameters: Dict[str, Any], auto_wake: bool = True, device_id: Optional[Union[int, str]] = None, direct: bool = False) -> bool`

Set device configuration parameters using parameter codes. Ordinary writes
use `target=server`; pass `direct=True` for 800-series action codes that must
reach the device instead of only being stored server-side.

```python
# Set multiple parameters
success = client.set_device_config("ABC123456789", {
    "167": 1,  # Front light on
    "103": 0,  # LED off
    "106": 1   # Motion detection on
})
```

##### `find_device_by_name(device_name: str) -> Optional[Dict]`

Find a device by its name (supports partial matching across all homes).

```python
device = client.find_device_by_name("Front Door")
if device:
    print(f"Found: {device['name']}")
```

##### `set_device_parameter(device_name: str, parameter_name: str, value: Union[int, str, float]) -> bool`

Set a single device parameter by name (high-level method).

```python
# Turn on front light
success = client.set_device_parameter("Front Door Camera", "FRONT_LIGHT_SWITCH", 1)

# Set motion sensitivity
success = client.set_device_parameter("Front Door Camera", "MOTION_DET_SENSITIVITY", 75)
```

##### `send_device_action(device_name: str, action_name: str, value: Union[int, str, float] = 1) -> bool`

Send an 800-series action directly to the device, omitting `target=server`
as the official app does. Direct writes use the cloud API and do not follow
HTTP redirects or automatically retry. If delivery is uncertain, check the device
before sending another physical command.

```python
success = client.send_device_action("Pet Camera", "PET_FEED", 1)
```

##### `trigger_pet_feed(device_name: str) -> bool`

Trigger manual feeding on a thrower-style pet camera (`PET_FEED`, 845).

```python
success = client.trigger_pet_feed("Pet Camera")
```

##### `dispense_pet_food(device_name: str, portions: int = 1) -> bool`

Dispense portions on a portion feeder (`PET_FEED_2`, 850). **Experimental.**
The portion count is a positive integer, following the
[CloudPlus command table](https://github.com/ajeanney/Ha-CloudEdge-Meari/blob/1496be3d5e6deac6e8e67a28ef5d356d93cf021a/custom_components/cloudplus/meari_commands.py#L273).
This format has not been verified on a physical portion feeder.

```python
success = client.dispense_pet_food("Pet Feeder", portions=2)
```

##### `get_device_info(device_name: str, include_config: bool = True) -> Optional[Dict]`

Get comprehensive device information including status and configuration.

```python
info = client.get_device_info("Front Door Camera")
if info:
    print(f"Name: {info['name']}")
    print(f"Online: {info['online']}")
    if info['configuration']:
        for param, details in info['configuration'].items():
            print(f"{param}: {details['formatted']}")
```

`online` is the same status `get_devices()` reports. The legacy
`get_device_status()` flag, `False` for every sleeping battery camera, is
returned as `legacy_online`, next to `last_seen`.

##### `get_homes() -> List[Dict]`

Get a list of all homes associated with your account.

```python
homes = client.get_homes()
for home in homes:
    print(f"Home: {home['name']} (ID: {home['home_id']})")
    print(f"Devices: {home['device_count']}, Rooms: {home['rooms']}")
```

##### `get_devices_by_home(home_id: str) -> List[Dict]`

Get devices from a specific home.

```python
homes = client.get_homes()
if homes:
    devices = client.get_devices_by_home(homes[0]['home_id'])
    print(f"Found {len(devices)} devices in {homes[0]['name']}")
```

##### `get_all_devices() -> List[Dict]`

Get all devices from all homes (recommended for multi-home setups).

```python
all_devices = client.get_all_devices()
for device in all_devices:
    home_info = f" (Home: {device.get('home_id', 'N/A')})" if device.get('home_id') else ""
    print(f"Device: {device['name']}{home_info}")
```

## IoT Parameters

The library includes comprehensive IoT parameter definitions for CloudEdge devices. Parameters can be referenced by name or code.

### Common Parameters

| Parameter Name | Code | Description | Values |
|----------------|------|-------------|---------|
| `FRONT_LIGHT_SWITCH` | 167 | Front light control | 0=Off, 1=On |
| `MOTION_DET_ENABLE` | 106 | Motion detection | 0=Disabled, 1=Enabled |
| `LED_ENABLE` | 103 | Status LED | 0=Off, 1=On |
| `SPEAK_VOLUME` | 152 | Speaker volume | 0-100 |
| `WIFI_STRENGTH` | 1007 | WiFi signal strength | 0-100% |
| `BATTERY_PERCENT` | 154 | Battery level | 0-100% |
| `RGB_LIGHT_SWITCH` | 197 | RGB light | 0=Off, 1=On |
| `DEVICE_RESOLUTION` | 332 | Video resolution | 0=720P, 1=1080P, 2=2K, 3=4K |

### Parameter Helper Functions

```python
from cloudedge import get_parameter_name, format_parameter_value

# Get human-readable name from code
name = get_parameter_name("167")  # Returns "FRONT_LIGHT_SWITCH"

# Format parameter value for display
formatted = format_parameter_value("BATTERY_PERCENT", 85)  # Returns "85%"
```

## Error Handling

The library provides specific exception types for different error conditions:

```python
from cloudedge import (
    CloudEdgeClient, 
    AuthenticationError, 
    DeviceNotFoundError, 
    ConfigurationError,
    NetworkError
)

try:
    client = CloudEdgeClient("user@example.com", "password", "US", "+1")
    success = client.authenticate()
    if not success:
        raise AuthenticationError("Authentication failed")
    
    success = client.set_device_parameter("My Camera", "FRONT_LIGHT_SWITCH", 1)
    if not success:
        raise ConfigurationError("Failed to set parameter")
except AuthenticationError:
    print("Failed to authenticate - check credentials")
except DeviceNotFoundError:
    print("Device not found - check device name")
except ConfigurationError:
    print("Failed to configure device - check parameter")
except NetworkError:
    print("Network error - check connection")
```

## Development

### Setting up Development Environment

```bash
# Clone the repository
git clone https://github.com/fradaloisio/pycloudedge.git
cd pycloudedge

# Create virtual environment
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install in development mode
pip install -e ".[dev]"
```

### Running Tests

```bash
pytest tests/
```

### Code Formatting

```bash
black cloudedge/
flake8 cloudedge/
mypy cloudedge/
```

### Building and Publishing

See [Release preparation](RELEASE.md) for the 0.7.0 build and installed
artifact checks.
The version comes from Git tags through `setuptools_scm`; do not edit the
generated `cloudedge/_version.py` file.

```bash
# Prepare a local candidate before creating the release tag; this does not publish.
SETUPTOOLS_SCM_PRETEND_VERSION_FOR_PYCLOUDEDGE=0.7.0 python -m build --outdir dist-staging/0.7.0
python -m twine check --strict dist-staging/0.7.0/*
```

After release approval, create the `v0.7.0` tag on the approved commit, build
again from a clean checkout of that tag without the version override, and
validate those artifacts before uploading:

```bash
python -m build
python -m twine check --strict dist/*
# Publication is a separate, approved step; see RELEASE.md.
```

## Troubleshooting

### Common Issues

1. **Authentication Fails**
   - Verify your credentials are correct
   - Check that your account has access to the devices
   - Ensure country code and phone code match your account

2. **Device Not Found**
   - Verify the device name (case-insensitive, supports partial matching)
   - Make sure the device is added to your account
   - Check that the device is online

3. **Configuration Errors**
   - Ensure you have OpenAPI credentials (obtained after login)
   - Check that the parameter name/code is valid
   - Verify the parameter value is in the correct format

### Debug Mode

Enable debug mode to log the client's progress at DEBUG level (logger
`pycloudedge.client`; the MQTT listener logs under `cloudedge.mqtt`):

```python
client = CloudEdgeClient(..., debug=True)
```

This will show:
- Authentication, endpoint discovery and request progress
- The shape of the device-list response (keys, value types, list lengths)
- MQTT events: type, message number, device id and whether a snapshot URL is
  present. A pressed doorbell button has the type `Doorbell`
- Error details (URLs without their query strings)

The client and the MQTT listener log shapes, not values: no session token,
host keys, device signatures, P2P init strings, share signatures or signed
snapshot URLs. The alarm snapshot URL handed to MQTT callbacks
(`extra["url"]`) is a bearer link: anyone holding it can download the image
until it expires, so do not log or publish it.

## Contributors

Thanks to [@jojeji](https://github.com/jojeji) for implementing SD card
playback and video password support in [#21](https://github.com/fradaloisio/pycloudedge/pull/21)
and [#22](https://github.com/fradaloisio/pycloudedge/pull/22).

## Contributing

Contributions are welcome! Please feel free to submit a Pull Request. For major changes, please open an issue first to discuss what you would like to change.

1. Fork the repository
2. Create a feature branch (`git checkout -b feature/amazing-feature`)
3. Commit your changes (`git commit -m 'Add amazing feature'`)
4. Push to the branch (`git push origin feature/amazing-feature`)
5. Open a Pull Request

## License

This project is licensed under the Apache License 2.0 - see the [LICENSE](LICENSE) file for details.

`cloudedge/p2p/ppcs.py` is adapted from
[Ha-CloudEdge-Meari](https://github.com/ajeanney/Ha-CloudEdge-Meari) by Anthony
Jeanney, under the MIT license included in that file.

## Disclaimer

This library is not officially associated with CloudEdge or SmartEye. It is a reverse-engineered implementation based on observing the official mobile app's API calls. Use at your own risk and ensure compliance with CloudEdge's terms of service.

## Beta Notice

This library is currently in **beta**. While it provides an interface for interacting with CloudEdge cameras, there are some known and unknown issues that will be addressed in future versions:

- **Status Reliability**: The API always shows the camera as online, which may not reflect the actual status.
- **Refresh Reliability**: The API refreshes only after some time when the CloudEdge app is not opened on the phone. This does not impact device control.
- **Regional Support**: Currently, only European accounts are supported. Work is in progress to dynamically gather `BASE_URL` and `OPENAPI_BASE_URL` for other regions.

We appreciate your understanding and welcome feedback to improve the library.
