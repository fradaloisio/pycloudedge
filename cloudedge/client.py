"""
CloudEdge API Client
============================

Main client class for interacting with CloudEdge cameras.
Provides authentication, device management, and configuration capabilities.
"""

import os
import re
import json
import time
import base64
import hmac
import hashlib
import datetime
import subprocess
import socket
import ipaddress
import logging
import math
import tempfile
import threading
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from functools import wraps
from typing import Dict, List, Optional, Union, Any
from urllib.parse import quote, urlencode

import requests
from urllib3.util import Timeout

from .exceptions import (
    CloudEdgeError, 
    AuthenticationError, 
    DeviceNotFoundError, 
    ConfigurationError,
    NetworkError,
    RateLimitError,
    ValidationError
)
from .iot_parameters import (
    IOT_PARAMETERS,
    SECRET_PARAMETER_CODES,
    get_parameter_name,
    get_parameter_code_by_name, 
    format_parameter_value
)
from .constants import (
    APP_VERSION, APP_VERSION_CODE,
    CA_KEY, CA_SECRET, DEFAULT_HEADERS, DEFAULT_LANGUAGE, DEFAULT_TIMEOUT,
    IOT_TYPE, PHONE_TYPE, REDIRECT_URL, SDK_VERSION, SESSION_INVALID_RESULT_CODES,
    SOURCE_APP,
)
from .validators import validate_email, validate_country_code, validate_phone_code
from .logging_config import get_logger
from .stream_profiles import extract_stream_capabilities
from .utils import (
    _payload_shape,
    _safe_exception_text,
    _sanitize_request_exception,
    _url_without_query,
    parse_retry_after,
    retry_on_failure,
)


@dataclass(frozen=True)
class AppProfile:
    """Meari application identity for one account and its P2P streams."""

    source_app: str = SOURCE_APP
    partner_id: str = "8"
    p2p_brand: str = "77"
    app_version: str = APP_VERSION
    app_version_code: str = APP_VERSION_CODE
    p2p_app_version: str = "5.9.2a16"

    def __post_init__(self):
        # Some requests interpolate these values directly into a signed query.
        for key, value in asdict(self).items():
            pattern = r"[a-zA-Z0-9._-]{1,32}" if key in ("app_version", "p2p_app_version") else r"[0-9]{1,10}"
            if not isinstance(value, str) or not re.fullmatch(pattern, value):
                raise ValueError(f"Invalid application profile field {key}")


CLOUDEDGE_PROFILE = AppProfile()
# Values verified by the contributor in fradaloisio/pycloudedge#6. The
# presence server advertises a different version string from the REST API.
COCOCAM_PROFILE = AppProfile(
    source_app="82",
    partner_id="82",
    p2p_brand="82",
    app_version="6.1.1",
    app_version_code="611",
    p2p_app_version="6.1.1a8.0.0",
)

# Device online status values returned by get_device_online_status()
DEVICE_STATUS_ONLINE = "online"
DEVICE_STATUS_DORMANCY = "dormancy"
DEVICE_STATUS_OFFLINE = "offline"

# Minimum seconds between device-token refresh attempts. A device the cloud
# keeps listing without a signature must not trigger a request storm of
# inventory reloads.
_TOKEN_REFRESH_THROTTLE = 30.0
_MQTT_REFRESH_THROTTLE = 60.0


def _serialized(method):
    """Protect a complete credentials → signature → HTTP transaction.

    Polling installs a per-thread deadline, including time spent waiting
    for another authenticated transaction. Never decorate polling loops.
    """
    @wraps(method)
    def guarded(self, *args, **kwargs):
        deadline = getattr(self._request_context, "deadline", None)
        if deadline is None:
            acquired = self._state_lock.acquire()
        else:
            remaining = deadline - time.monotonic()
            acquired = remaining > 0 and self._state_lock.acquire(timeout=remaining)
        if not acquired:
            raise NetworkError("Request deadline exceeded waiting for client")
        try:
            return method(self, *args, **kwargs)
        finally:
            self._state_lock.release()
    return guarded


# API list keys → readable product type when deviceTypeName is a CDN image URL
_DEVICE_LIST_CATEGORY_LABELS = {
    "snap": "Camera",
    "ipc": "Camera",
    "nvr": "NVR",
    "doorbell": "Doorbell",
    "chime": "Chime",
}

# Extra app fields needed by the native P2P streaming handshake.
_APP_STREAMING_METADATA_FIELDS = {
    "device_uuid": "deviceUUID",
    "p2p_init": "p2pInit",
    "device_p2p": "deviceP2P",
    "relay_license_id": "relayLicenseID",
    "host_key1": "hostKey1",
    "share_access_sign": "shareAccessSign",
    "as_friend": "asFriend",
    "device_region": "region",
    "factory": "factory",
    "firmware_code": "deviceVersionID",
}


def _raise_if_session_rejected(response_data: Dict[str, Any]) -> None:
    """Raise AuthenticationError when the API rejected the session token.

    The server rejects it when the account logged in elsewhere (one active
    session per account): callers must re-authenticate instead of retrying
    forever with a dead session.
    """
    error_code = response_data.get("resultCode", "unknown")
    if str(error_code) in SESSION_INVALID_RESULT_CODES:
        error_msg = response_data.get("resultMsg", "Unknown error")
        raise AuthenticationError(
            f"Session rejected by API (Code: {error_code}): {error_msg}",
            details={"error_code": str(error_code)},
        )


def _read_device_list(payload: Dict[str, Any], key: str) -> List[Dict[str, Any]]:
    """Read an optional list without treating malformed inventory as empty."""
    devices = payload.get(key, [])
    if not isinstance(devices, list) or any(
        not isinstance(device, dict) for device in devices
    ):
        raise CloudEdgeError(f"Invalid device list response format ({key})")
    return devices


def _extract_app_streaming_metadata(device: Dict[str, Any]) -> Dict[str, Any]:
    metadata: Dict[str, Any] = {}
    for normalized_key, source_key in _APP_STREAMING_METADATA_FIELDS.items():
        value = device.get(source_key)
        if value not in (None, ""):
            metadata[normalized_key] = value
    if device.get("p2pInitApp"):  # the vendor app prefers it to p2pInit
        metadata["p2p_init"] = device["p2pInitApp"]
    metadata.update(extract_stream_capabilities(device))
    return metadata


def _device_icon_url_from_type_name(device_type_name: Any) -> Optional[str]:
    """Return URL if deviceTypeName is an http(s) icon URL (Meari/OSS), else None."""
    if not isinstance(device_type_name, str):
        return None
    s = device_type_name.strip()
    if s.startswith(("http://", "https://")):
        return s
    return None


def _human_type_and_icon_url(
    device: Dict[str, Any],
    list_category: Optional[str] = None,
) -> tuple[str, Optional[str]]:
    """
    CloudEdge often puts a product image URL in deviceTypeName instead of a label.
    Return a human-readable type for UIs (e.g. Home Assistant model) and optional icon URL.
    """
    raw = device.get("deviceTypeName")
    icon_url = _device_icon_url_from_type_name(raw)
    if icon_url is not None:
        label = _DEVICE_LIST_CATEGORY_LABELS.get(list_category or "", "SmartEye Camera")
        lower = icon_url.lower()
        if "doorbell" in lower:
            label = "Doorbell"
        elif "chime" in lower:
            label = "Chime"
        elif "nvr" in lower:
            label = "NVR"
        elif "snap" in lower or "ipc" in lower:
            label = "Camera"
        return label, icon_url
    if raw is not None and str(raw).strip():
        return str(raw).strip(), None
    if list_category:
        return _DEVICE_LIST_CATEGORY_LABELS.get(list_category, "Unknown"), None
    return "Unknown", None


class CloudEdgeClient:
    """
    CloudEdge API Client
    
    A client for interacting with CloudEdge cameras.
    Handles authentication, device discovery, status monitoring, and configuration.
    
    Args:
        username (str): CloudEdge account username
        password (str): CloudEdge account password  
        country_code (str): Country code (e.g., "US", "IT")
        phone_code (str): Phone country code (e.g., "+1", "+39")
        debug (bool): Enable debug logging
        session_cache_file (str): Path to session cache file
        
    Example:
        >>> client = CloudEdgeClient("user@example.com", "password", "US", "+1")
        >>> client.authenticate()
        >>> devices = client.get_devices()
        >>> for device in devices:
        ...     print(f"Device: {device['name']} - Status: {device['online']}")
    """
    
    def __init__(
        self, 
        username: str, 
        password: str, 
        country_code: str, 
        phone_code: str,
        debug: bool = False,
        session_cache_file: str = ".cloudedge_session_cache",
        enable_network_ping: bool = True,
        ping_timeout: float = 2.0,
        *,
        app_profile: Optional[AppProfile] = None,
    ):
        """
        Initialize CloudEdge API client.
        
        Args:
            username (str): CloudEdge account username
            password (str): CloudEdge account password
            country_code (str): Country code (e.g., "US", "IT")
            phone_code (str): Phone country code (e.g., "+1", "+39")
            debug (bool): Enable debug logging
            session_cache_file (str): Path to session cache file
            enable_network_ping (bool): Enable ping-based online status when on same network
            ping_timeout (float): Ping timeout in seconds
            app_profile: Application identity for this account (defaults to CloudEdge).
            
        Raises:
            ValidationError: If input validation fails
        """
        # Validate inputs
        if not validate_email(username):
            raise ValidationError(
                f"Invalid email format: {username}",
                details={"field": "username", "value": username}
            )
        
        if not validate_country_code(country_code):
            raise ValidationError(
                f"Invalid country code (use 2-letter code like 'US'): {country_code}",
                details={"field": "country_code", "value": country_code}
            )
        
        if not validate_phone_code(phone_code):
            raise ValidationError(
                f"Invalid phone code (use format like '+1'): {phone_code}",
                details={"field": "phone_code", "value": phone_code}
            )
        
        normalized_country_code = country_code.upper()
        if normalized_country_code == "UK":
            normalized_country_code = "GB"

        if app_profile is not None and not isinstance(app_profile, AppProfile):
            raise TypeError("app_profile must be an AppProfile or None")
        self.app_profile = CLOUDEDGE_PROFILE if app_profile is None else app_profile
        self.username = username
        self.password = password
        self.country_code = normalized_country_code
        self.phone_code = phone_code if phone_code.startswith('+') else f'+{phone_code}'
        
        # Endpoints are discovered dynamically via _discover_endpoints()
        self.BASE_URL: Optional[str] = None
        self.OPENAPI_BASE_URL: Optional[str] = None

        # Per-device OpenAPI credentials, keyed by the formatted device id.
        # The cloud mints a fresh ``deviceSignature``/``t`` pair on every
        # device-list call and rejects OpenAPI requests that omit them.
        self._device_tokens: Dict[str, Dict[str, str]] = {}
        
        # Setup proper logging
        self.logger = get_logger("client")
        if debug:
            self.logger.setLevel(logging.DEBUG)
        self.debug = debug
        
        self.session_cache_file = session_cache_file
        self.enable_network_ping = enable_network_ping
        self.ping_timeout = ping_timeout
        
        # Serializes authenticated operations and state transitions shared
        # by coordinator and streaming threads (Home Assistant calls this
        # client from multiple executor threads). Reentrant: public methods
        # internally call other locked methods on the same thread.
        # NOT held while sleeping in wait_for_online polling.
        self._state_lock = threading.RLock()
        self._request_context = threading.local()
        # Re-entrancy guard + throttle for device-token refreshes.
        self._refreshing_tokens = False
        self._last_token_refresh = float("-inf")
        self._last_iot_config_fetch = float("-inf")
        # Ping availability probed once per client instance.
        self._ping_available: Optional[bool] = None

        self.session_data: Optional[Dict] = None
        self._session = requests.Session()
        self._session.headers.update({'User-Agent': DEFAULT_HEADERS['User-Agent']})
        
        # Network detection cache
        self._local_network = None
        self._network_detected = False
        
    def create_streamer(
        self,
        device: Dict[str, Any],
        on_video=None,
        on_audio=None,
        on_login=None,
        on_disconnect=None,
        remote: bool = False,
        video_id: Optional[int] = None,
        manage_stream_switch: bool = False,
        keepalive: Optional[bool] = None,
        on_frame=None,
        on_vvp_message=None,
        video_password: Optional[str] = None,
    ):
        """Create a native P2P streamer for a CloudEdge camera device.

        ``manage_stream_switch`` is a legacy opt-in that toggles IoT 167
        (FRONT_LIGHT_SWITCH) around each session; leave it ``False``.

        ``keepalive`` switches the session keepalives of the vendor app
        (see :class:`~cloudedge.p2p.p2p_streamer.P2PStreamer`). ``None``
        leaves them on unless the ``CLOUDEDGE_P2P_KEEPALIVE`` environment
        variable is ``0``/``false``/``no``/``off``.

        ``on_frame`` receives every media frame with its stream id and camera
        timestamp, ``on_vvp_message`` the camera's VVP messages that answer
        no ``send_vvp_command`` request.

        ``video_password`` is the camera's video password, if one is set in
        the app; without it such a camera does not answer the VVP login.
        """
        from .p2p.p2p_streamer import P2PStreamer

        return P2PStreamer(
            api=self,
            device=device,
            on_video=on_video,
            on_audio=on_audio,
            on_login=on_login,
            on_disconnect=on_disconnect,
            remote=remote,
            video_id=video_id,
            manage_stream_switch=manage_stream_switch,
            keepalive=keepalive,
            on_frame=on_frame,
            on_vvp_message=on_vvp_message,
            video_password=video_password,
        )

    def refresh_streaming_metadata(self, device: Dict[str, Any]) -> Dict[str, Any]:
        """Refresh account-specific identifiers used by the P2P handshake.

        The same physical camera can have different device IDs and host keys
        when it is accessed through accounts in different regions. Always use
        the values returned by the currently authenticated account.

        Runs before every stream attempt, so it reads plain device listings
        only (no OpenAPI config reads, no ping) and stops at the first one
        that lists the camera; the client lock is taken per request, never
        across the lookup. ``online`` is left untouched: a plain listing
        only carries the raw cloud flag, not the caller's status.
        """
        serial_number = device.get("serial_number")
        if not serial_number:
            return device

        try:
            current_device = self._find_listed_device(
                serial_number, device.get("home_id")
            )
        except Exception as exc:
            self._log(
                f"Could not refresh streaming metadata for {serial_number}: "
                f"{_safe_exception_text(exc)}"
            )
            return device

        if current_device is not None:
            device.update(
                (key, value) for key, value in current_device.items() if key != "online"
            )
            self._log(
                f"Refreshed account-specific streaming metadata for {serial_number}"
            )

        return device

    def _find_listed_device(self, serial_number: str, home_id: Any = None) -> Optional[Dict]:
        """First plain listing entry for ``serial_number``, or ``None``.

        Asks the listing the caller's dict came from first (its home, or the
        owned devices: owned entries carry no ``home_id``), then the others
        in :meth:`_collect_all_devices` order. Each listing is one locked
        request without enhancement, so concurrent callers wait for one
        request at most. A source failing for a non-transient reason (a
        home of another account, the legacy endpoint gone) is skipped.
        """
        def search(fetch, *args) -> Optional[Dict]:
            try:
                listing = fetch(*args, enhance=False)
            except (AuthenticationError, NetworkError, RateLimitError):
                raise
            except CloudEdgeError as exc:
                self._log(f"Skipping a device listing: {exc}")
                return None
            for item in listing:
                if item.get("serial_number") == serial_number:
                    return item
            return None

        found = (
            search(self.get_devices_by_home, home_id) if home_id
            else search(self._get_owned_devices)
        )
        if found is not None:
            return found
        # Moved, or a dict from another account: walk the remaining listings.
        for home in self.get_homes():
            if not home_id or home.get("home_id") != home_id:
                found = search(self.get_devices_by_home, home["home_id"])
                if found is not None:
                    return found
        return search(self._get_owned_devices) if home_id else None

    def _detect_local_network(self) -> Optional[str]:
        """Detect the local network subnet."""
        if self._network_detected:
            return self._local_network
            
        try:
            # Get local IP address by connecting to a remote address
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.connect(("8.8.8.8", 80))
                local_ip = s.getsockname()[0]
                
            # Assume /24 subnet (common for home networks)
            network = ipaddress.IPv4Network(f"{local_ip}/24", strict=False)
            self._local_network = str(network)
            self._network_detected = True
            
            if self.debug:
                self._log(f"Detected local network: {self._local_network}")
                
            return self._local_network
            
        except Exception as e:
            if self.debug:
                self._log(f"Failed to detect local network: {e}")
            self._network_detected = True  # Don't retry
            return None
    
    def _is_device_on_local_network(self, device_ip: str) -> bool:
        """Check if device IP is on the same local network."""
        if not self.enable_network_ping:
            return False
            
        local_network = self._detect_local_network()
        if not local_network:
            return False
            
        try:
            device_addr = ipaddress.IPv4Address(device_ip)
            network = ipaddress.IPv4Network(local_network)
            is_local = device_addr in network
            
            if self.debug:
                self._log(f"Device {device_ip} on local network {local_network}: {is_local}")
                
            return is_local
            
        except Exception as e:
            if self.debug:
                self._log(f"Error checking if {device_ip} is local: {e}")
            return False
    
    def _check_ping_availability(self) -> bool:
        """Check (once per client) whether the ping command is usable."""
        if self._ping_available is not None:
            return self._ping_available
        try:
            # Just try to run ping command with --help to check if it exists
            result = subprocess.run(["ping", "--help"], capture_output=True, text=True, timeout=5)
            self._ping_available = True
        except (subprocess.TimeoutExpired, FileNotFoundError, OSError):
            self._ping_available = False
        except Exception:
            self._ping_available = False
        return self._ping_available

    def _ping_device(self, ip_address: str) -> Optional[bool]:
        """
        Ping a device to check if it's online.
        
        Returns:
            True if device responds to ping
            False if device doesn't respond to ping
            None if ping command is not available (status unknown)
        """
        if not ip_address or not self.enable_network_ping:
            return False
            
        # Check if ping command is available
        if not self._check_ping_availability():
            if self.debug:
                self._log(f"Ping command not available on this system - cannot determine status for {ip_address}")
            return None
            
        try:
            # Use platform-appropriate ping command
            import platform
            system = platform.system().lower()
            if system == "windows":
                cmd = ["ping", "-n", "1", "-w", str(int(self.ping_timeout * 1000)), ip_address]
            elif system in ("darwin", "freebsd"):
                # BSD ping: -W is in milliseconds and only starts after the
                # 1 s send interval; -t bounds the whole run in seconds.
                cmd = ["ping", "-c", "1", "-t", str(max(1, math.ceil(self.ping_timeout))), ip_address]
            else:
                cmd = ["ping", "-c", "1", "-W", str(max(1, math.ceil(self.ping_timeout))), ip_address]
            
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=self.ping_timeout + 1)
            is_online = result.returncode == 0
            
            if self.debug:
                self._log(f"Ping {ip_address}: {'success' if is_online else 'failed'}")
                
            return is_online
            
        except Exception as e:
            if self.debug:
                self._log(f"Ping error for {ip_address}: {e}")
            return False

    def _get_enhanced_device_status(self, device: Dict) -> bool:
        """Get enhanced device online status using ping when on local network."""
        # Start with API status as fallback
        api_status = device.get('online', False)
        
        # If ping is disabled, return API status
        if not self.enable_network_ping:
            if self.debug:
                self._log(f"Device {device.get('name', 'Unknown')}: Ping disabled, using API status={api_status}")
            return api_status
            
        # Try to get device IP from configuration or device info
        device_ip = None
        
        # First try to get IP from device configuration if available
        if 'ip_address' in device:
            device_ip = device['ip_address']
        else:
            # Try to get configuration to find IP
            try:
                config = self.get_device_config(device.get('serial_number', ''))
                if config and 'iot' in config:  # Fixed: use correct path
                    iot_data = config['iot']
                    if isinstance(iot_data, dict):
                        # Parameter 126 is IP_ADDRESS
                        device_ip = iot_data.get('126')
                        if self.debug:
                            self._log(f"Device {device.get('name', 'Unknown')}: Found IP {device_ip} in config")
            except Exception as e:
                if self.debug:
                    self._log(f"Device {device.get('name', 'Unknown')}: Failed to get config: {e}")
                pass
        
        # If we have an IP and it's on local network, use ping
        if device_ip and self._is_device_on_local_network(device_ip):
            ping_result = self._ping_device(device_ip)
            if ping_result is None:
                # Ping command not available - status unknown, fall back to API
                if self.debug:
                    self._log(f"Device {device.get('name', 'Unknown')} ({device_ip}): Ping unavailable, using API status={api_status}")
                return api_status
            elif ping_result:
                # A LAN reply can only add evidence that the device is up.
                if self.debug:
                    self._log(f"Device {device.get('name', 'Unknown')} ({device_ip}): API={api_status}, Ping=True, Using=Ping")
                return True
            else:
                # No reply proves nothing: battery cameras in power save
                # answer late or never, and the IP may belong to another
                # site that reuses the same private /24. Keep the API state.
                if self.debug:
                    self._log(f"Device {device.get('name', 'Unknown')} ({device_ip}): API={api_status}, Ping=False, Using=API")
                return api_status
        elif device_ip:
            if self.debug:
                self._log(f"Device {device.get('name', 'Unknown')} ({device_ip}): Not on local network, using API status={api_status}")
        else:
            if self.debug:
                self._log(f"Device {device.get('name', 'Unknown')}: No IP found, using API status={api_status}")
        
        # Fallback to API status
        return api_status
    
    def _log(self, message: str) -> None:
        """Log debug messages."""
        self.logger.debug(message)
            
    def _error(self, message: str) -> None:
        """Log error messages."""
        self.logger.error(message)
    
    def _generate_xca_headers(self, params_str: str = "", user_token: Optional[str] = None) -> Dict[str, str]:
        """Generate X-Ca headers for authenticated API requests."""
        if user_token is None:
            user_token = self.session_data.get('userToken', '') if self.session_data else ''
        
        ca_timestamp = str(int(time.time() * 1000))
        ca_nonce = str(int(time.time() * 1000000) % 100000000)
        ca_signature = base64.b64encode(
            hmac.new(
                user_token.encode(), 
                params_str.encode(), 
                hashlib.sha1
            ).digest()
        ).decode()
        
        return {
            "X-Ca-Timestamp": ca_timestamp,
            "X-Ca-Sign": ca_signature,
            "X-Ca-Key": user_token,
            "X-Ca-Nonce": ca_nonce
        }
    
    @contextmanager
    def _request_budget(self, deadline):
        """Scope a deadline to this thread, including nested token discovery."""
        previous = getattr(self._request_context, "deadline", None)
        self._request_context.deadline = min(previous, deadline) if previous is not None else deadline
        try:
            yield
        finally:
            self._request_context.deadline = previous

    def _http_timeout(self, default=DEFAULT_TIMEOUT):
        deadline = getattr(self._request_context, "deadline", None)
        if deadline is None:
            return default
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise requests.Timeout("Request deadline exceeded")
        return Timeout(total=remaining, connect=min(default, remaining), read=min(default, remaining))

    @_serialized
    def _make_request(self, method: str, url: str, retry: bool = True,
                      **kwargs) -> requests.Response:
        if not retry:
            # Physical device actions must be sent at most once: if the
            # device acts but the response is lost, an automatic retry
            # would repeat the action (e.g. dispense food twice).
            # Requests follows redirects independently of the retry decorator.
            kwargs["allow_redirects"] = False
            response = self._request_once(method, url, **kwargs)
            if 300 <= response.status_code < 400:
                raise NetworkError(
                    f"Direct action returned HTTP {response.status_code} redirect. "
                    "Delivery is unknown."
                )
            return response
        return self._request_with_retry(
            method, url,
            _retry_deadline=getattr(self._request_context, "deadline", None),
            **kwargs,
        )

    @retry_on_failure(max_attempts=3, delay=1.0)
    def _request_with_retry(self, method: str, url: str, **kwargs) -> requests.Response:
        """Make HTTP request with retry logic and error handling.

        Retry classification (see utils.retry_on_failure): transport errors
        (timeout, connection) and transient server errors (502/503/504) are
        retried; other HTTP errors — including rate limiting — are raised
        immediately. A 429 response is raised as :class:`RateLimitError`
        carrying the server's ``Retry-After`` hint, never slept out here.
        """
        return self._request_once(method, url, **kwargs)

    def _request_once(self, method: str, url: str, **kwargs) -> requests.Response:
        """Send a request with the shared timeout and HTTP error handling."""
        # Never issue a request without a timeout: a hung connection would
        # otherwise block the caller (and its thread) forever.
        kwargs['timeout'] = self._http_timeout(kwargs.get('timeout', DEFAULT_TIMEOUT))
        try:
            response = self._session.request(method, url, **kwargs)
            if response.status_code == 429:
                retry_after = parse_retry_after(response)
                raise RateLimitError(
                    "Rate limited by CloudEdge API (HTTP 429)",
                    details={
                        "url": _url_without_query(url),
                        "retry_after": retry_after,
                    },
                    retry_after=retry_after,
                )
            response.raise_for_status()
            return response
        except requests.exceptions.Timeout:
            self.logger.error(f"Request timeout: {_url_without_query(url)}")
            raise  # Let retry decorator handle it
        except requests.exceptions.ConnectionError:
            self.logger.error(f"Connection error: {_url_without_query(url)}")
            raise  # Let retry decorator handle it
        except requests.exceptions.HTTPError as e:
            self.logger.error(
                f"HTTP error {e.response.status_code}: {_url_without_query(url)}"
            )
            raise  # HTTP errors are classified by the retry decorator
        except requests.exceptions.RequestException:
            self.logger.error(f"Request failed: {_url_without_query(url)}")
            raise  # Let retry decorator handle it
        
    def _remember_device_token(self, device: Dict) -> None:
        """Store the OpenAPI credentials a device-list entry carries.

        ``deviceSignature`` and its companion ``t`` are minted per listing;
        ``/openapi/device/config`` rejects requests (errid 401 "STError")
        unless both are echoed back together with ``clientid``.
        """
        signature = device.get("deviceSignature")
        expires = device.get("t")
        if not signature or not expires:
            return
        entries = {
            self._format_sn(str(raw)): {"token": signature, "t": str(expires)}
            for raw in (device.get("snNum"), device.get("deviceID"))
            if raw
        }
        with self._state_lock:
            self._device_tokens.update(entries)

    @_serialized
    def _refresh_device_tokens(self, *, force_refresh: bool = False) -> None:
        """Re-mint the per-device OpenAPI credentials by listing the devices.

        Walks the *plain* inventory (``enhance=False``): no ping-based
        status and no OpenAPI reads, because that enrichment itself needs
        these tokens — walking it here would recurse (inventory → config
        for the IP → missing token → inventory → …). Re-entrant calls from
        the same thread are ignored and retries are throttled, so a device
        the cloud lists without a signature cannot cause a request storm.
        """
        with self._state_lock:
            if self._refreshing_tokens:
                return
            now = time.monotonic()
            if not force_refresh and now - self._last_token_refresh < _TOKEN_REFRESH_THROTTLE:
                return
            self._last_token_refresh = now
            self._refreshing_tokens = True
        try:
            self._collect_all_devices(enhance=False)
        except (AuthenticationError, NetworkError, RateLimitError):
            raise
        except Exception as exc:
            self._log(f"Device list refresh failed: {_safe_exception_text(exc)}")
        finally:
            self._refreshing_tokens = False

    def _device_token_params(self, device_id: str) -> Dict[str, str]:
        """OpenAPI query parameters that authorise a call for one device."""
        with self._state_lock:
            entry = self._device_tokens.get(device_id)
            if not entry:
                # A caller may act on a device before ever listing them.
                self._log(
                    f"No OpenAPI token cached for {device_id}, refreshing device list"
                )
                self._refresh_device_tokens()
                entry = self._device_tokens.get(device_id)
            if not entry:
                return {}
            return {"token": entry["token"], "t": entry["t"],
                    "clientid": str(self.session_data.get("userID", ""))}

    def _make_openapi_request(self, path: str, action: str, params: Dict,
                              headers: Dict, retry: bool = True) -> requests.Response:
        """Check cloud errors even when HTTP succeeds; refresh rejected keys once.

        Never include the response body or signed URL in exceptions: they can
        contain credentials. A failed renewal is throttled across devices.

        The whole build→sign→send→renew cycle runs under ``_state_lock`` so
        concurrent callers cannot interleave a credential renewal between a
        signature build and its request, and two threads hitting 401 at the
        same time perform at most one renewal.
        """
        with self._state_lock:
            for attempt in range(2):
                keys = self.session_data.get("iotPlatformKeys", {})
                signature, expires = self._get_signature_for_openapi(
                    path, action, keys["accesskey"]
                )
                signed_params = {**params, "accessid": keys["accessid"],
                                 "signature": signature, "expires": expires}
                device_id = params.get("deviceid")
                if device_id:
                    signed_params.update(self._device_token_params(device_id))
                try:
                    response = self._make_request(
                        "GET", f"{self.OPENAPI_BASE_URL}{path}", headers=headers,
                        params=signed_params, timeout=DEFAULT_TIMEOUT,
                        retry=retry,
                    )
                    data = response.json()
                    if not isinstance(data, dict):
                        raise ConfigurationError("Invalid OpenAPI response format")
                    denied = str(data.get("errid")) == "401"
                except requests.exceptions.HTTPError as exc:
                    if exc.response is None or exc.response.status_code != 401:
                        raise NetworkError(
                            f"OpenAPI request failed: {_sanitize_request_exception(exc)}"
                        ) from None
                    denied = True
                except requests.exceptions.RequestException as exc:
                    raise NetworkError(
                        f"OpenAPI request failed: {_sanitize_request_exception(exc)}"
                    ) from None
                if denied:
                    now = time.monotonic()
                    last_refresh = getattr(self, "_last_openapi_auth_refresh", float("-inf"))
                    if retry and attempt == 0 and now - last_refresh >= 60:
                        self._last_openapi_auth_refresh = now
                        self._renew_openapi_credentials(device_id, last_refresh)
                        continue
                    raise AuthenticationError("OpenAPI authorization rejected (401)")
                if str(data.get("errid", 0)) != "0":
                    raise ConfigurationError("OpenAPI returned an error",
                                             details={"error_code": data.get("errid")})
                if "resultCode" in data and str(data["resultCode"]) not in ("0", "1001"):
                    raise ConfigurationError("OpenAPI returned an error",
                                             details={"error_code": data["resultCode"]})
                return response
            raise AuthenticationError("OpenAPI authorization rejected (401)")

    def _renew_openapi_credentials(
        self, rejected_device: Optional[str], last_refresh: float
    ) -> None:
        """Renew the platform keys and the device signatures after a 401.

        Device signatures expire too; a stale one is rejected with the same
        401 as stale platform credentials, so the rejected device's is
        dropped and all are minted again. The other devices keep theirs
        when the renewal cannot replace them, and a failed renewal does not
        hold back the next one: otherwise one transient error would fail
        every device's next requests as rejected credentials.
        """
        with self._state_lock:
            kept = {
                device: entry
                for device, entry in self._device_tokens.items()
                if device != rejected_device
            }
            try:
                self._fetch_iot_config(force_refresh=True)
                self._save_session_cache(self.session_data)
                self._device_tokens.clear()
                self._refresh_device_tokens(force_refresh=True)
            except Exception:
                self._last_openapi_auth_refresh = last_refresh
                raise
            finally:
                for device, entry in kept.items():
                    self._device_tokens.setdefault(device, entry)

    def _generate_timestamp(self) -> str:
        """Generate timestamp in CloudEdge format."""
        return datetime.datetime.now().astimezone().isoformat(timespec='seconds')
        
    def _generate_url_timestamp(self) -> str:
        """Generate URL-encoded timestamp."""
        return quote(self._generate_timestamp())
        
    def _get_timeout(self) -> str:
        """Get timeout timestamp for API requests (60 seconds from now)."""
        return str(int(time.time()) + 60)
        
    def _format_sn(self, sn: str) -> str:
        """Format serial number according to CloudEdge requirements."""
        if not sn:
            return ""
        if len(sn) == 9:
            return "0000000" + sn
        return sn[4:] if len(sn) > 4 else sn
        
    def _des_encode(self, password: str) -> str:
        """Encrypt password using 3DES."""
        key = "123456781234567812345678".encode('utf-8')
        iv = "01234567".encode('utf-8')
        
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, modes
            from cryptography.hazmat.primitives import padding

            try:
                from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES
            except ImportError:  # cryptography < 43
                from cryptography.hazmat.primitives.ciphers.algorithms import TripleDES

            algorithm = TripleDES(key)
            cipher = Cipher(algorithm, modes.CBC(iv))
            encryptor = cipher.encryptor()
            
            padder = padding.PKCS7(64).padder()
            padded_data = padder.update(password.encode('utf-8')) + padder.finalize()
            
            encrypted = encryptor.update(padded_data) + encryptor.finalize()
            return base64.b64encode(encrypted).decode('utf-8')
            
        except Exception as e:
            raise CloudEdgeError(f"Error during password encryption: {e}")
            
    def _aes_encode_param(self, user_account: str, api_endpoint: str, partner_id: Optional[str] = None,
                         ttid: str = "", timestamp: Optional[int] = None) -> str:
        """Encrypt userAccount using AES encryption."""
        if timestamp is None:
            timestamp = int(time.time() * 1000)
        
        if partner_id is None:
            partner_id = self.app_profile.partner_id
        key_material = f"{api_endpoint}{partner_id}{ttid}{timestamp}"
        key_b64 = base64.b64encode(key_material.encode('utf-8')).decode('utf-8')
        aes_key = key_b64[:16].encode('utf-8')
        
        try:
            from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
            from cryptography.hazmat.primitives import padding

            algorithm = algorithms.AES(aes_key)
            cipher = Cipher(algorithm, modes.CBC(aes_key))
            encryptor = cipher.encryptor()
            
            padder = padding.PKCS7(128).padder()
            padded_data = padder.update(user_account.encode('utf-8')) + padder.finalize()
            
            encrypted = encryptor.update(padded_data) + encryptor.finalize()
            return base64.b64encode(encrypted).decode('utf-8')
            
        except Exception as e:
            raise CloudEdgeError(f"Error during username encryption: {e}")
            
    def _generate_api_signature(self, params_str: str, user_token: str) -> str:
        """Generate HMAC-SHA1 signature."""
        from urllib.parse import unquote
        
        params = {}
        if params_str:
            for pair in params_str.split('&'):
                if '=' in pair:
                    key, value = pair.split('=', 1)
                    params[key] = unquote(value)
        
        sorted_keys = sorted(params.keys())
        parts = [f"{key}={params[key]}" for key in sorted_keys]
        string_to_sign = "&".join(parts)
        
        signature_bytes = hmac.new(
            user_token.encode('utf-8'),
            string_to_sign.encode('utf-8'),
            hashlib.sha1
        ).digest()
        
        return base64.b64encode(signature_bytes).decode('utf-8')
        
    def _get_signature_for_openapi(self, url_path: str, action_type: str, secret: str) -> tuple:
        """Generate signature for OpenAPI requests."""
        timeout = self._get_timeout()
        params = [
            "GET",
            "",
            "",
            timeout,
            url_path,
            action_type
        ]
        string_to_sign = "\n".join(params)
        
        signature = base64.b64encode(
            hmac.new(secret.encode('utf-8'), string_to_sign.encode('utf-8'), hashlib.sha1).digest()
        ).decode('utf-8')
        
        return signature, timeout
        
    def _cache_identity(self) -> Dict[str, Any]:
        """Account identity bound to a session cache entry (never secrets)."""
        identity = {
            "version": 2,
            "username": self.username.strip().lower(),
            "country_code": self.country_code,
        }

        # Retain version-2 caches from existing CloudEdge installations.
        if self.app_profile != CLOUDEDGE_PROFILE:
            settings = asdict(self.app_profile)
            # Older manual profiles used the default signaling version.
            if self.app_profile.p2p_app_version == CLOUDEDGE_PROFILE.p2p_app_version:
                settings.pop("p2p_app_version")
            identity["app_profile"] = settings
        return identity

    def _load_session_cache(self) -> Optional[Dict]:
        """Load session data from cache file.

        Only entries saved for this exact account (username + region) are
        reusable. Legacy caches carry no identity: they are invalidated in a
        controlled way instead of being assumed to belong to this account —
        reusing another account's token would silently act as that account.
        """
        if not os.path.exists(self.session_cache_file):
            return None

        try:
            with open(self.session_cache_file, 'r') as f:
                session_data = json.load(f)

            if not isinstance(session_data, dict):
                return None
            token = session_data.get("userToken")
            user_id = session_data.get("userID")
            if not isinstance(token, str) or not token or not isinstance(user_id, (str, int)) or not user_id:
                return None

            login_time = session_data.get("loginTime")
            if (
                not isinstance(login_time, (int, float))
                or not math.isfinite(login_time)
                or not 0 <= time.time() - login_time < 86400
            ):
                self._log("Session cache expired or has an invalid timestamp")
                return None

            identity = session_data.get("_cache_identity")
            if not isinstance(identity, dict):
                self._log("Discarding legacy session cache without account identity")
                return None
            if identity != self._cache_identity():
                self._log("Session cache belongs to a different account or region")
                return None

            return session_data
        except (json.JSONDecodeError, UnicodeDecodeError, OSError):
            self._log("Invalid or unreadable session cache file")
            return None

    def _save_session_cache(self, session_data: Dict) -> None:
        """Save session data to cache file.

        The cache contains the account session token, so it is written
        owner-only (0600) and atomically (temp file + rename) so a crash
        mid-write can never leave a truncated file behind. The saved entry
        carries the account identity so a different account sharing the
        same path can never adopt this token; the password is never stored.
        """
        cache_dir = os.path.dirname(os.path.abspath(self.session_cache_file))
        cache_name = os.path.basename(self.session_cache_file)
        tmp_path: Optional[str] = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                dir=cache_dir,
                prefix=f".{cache_name}.",
                suffix=".tmp",
            )
            with os.fdopen(fd, 'w', encoding='utf-8') as f:
                json.dump({**session_data, "_cache_identity": self._cache_identity()}, f)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp_path, 0o600)
            os.replace(tmp_path, self.session_cache_file)
        except Exception as e:
            self._log(f"Failed to save session cache: {e}")
            if tmp_path is not None:
                try:
                    os.remove(tmp_path)
                except OSError:
                    pass
            
    @_serialized
    def _discover_endpoints(self) -> None:
        """Call the global redirect API to discover the correct regional server.

        The CloudEdge mobile app calls ``/ppstrongs/redirect`` on the global
        gateway (``apis.cloudedge360.com``) **before** login.  The response
        contains the regional ``apiServer`` and ``openapi`` domain that must be
        used for the given account/country.

        On success, ``self.BASE_URL`` and ``self.OPENAPI_BASE_URL`` are set.

        Raises:
            NetworkError: If the redirect API call fails or returns an
                unexpected response and no endpoints were previously set.
        """
        import random

        timestamp = int(time.time() * 1000)
        encrypted_account = self._aes_encode_param(
            self.username, "/ppstrongs/redirect", timestamp=timestamp,
        )
        query_nonce = "".join(
            [str(random.randint(0, 9)) for _ in range(8)]
        )
        header_nonce = str(random.randint(100000, 999999))

        phone_code_bare = self.phone_code.lstrip("+")
        params = {
            "phoneType": PHONE_TYPE,
            "sourceApp": self.app_profile.source_app,
            "appVer": self.app_profile.app_version,
            "appVerCode": self.app_profile.app_version_code,
            "localTime": str(timestamp),
            "t": str(timestamp),
            "lngType": DEFAULT_LANGUAGE,
            "countryCode": self.country_code,
            "userAccount": encrypted_account,
            "phoneCode": phone_code_bare,
            "partnerId": self.app_profile.partner_id,
            "nonce": query_nonce,
        }

        # sign = MD5("GET|/ppstrongs/redirect|{timestamp}|apis.meari.com.cn")
        params["sign"] = hashlib.md5(
            f"GET|/ppstrongs/redirect|{timestamp}|apis.meari.com.cn".encode()
        ).hexdigest()

        # X-Ca-Sign: HMAC-SHA1 with CA_SECRET as key
        ca_sign_data = (
            f"api=/ppstrongs//ppstrongs/redirect"
            f"|X-Ca-Key={CA_KEY}"
            f"|X-Ca-Timestamp={timestamp}"
            f"|X-Ca-Nonce={header_nonce}"
        )
        ca_signature = base64.b64encode(
            hmac.new(CA_SECRET.encode(), ca_sign_data.encode(), hashlib.sha1).digest()
        ).decode()

        headers = {
            **DEFAULT_HEADERS,
            "X-Ca-Timestamp": str(timestamp),
            "X-Ca-Sign": ca_signature,
            "X-Ca-Key": CA_KEY,
            "X-Ca-Nonce": header_nonce,
        }

        try:
            resp = self._session.get(
                REDIRECT_URL, params=params, headers=headers, timeout=self._http_timeout(),
            )
            data = resp.json()
            if data.get("resultCode") != "1001":
                raise NetworkError(
                    f"Redirect discovery returned unexpected code: {data.get('resultCode')}"
                )

            result = data.get("result", {})
            api_server = result.get("apiServer") or result.get("gwUrl") or ""
            if api_server:
                self.BASE_URL = api_server.rstrip("/")
                self._log(f"Discovered API server: {self.BASE_URL}")

            pf_api = result.get("pfApi", {})
            openapi_domain = pf_api.get("openapi", {}).get("domain", "")
            if openapi_domain:
                self.OPENAPI_BASE_URL = openapi_domain.rstrip("/")
                self._log(f"Discovered OpenAPI server: {self.OPENAPI_BASE_URL}")

            if not self.BASE_URL:
                raise NetworkError(
                    "Redirect API did not return an apiServer"
                )

        except NetworkError:
            raise
        except Exception as exc:
            raise NetworkError(f"Endpoint discovery failed: {_safe_exception_text(exc)}") from None

    def authenticate(self, force_refresh: bool = False) -> bool:
        """
        Authenticate with CloudEdge API.

        Thread-safety: serialized with every other authenticated operation
        through the client's internal state lock. Concurrent callers cannot
        interleave logins or observe a half-updated session.

        Args:
            force_refresh: Skip the cached session and perform a fresh
                login. Use after the server rejected the cached token
                (e.g. another device logged into the account): the cache
                file on disk still looks valid but the session is dead.

        Returns:
            bool: ``True`` when this call established or reused a usable
                session. Never returns ``False``: rejected credentials and
                unreachable servers raise instead (see below).

        Raises:
            AuthenticationError: The server rejected the credentials, the
                cached token is no longer valid, or the login response was
                malformed. The previous session, if any, is left unchanged.
            NetworkError: The login or endpoint-discovery request failed
                for transport reasons (timeout, DNS, connection). Retrying
                later may succeed; this is not a credentials problem.
        """
        with self._state_lock:
            return self._authenticate_locked(force_refresh)

    def _authenticate_locked(self, force_refresh: bool) -> bool:
        # Never clear a working session during login. Authenticated API
        # readers hold the same lock, including while cached IoT keys refresh.
        cached = None if force_refresh else self._load_session_cache()
        if cached:
            self._log("Using cached session")
            # Restore discovered endpoints from cache if present
            if cached.get("apiServer"):
                self.BASE_URL = cached["apiServer"]
            if cached.get("openapiServer"):
                self.OPENAPI_BASE_URL = cached["openapiServer"]
            # Older caches may predate endpoint discovery. Keep the valid token,
            # but discover its regional URLs before making authenticated requests.
            if not self.BASE_URL or not self.OPENAPI_BASE_URL:
                self._discover_endpoints()
                cached["apiServer"] = self.BASE_URL
                cached["openapiServer"] = self.OPENAPI_BASE_URL
                self._save_session_cache(cached)
            self.session_data = cached
            self._device_tokens.clear()
            self._last_token_refresh = float("-inf")
            # Migrate caches that still contain the login's bootstrap keys.
            # The app uses the credentials decrypted from platform.signature.
            if (not cached.get("mqtt")
                    or not cached.get("iotCredentialsFromPlatform")
                    or cached.get("iotCredentialsExpireTime", 0) <= time.time()):
                try:
                    self._fetch_iot_config()
                    self._save_session_cache(cached)
                except Exception as exc:
                    self._log(f"IoT config fetch failed (non-fatal): {exc}")
            return True

        # Discover the correct regional endpoints before login
        self._discover_endpoints()

        self._log("Performing CloudEdge login...")
        
        # Encrypt credentials
        timestamp = int(time.time() * 1000)
        try:
            encrypted_username = self._aes_encode_param(
                self.username, "/meari/app/login", timestamp=timestamp
            )
            encrypted_password = self._des_encode(self.password)
        except Exception as e:
            raise AuthenticationError(f"Failed to encrypt credentials: {e}")
            
        # Generate headers
        ca_timestamp = str(timestamp)
        ca_nonce = str(int(time.time() * 1000000) % 100000000)
        ca_key = CA_KEY
        # The app sends the dialling prefix without the leading "+"
        phone_code_bare = self.phone_code.lstrip("+")
        
        login_data = {
            "phoneType": PHONE_TYPE,
            "sourceApp": self.app_profile.source_app,
            "appVer": self.app_profile.app_version,
            "iotType": IOT_TYPE,
            "equipmentNo": " ",
            "appVerCode": self.app_profile.app_version_code,
            "localTime": timestamp,
            "password": encrypted_password,
            "t": timestamp,
            "lngType": DEFAULT_LANGUAGE,
            "countryCode": self.country_code,
            "userAccount": encrypted_username,
            "encryStatus": "1",
            "phoneCode": phone_code_bare
        }

        # The signature covers the form fields in the order they are sent,
        # unencoded.
        ca_sign_data = "&".join(f"{key}={value}" for key, value in login_data.items())
        ca_signature = base64.b64encode(
            hmac.new(ca_key.encode(), ca_sign_data.encode(), hashlib.sha1).digest()
        ).decode()

        headers = {
            "Accept-Language": "en-US,en;q=0.8",
            "User-Agent": "Mozilla/5.0 (Linux; U; Android 10; en-us; Android SDK built for arm64 Build/QSR1.211112.002) AppleWebKit/533.1 (KHTML, like Gecko) Version/5.0 Mobile Safari/533.1",
            "X-Ca-Timestamp": ca_timestamp,
            "X-Ca-Sign": ca_signature,
            "X-Ca-Key": ca_key,
            "X-Ca-Nonce": ca_nonce,
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept-Encoding": "gzip, deflate, br"
        }
        
        try:
            response = self._session.post(
                f"{self.BASE_URL}/meari/app/login", 
                headers=headers, 
                data=login_data,
                timeout=self._http_timeout(30)
            )
            if response.status_code == 401:
                raise AuthenticationError(
                    "Login authorization rejected (HTTP 401)",
                    details={"error_code": 401},
                )
            response.raise_for_status()
            response_data = response.json()
            
            if response_data.get("resultCode") == "1001":
                self._log("Authentication successful!")
                
                result = response_data.get("result", {})
                user_token = result.get("userToken")
                user_id = result.get("userID")
                
                if not user_token or not user_id:
                    raise AuthenticationError(
                        "Missing user token or ID in response",
                        details={"error_code": response_data.get("resultCode")},
                    )
                
                # Extract IoT platform keys if available
                iot_platform_keys = {}
                if 'iot' in result and 'pfKey' in result['iot']:
                    iot_platform_keys = result['iot']['pfKey']
                
                self.session_data = {
                    "userToken": user_token,
                    "userID": user_id,
                    "caKey": ca_key,
                    "loginTime": int(time.time()),
                    "apiServer": self.BASE_URL,
                    "openapiServer": self.OPENAPI_BASE_URL,
                    "iotPlatformKeys": iot_platform_keys,
                }
                self._device_tokens.clear()
                self._last_token_refresh = float("-inf")
                self._last_openapi_auth_refresh = float("-inf")

                # Fetch MQTT / IoT platform config (host, port, mqtt signature)
                try:
                    self._fetch_iot_config()
                except Exception as exc:
                    self._log(f"IoT config fetch failed (non-fatal): {exc}")

                self._save_session_cache(self.session_data)
                return True
            else:
                error_msg = response_data.get('resultMsg', 'Unknown error')
                error_code = response_data.get('resultCode', 'unknown')
                raise AuthenticationError(
                    f"Login failed: {error_msg}",
                    details={"error_code": error_code, "message": error_msg}
                )
                
        except requests.exceptions.RequestException as e:
            # Never chain the raw request exception: its text (and traceback)
            # would print the signed login URL.
            raise NetworkError(
                f"Login request failed: {_sanitize_request_exception(e)}"
            ) from None
        except json.JSONDecodeError:
            raise AuthenticationError("Failed to parse login response")
            
    @staticmethod
    def _aes_cbc_decrypt(ciphertext_b64: str, key_str: str) -> str:
        """AES-CBC decrypt (key == IV, PKCS7 padding).

        Uses PyCryptodome when available (more lenient on padding edge cases
        found in Meari responses), falls back to ``cryptography``.
        """
        key = key_str.encode("utf-8")
        pad_len = 4 - len(ciphertext_b64) % 4 if len(ciphertext_b64) % 4 else 0
        ct = base64.b64decode(ciphertext_b64 + "=" * pad_len)

        try:
            from Crypto.Cipher import AES
            from Crypto.Util.Padding import unpad
            cipher = AES.new(key, AES.MODE_CBC, key)
            return unpad(cipher.decrypt(ct), AES.block_size).decode("utf-8")
        except ImportError:
            from cryptography.hazmat.primitives.ciphers import (
                Cipher, algorithms, modes,
            )
            from cryptography.hazmat.primitives import padding
            cipher = Cipher(algorithms.AES(key), modes.CBC(key))
            decryptor = cipher.decryptor()
            padded = decryptor.update(ct) + decryptor.finalize()
            unpadder = padding.PKCS7(128).unpadder()
            return (unpadder.update(padded) + unpadder.finalize()).decode("utf-8")

    @_serialized
    def _fetch_iot_config(self, force_refresh: bool = False) -> None:
        """Fetch MQTT and OpenAPI config from ``/v2/app/config/pf/init``.

        Decrypts the platform signature to obtain the real ``access_id`` and
        ``access_key`` required by the MQTT broker.  Stores results in
        ``self.session_data["mqtt"]``.

        Only a config with usable credentials is published: when the
        platform signature cannot be decrypted, an existing config of this
        same session is kept (unless its credentials are known to be
        expired) instead of being overwritten with empty values that would
        make an MQTT listener retry forever with a blank username.

        Called automatically after a successful :meth:`authenticate`.
        """
        if not self.session_data:
            return
        with self._state_lock:
            self._last_iot_config_fetch = time.monotonic()
            user_token = self.session_data["userToken"]
            user_id = self.session_data["userID"]
            ts = int(time.time() * 1000)

            params = {
                'appVer': self.app_profile.app_version, 'appVerCode': self.app_profile.app_version_code,
                'lngType': DEFAULT_LANGUAGE, 'phoneType': PHONE_TYPE,
                'sdkVer': SDK_VERSION, 'sourceApp': self.app_profile.source_app,
                'countryCode': self.country_code,
                'phoneCode': self.phone_code,
                'iotType': IOT_TYPE,
                'signatureMethod': 'HMAC-SHA1', 'signatureVersion': '1.0',
                'signatureNonce': str(ts),
                't': str(ts), 'timestamp': str(ts),
                'userID': str(user_id),
            }
            if force_refresh:
                params['refresh'] = '1'
            sorted_keys = sorted(params.keys())
            content = "&".join(f"{k}={params[k]}" for k in sorted_keys)
            params['signature'] = base64.b64encode(
                hmac.new(user_token.encode(), content.encode(), hashlib.sha1).digest()
            ).decode()

            xca_headers = self._generate_xca_headers(
                f"api=/ppstrongs/v2/app/config/pf/init"
                f"|X-Ca-Key={user_token}"
                f"|X-Ca-Timestamp={str(ts)}"
                f"|X-Ca-Nonce={str(ts % 100000000)}",
                user_token,
            )

            try:
                resp = self._session.get(
                    f"{self.BASE_URL}/v2/app/config/pf/init",
                    params=params,
                    headers={**DEFAULT_HEADERS, **xca_headers},
                    timeout=self._http_timeout(),
                )
                data = resp.json()
                if data.get("resultCode") != "1001":
                    self._log(f"IoT config response: {data.get('resultCode')}")
                    _raise_if_session_rejected(data)
                    return

                pf = data.get("result", {}).get("pfApi", {})

                # ── Decrypt platform signature to get real access_id/key ─────
                #
                # The MQTT broker authenticates with the *decrypted* access_id
                # (not the raw "mearicloud" value from the login response).
                # Key derivation: base64(userID + PARTNER_ID + TTID + expireTime)[:16]
                TTID = "a"

                access_id = ""
                access_key = ""
                platform = pf.get("platform", {})
                plat_sig = platform.get("signature", "")
                expire_time = str(platform.get("expireTime", ""))

                if plat_sig and expire_time:
                    try:
                        key_raw = f"{user_id}{self.app_profile.partner_id}{TTID}{expire_time}"
                        key16 = base64.b64encode(key_raw.encode()).decode().rstrip("=")[:16]
                        decrypted = self._aes_cbc_decrypt(plat_sig, key16)
                        info_b64 = decrypted.split("-")[0]
                        pad = 4 - len(info_b64) % 4 if len(info_b64) % 4 else 0
                        info_json = base64.b64decode(info_b64 + "=" * pad).decode()
                        info = json.loads(info_json)
                        access_id = info.get("accessid", "")
                        access_key = info.get("accesskey", "")
                        self._log("Platform credentials decrypted")
                    except Exception as exc:
                        self._log(f"Platform signature decryption failed: {exc}")

                if not (access_id and access_key):
                    # Do not overwrite a usable config of this same session
                    # with empty credentials. Credentials known to be expired
                    # belong to a dead platform session: drop them so the
                    # next authenticate() refetches instead of half-working.
                    existing = self.session_data.get("mqtt") or {}
                    expired = (
                        self.session_data.get("iotCredentialsExpireTime", 0)
                        <= time.time()
                    )
                    if expired or not existing.get("mqtt_access_id"):
                        self.session_data.pop("mqtt", None)
                    self._log("MQTT credentials unavailable after platform fetch")
                    return

                self.session_data["iotPlatformKeys"] = {
                    **self.session_data.get("iotPlatformKeys", {}),
                    "accessid": access_id,
                    "accesskey": access_key,
                }
                self.session_data["iotCredentialsFromPlatform"] = True
                self.session_data["iotCredentialsExpireTime"] = int(expire_time) / 1000

                mqtt_cfg = pf.get("mqtt", {})
                self.session_data["mqtt"] = {
                    "mqtt_host": mqtt_cfg.get("host", ""),
                    "mqtt_port": int(mqtt_cfg.get("port", 1883)),
                    "mqtt_signature": pf.get("mqttSignature", ""),
                    "mqtt_access_id": access_id,
                    "mqtt_access_key": access_key,
                }
                self._log(
                    f"MQTT config: {self.session_data['mqtt']['mqtt_host']}"
                    f":{self.session_data['mqtt']['mqtt_port']}"
                )
            except AuthenticationError:
                raise
            except Exception as exc:
                self._log(f"Failed to fetch IoT config: {_safe_exception_text(exc)}")

    def get_mqtt_config(self) -> Optional[Dict[str, Any]]:
        """Return MQTT connection parameters, or ``None`` if unavailable.

        A configuration is only returned when it is actually usable: host,
        username (``mqtt_access_id``) and password (``mqtt_signature``) must
        all be present. Callers must treat ``None`` as "MQTT unavailable"
        and retry on a later refresh, never start a listener with blank
        credentials.

        The returned dict contains:

        * ``mqtt_host`` (str)
        * ``mqtt_port`` (int)
        * ``mqtt_signature`` (str) — password for the MQTT broker
        * ``mqtt_access_id`` (str) — username for the MQTT broker
        * ``user_id`` (int | str) — used in the topic path

        Call :meth:`authenticate` first.
        """
        with self._state_lock:
            if not self.session_data:
                return None
            expiry = self.session_data.get("iotCredentialsExpireTime")
            if expiry is not None and expiry <= time.time():
                return None
            mqtt = self.session_data.get("mqtt")
            if not mqtt or not mqtt.get("mqtt_host"):
                return None
            if not mqtt.get("mqtt_access_id") or not mqtt.get("mqtt_signature"):
                return None
            return {
                **mqtt,
                "user_id": self.session_data.get("userID"),
            }

    @_serialized
    def refresh_mqtt_config(self) -> Optional[Dict[str, Any]]:
        """Recover unavailable/expired MQTT credentials without a new login.

        At most one platform fetch per 60 seconds (including failed attempts).
        Call from a worker: unlike get_mqtt_config(), this may perform I/O.
        """
        config = self.get_mqtt_config()
        if config or not self.session_data:
            return config
        if time.monotonic() - self._last_iot_config_fetch >= _MQTT_REFRESH_THROTTLE:
            self._fetch_iot_config(force_refresh=True)
            self._save_session_cache(self.session_data)
        return self.get_mqtt_config()

    def _generate_device_body(self, extra_params: Optional[Dict] = None) -> Dict:
        """Generate device body for API requests."""
        if not self.session_data:
            raise AuthenticationError("Not authenticated")
            
        body = {
            'appVer': self.app_profile.app_version,
            'appVerCode': self.app_profile.app_version_code,
            'lngType': DEFAULT_LANGUAGE,
            'phoneType': PHONE_TYPE,
            'sdkVer': SDK_VERSION,
            'sourceApp': self.app_profile.source_app,
            'userID': self.session_data['userID'],
            'userToken': self.session_data['userToken']
        }
        
        if extra_params:
            body.update(extra_params)
            
        return body
    
    @_serialized
    def get_homes(self) -> List[Dict]:
        """
        Get list of homes associated with the account.
        
        Returns:
            List[Dict]: List of home information dictionaries
            
        Raises:
            AuthenticationError: If not authenticated
            NetworkError: If network request fails
        """
        if not self.session_data:
            raise AuthenticationError("Not authenticated - call authenticate() first")
            
        self._log("Getting homes from API...")
        
        timestamp = self._generate_url_timestamp()
        nonce = int(time.time())
        
        params_str = (
            f"appVer={self.app_profile.app_version}&appVerCode={self.app_profile.app_version_code}&"
            f"lngType={DEFAULT_LANGUAGE}&phoneType={PHONE_TYPE}&"
            f"signatureMethod=HMAC-SHA1&signatureNonce={nonce}&"
            f"signatureVersion=1.0&sourceApp={self.app_profile.source_app}&timestamp={timestamp}&"
            f"userID={self.session_data['userID']}"
        )
        
        signature = self._generate_api_signature(params_str, self.session_data['userToken'])
        if not signature:
            raise CloudEdgeError("Failed to generate signature for home list")
            
        signature_encoded = quote(signature)
        
        url = f"{self.BASE_URL}/v1/app/home/list?{params_str}&signature={signature_encoded}"
        
        # Generate X-Ca headers for authenticated requests
        xca_headers = self._generate_xca_headers(params_str, self.session_data['userToken'])
        
        headers = {
            "Accept-Language": "en-US,en;q=0.8",
            "User-Agent": "Mozilla/5.0 (Linux; U; Android 10; en-us; Android SDK built for arm64 Build/QSR1.211112.002) AppleWebKit/533.1 (KHTML, like Gecko) Version/5.0 Mobile Safari/533.1",
            "Accept-Encoding": "gzip, deflate, br"
        }
        headers.update(xca_headers)
        
        try:
            response = self._make_request('GET', url, headers=headers, timeout=DEFAULT_TIMEOUT)
            response_data = response.json()
            
            result_code = response_data.get("resultCode")
            self._log(f"Result code: {result_code}, type: {type(result_code)}")
            
            if response_data.get("resultCode") == "1001":
                self._log("Homes retrieved successfully!")
                
                homes = []
                home_list = response_data.get('result', {}).get('homes', [])
                
                for home in home_list:
                    rooms = home.get('rooms', [])
                    device_count = sum(len(room.get('devices', [])) for room in rooms)
                    
                    homes.append({
                        'home_id': home.get('homeID'),
                        'name': home.get('homeName') or 'Unnamed',
                        'owner': home.get('owner'),
                        'rooms': len(rooms),
                        'device_count': device_count
                    })
                    
                return homes
            else:
                error_msg = response_data.get('resultMsg', 'Unknown error')
                error_code = response_data.get('resultCode', 'unknown')
                self._log(f"API error - Code: {error_code}, Message: {error_msg}")
                _raise_if_session_rejected(response_data)
                raise CloudEdgeError(
                    f"Failed to retrieve homes: {error_msg} (Code: {error_code})",
                    details={"error_code": error_code, "message": error_msg}
                )

        except requests.exceptions.RequestException as e:
            raise NetworkError(
                f"Home list request failed: {_sanitize_request_exception(e)}"
            ) from None
        except json.JSONDecodeError:
            raise CloudEdgeError("Failed to parse home list response")
            
    @_serialized
    def get_devices_by_home(self, home_id: str, enhance: bool = True) -> List[Dict]:
        """
        Get list of devices in a specific home.

        Args:
            home_id (str): Home ID to get devices from
            enhance (bool): Apply ping-based status enhancement. Internal
                token refreshes pass ``False`` because the enhancement
                itself needs the OpenAPI tokens this inventory mints
                (see :meth:`_refresh_device_tokens`).

        Returns:
            List[Dict]: List of device information dictionaries

        Raises:
            AuthenticationError: If not authenticated
            NetworkError: If network request fails
        """
        if not self.session_data:
            raise AuthenticationError("Not authenticated - call authenticate() first")
            
        self._log(f"Getting devices from home {home_id}...")
        
        timestamp = self._generate_url_timestamp()
        nonce = int(time.time())
        
        params_str = (
            f"appVer={self.app_profile.app_version}&appVerCode={self.app_profile.app_version_code}&homeID={home_id}&"
            f"lngType={DEFAULT_LANGUAGE}&phoneType={PHONE_TYPE}&"
            f"signatureMethod=HMAC-SHA1&signatureNonce={nonce}&"
            f"signatureVersion=1.0&sourceApp={self.app_profile.source_app}&timestamp={timestamp}&"
            f"userID={self.session_data['userID']}"
        )
        
        signature = self._generate_api_signature(params_str, self.session_data['userToken'])
        if not signature:
            raise CloudEdgeError("Failed to generate signature for device list")
            
        signature_encoded = quote(signature)
        
        url = f"{self.BASE_URL}/v1/app/home/join/device/list?{params_str}&signature={signature_encoded}"
        
        # Generate X-Ca headers for authenticated requests
        xca_headers = self._generate_xca_headers(params_str, self.session_data['userToken'])
        
        headers = {
            "Accept-Language": "en-US,en;q=0.8",
            "User-Agent": "Mozilla/5.0 (Linux; U; Android 10; en-us; Android SDK built for arm64 Build/QSR1.211112.002) AppleWebKit/533.1 (KHTML, like Gecko) Version/5.0 Mobile Safari/533.1",
            "Accept-Encoding": "gzip, deflate, br"
        }
        headers.update(xca_headers)
        
        try:
            response = self._make_request('GET', url, headers=headers, timeout=DEFAULT_TIMEOUT)
            response_data = response.json()
            
            if response_data.get("resultCode") in ["1001", "1107"]:
                self._log("Home devices retrieved successfully!")
                
                devices = []
                device_types = ['snap', 'nvr', 'ipc', 'chime', 'doorbell']
                
                for device_type in device_types:
                    if device_type in response_data:
                        device_list = _read_device_list(response_data, device_type)
                        if device_list:
                            for device in device_list:
                                type_str, icon_url = _human_type_and_icon_url(
                                    device, list_category=device_type
                                )
                                device_dict = {
                                    'device_id': device.get('deviceID'),
                                    'serial_number': device.get('snNum'),
                                    'name': device.get('deviceName', 'Unnamed'),
                                    'type': type_str,
                                    'type_id': device.get('devTypeID'),
                                    'host_key': device.get('hostKey'),
                                    'online': device.get('devStatus') == 1,  # Store original API status
                                    'home_id': home_id,
                                    'device_icon_url': icon_url,
                                    **_extract_app_streaming_metadata(device),
                                }
                                self._remember_device_token(device)

                                # Get enhanced online status
                                if enhance:
                                    device_dict['online'] = self._get_enhanced_device_status(device_dict)

                                devices.append(device_dict)
                                
                return devices
            else:
                error_msg = response_data.get('resultMsg', 'Unknown error')
                error_code = response_data.get('resultCode', 'unknown')
                _raise_if_session_rejected(response_data)
                raise CloudEdgeError(
                    f"Failed to retrieve home devices: {error_msg} (Code: {error_code})",
                    details={"error_code": error_code, "message": error_msg, "home_id": home_id}
                )
                
        except requests.exceptions.RequestException as e:
            raise NetworkError(
                f"Home device list request failed: {_sanitize_request_exception(e)}"
            ) from None
        except json.JSONDecodeError:
            raise CloudEdgeError("Failed to parse home device list response")
            
    def get_all_devices(self) -> List[Dict]:
        """
        Get all devices from all homes associated with the account.

        Kept as an alias of :meth:`get_devices` so existing callers keep
        working; both now return the same complete inventory.

        Returns:
            List[Dict]: List of all device information dictionaries

        Raises:
            AuthenticationError: If not authenticated
            NetworkError: If network request fails
        """
        return self.get_devices()

    def get_devices(self, home_id: Optional[str] = None) -> List[Dict]:
        """
        Get list of devices associated with the account.

        Without ``home_id`` this returns the **union** of both inventories the
        cloud exposes, because neither one is complete on its own:

        * ``/v1/app/home/join/device/list`` per joined home — the only source for
          homes the account was invited to (``owner`` is False). This is what
          the CloudEdge app itself calls.
        * ``/ppstrongs/getDevice.action`` — the only source for devices the
          account owns directly. The join endpoint is not valid for an
          owner's home and can reject it with result code 1106 or 1107.

        Args:
            home_id (Optional[str]): Specific home ID to get devices from.
                                   If None, every home plus the owned devices
                                   are collected and de-duplicated.

        Returns:
            List[Dict]: List of device information dictionaries

        Raises:
            AuthenticationError: If not authenticated
            NetworkError: If network request fails
        """
        if not self.session_data:
            raise AuthenticationError("Not authenticated - call authenticate() first")

        # If home_id is specified, use home-based API
        if home_id:
            return self.get_devices_by_home(home_id)

        return self._collect_all_devices(enhance=True)

    @_serialized
    def _collect_all_devices(self, enhance: bool = True) -> List[Dict]:
        """Merge the per-home and owned-device inventories.

        Never returns a partial inventory: a caller that drops devices it
        cannot see (Home Assistant removes their entities and stops their
        streams) must not act on an API failure. Failures of either
        inventory therefore propagate even when the other one already
        answered: transport errors, rate limiting, rejected sessions,
        unknown result codes and malformed replies alike. The only
        exception is an explicit sign that the legacy owned-device endpoint
        no longer exists (HTTP 404/410, raised as :class:`CloudEdgeError`
        with ``details["endpoint_unavailable"]``): once the homes listed at
        least one device it is logged instead of raised, so the endpoint
        going away cannot take the whole inventory down with it.
        """
        devices: List[Dict] = []
        seen = set()

        def _add(items: List[Dict]) -> None:
            for device in items:
                key = device.get('serial_number') or device.get('device_id')
                if key is None or key in seen:
                    continue
                seen.add(key)
                devices.append(device)

        homes = self.get_homes()
        self._log(f"Collecting devices from {len(homes)} home(s)")
        for home in homes:
            # Like the app, query the join endpoint only for homes we joined.
            # Owned devices are collected below via getDevice.action. An
            # owner's empty default home can reject the join request (1106),
            # which must not prevent discovery of the account's shared cameras.
            if home.get('owner') is True:
                continue
            try:
                _add(self.get_devices_by_home(home['home_id'], enhance=enhance))
            except AuthenticationError:
                raise
            except (NetworkError, RateLimitError):
                # Transient: fail the refresh rather than risk a partial list.
                raise
            except Exception as e:
                raise CloudEdgeError(
                    f"Failed to get devices from home '{home['name']}': {e}"
                ) from e

        try:
            _add(self._get_owned_devices(enhance=enhance))
        except CloudEdgeError as e:
            # Anything but the explicit endpoint-gone signal (an unknown
            # resultCode included) must not present a partial inventory as
            # complete: consumers would drop the owned cameras they cannot
            # see. Fail the refresh so callers keep their previous data.
            if not (devices and e.details.get("endpoint_unavailable")):
                raise
            self._log(f"Owned-device endpoint unavailable, using home inventory only: {e}")

        self._log(f"Collected {len(devices)} device(s) in total")
        return devices

    @_serialized
    def _get_owned_devices(self, enhance: bool = True) -> List[Dict]:
        """Devices the account owns, via the legacy ``getDevice.action`` API.

        ``enhance=False`` skips the ping-based status enrichment (used by
        :meth:`_refresh_device_tokens`, whose enrichment would recurse).
        """
        if not self.session_data:
            raise AuthenticationError("Not authenticated - call authenticate() first")

        self._log("Getting devices from API...")
        
        device_body = self._generate_device_body()
        
        headers = {
            "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept-Encoding": "gzip, deflate, br",
            "User-Agent": "Mozilla/5.0 (Linux; U; Android 10; en-us; Android SDK built for arm64 Build/QSR1.211112.002) AppleWebKit/533.1 (KHTML, like Gecko) Version/5.0 Mobile Safari/533.1",
            "Accept-Language": "en-US,en;q=1"
        }
        
        try:
            response = self._make_request(
                'POST',
                f"{self.BASE_URL}/ppstrongs/getDevice.action",
                headers=headers, 
                data=device_body,
                timeout=DEFAULT_TIMEOUT
            )
            response_data = response.json()
            if not isinstance(response_data, dict):
                raise CloudEdgeError("Invalid device list response format")
            
            if response_data.get("resultCode") == "1001":
                self._log("Devices retrieved successfully!")
                
                # Debug: log the response shape only. Every device entry
                # carries hostKey, device signatures, p2pInit and
                # shareAccessSign.
                if self.debug:
                    self._log(f"API Response structure: {_payload_shape(response_data)}")
                
                device_types = ['nvr', 'ipc', 'chime', 'doorbell', 'snap']
                standardized_devices = []

                # Modern API: devices grouped by category key
                for device_type in device_types:
                    device_list = _read_device_list(response_data, device_type)
                    if not device_list:
                        continue
                    self._log(f"Found {len(device_list)} devices under '{device_type}' key")
                    for device in device_list:
                        type_str, icon_url = _human_type_and_icon_url(
                            device, list_category=device_type
                        )
                        device_dict = {
                            'device_id': device.get('deviceID'),
                            'serial_number': device.get('snNum'),
                            'name': device.get('deviceName', 'Unnamed'),
                            'type': type_str,
                            'type_id': device.get('devTypeID'),
                            'host_key': device.get('hostKey'),
                            'online': device.get('onLine') == 1,
                            'device_icon_url': icon_url,
                            **_extract_app_streaming_metadata(device),
                        }
                        self._remember_device_token(device)
                        if enhance:
                            device_dict['online'] = self._get_enhanced_device_status(device_dict)
                        standardized_devices.append(device_dict)

                # Older API fallback: devices under result.deviceList
                if not standardized_devices:
                    result = response_data.get("result") or {}
                    if not isinstance(result, dict):
                        raise CloudEdgeError("Invalid device list response format")
                    fallback_list = _read_device_list(result, "deviceList")
                    if fallback_list:
                        self._log(f"Found {len(fallback_list)} devices under 'result.deviceList' key")
                        for device in fallback_list:
                            type_str, icon_url = _human_type_and_icon_url(
                                device, list_category=None
                            )
                            device_dict = {
                                'device_id': device.get('deviceID'),
                                'serial_number': device.get('snNum'),
                                'name': device.get('deviceName', 'Unnamed'),
                                'type': type_str,
                                'type_id': device.get('devTypeID'),
                                'host_key': device.get('hostKey'),
                                'online': device.get('onLine') == 1,
                                'device_icon_url': icon_url,
                                **_extract_app_streaming_metadata(device),
                            }
                            self._remember_device_token(device)
                            if enhance:
                                device_dict['online'] = self._get_enhanced_device_status(device_dict)
                            standardized_devices.append(device_dict)

                return standardized_devices
            else:
                error_msg = response_data.get('resultMsg', 'Unknown error')
                error_code = response_data.get('resultCode', 'unknown')
                _raise_if_session_rejected(response_data)
                raise CloudEdgeError(
                    f"Failed to retrieve devices: {error_msg}",
                    details={"error_code": error_code, "message": error_msg}
                )
                
        except requests.exceptions.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status in (404, 410):
                # The legacy endpoint itself is gone: the one failure the
                # merged inventory may tolerate (see _collect_all_devices).
                raise CloudEdgeError(
                    f"Owned-device endpoint unavailable: {_sanitize_request_exception(e)}",
                    details={"endpoint_unavailable": True, "status_code": status},
                ) from None
            raise NetworkError(
                f"Device list request failed: {_sanitize_request_exception(e)}"
            ) from None
        except requests.exceptions.RequestException as e:
            raise NetworkError(
                f"Device list request failed: {_sanitize_request_exception(e)}"
            ) from None
        except json.JSONDecodeError:
            raise CloudEdgeError("Failed to parse device list response")
            
    @_serialized
    def get_device_status(self, device_id: str) -> Dict:
        """
        Get online status for a specific device.

        Args:
            device_id (str): Device ID

        Returns:
            Dict: Device status information (``online``, ``last_seen``).
                Never returns ``None``: failures raise.

        Raises:
            AuthenticationError: If not authenticated
            NetworkError: If network request fails
            CloudEdgeError: If the API rejects the request or the response
                cannot be parsed
        """
        if not self.session_data:
            raise AuthenticationError("Not authenticated - call authenticate() first")
            
        self._log(f"Getting device status for ID: {device_id}")
        
        device_body = self._generate_device_body({'deviceID': device_id})
        
        headers = {
            "Accept": "*/*",
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept-Encoding": "gzip, deflate, br",
            "User-Agent": "Mozilla/5.0 (Linux; U; Android 10; en-us; Android SDK built for arm64 Build/QSR1.211112.002) AppleWebKit/533.1 (KHTML, like Gecko) Version/5.0 Mobile Safari/533.1",
        }
        
        try:
            response = self._make_request(
                'POST',
                f"{self.BASE_URL}/ppstrongs/getDeviceOnLine.action",
                headers=headers, 
                data=device_body,
                timeout=DEFAULT_TIMEOUT
            )
            response_data = response.json()
            
            if response_data.get("resultCode") == "1001":
                result = response_data.get("result", {})
                return {
                    'online': result.get('onLine') == 1,
                    'last_seen': result.get('lastOnLineTime')
                }
            else:
                error_msg = response_data.get('resultMsg', 'Unknown error')
                error_code = response_data.get('resultCode', 'unknown')
                self._log(f"Failed to get device status: {error_msg}")
                _raise_if_session_rejected(response_data)
                raise CloudEdgeError(
                    f"Failed to get device status: {error_msg}",
                    details={"error_code": error_code, "device_id": device_id}
                )
                
        except requests.exceptions.RequestException as e:
            raise NetworkError(
                f"Device status request failed: {_sanitize_request_exception(e)}"
            ) from None
        except json.JSONDecodeError:
            raise CloudEdgeError("Failed to parse device status response")

    @_serialized
    def get_device_online_status(self, serial_number: str) -> str:
        """Query the precise online state of a device via OpenAPI.

        Unlike :meth:`get_device_status` (which uses a legacy endpoint and
        only distinguishes online/offline), this method calls
        ``/openapi/device/status`` and can distinguish three states:

        * ``"online"``   – camera is awake and reachable
        * ``"dormancy"`` – battery camera is asleep (must be woken before commands)
        * ``"offline"``  – camera is unreachable

        Use the module-level constants :data:`DEVICE_STATUS_ONLINE`,
        :data:`DEVICE_STATUS_DORMANCY`, :data:`DEVICE_STATUS_OFFLINE` for
        comparisons.

        Args:
            serial_number (str): Device serial number (snNum).

        Returns:
            str: ``"online"``, ``"dormancy"``, ``"offline"``, or ``"unknown"``.

        Raises:
            AuthenticationError: If not authenticated.
            NetworkError: If the HTTP request fails.
        """
        if not self.session_data:
            raise AuthenticationError("Not authenticated - call authenticate() first")

        iot_keys = self.session_data.get('iotPlatformKeys', {})
        if not iot_keys or 'accessid' not in iot_keys or 'accesskey' not in iot_keys:
            self._log("No OpenAPI credentials — cannot query dormancy status")
            return "unknown"

        formatted_sn = self._format_sn(serial_number)

        params = {
            'action': 'query',
            'deviceid': formatted_sn,
        }
        headers = {
            "Accept": "*/*",
            "User-Agent": DEFAULT_HEADERS['User-Agent'],
        }

        try:
            response = self._make_openapi_request(
                "/openapi/device/status", "query", params, headers,
            )
            data = response.json()
            status = data.get('status', 'unknown')
            self._log(f"Device {serial_number} online status: {status}")
            return status
        except requests.exceptions.RequestException as e:
            raise NetworkError(
                f"Device status request failed: {_sanitize_request_exception(e)}"
            ) from None
        except json.JSONDecodeError:
            raise CloudEdgeError("Failed to parse device status response")

    def _signed_bell_wake_body(self, device_id: Union[int, str]) -> Dict[str, str]:
        """Sign the app wake form with the session token, keeping it out of the body."""
        ts = str(int(time.time() * 1000))
        params = {
            "appVer": self.app_profile.app_version, "appVerCode": self.app_profile.app_version_code,
            "lngType": DEFAULT_LANGUAGE, "phoneType": PHONE_TYPE, "sourceApp": self.app_profile.source_app,
            "countryCode": self.country_code, "phoneCode": self.phone_code,
            "userID": str(self.session_data["userID"]), "deviceID": str(device_id),
            "signatureMethod": "HMAC-SHA1", "signatureVersion": "1.0",
            "signatureNonce": ts, "t": ts, "timestamp": self._generate_timestamp(),
        }
        content = "&".join(f"{key}={value}" for key, value in params.items())
        params["signature"] = self._generate_api_signature(content, self.session_data["userToken"])
        return params

    @_serialized
    def wake_device(
        self,
        serial_number: str,
        device_id: Optional[Union[int, str]] = None,
    ) -> bool:
        """Send a wake signal to a dormant battery camera.

        Uses two independent mechanisms for reliability:

        1. **OpenAPI** ``/openapi/device/awaken`` — cloud-to-camera push via
           the IoT platform (requires OpenAPI credentials).
        2. **REST** ``/v1/app/bell/remote/wake`` — signed bell/doorbell wake
           signal (requires *device_id*).

        Both methods are attempted; success is reported if at least one
        succeeds.  Call :meth:`wait_for_online` or :meth:`ensure_online`
        afterwards to confirm the camera has woken.

        Args:
            serial_number (str): Device serial number (snNum).
            device_id (int | str | None): Numeric device ID (deviceID).
                Optional but recommended — without it only method 1 is used.

        Returns:
            bool: ``True`` if at least one wake method succeeded.

        Raises:
            AuthenticationError: If not authenticated.
        """
        if not self.session_data:
            raise AuthenticationError("Not authenticated - call authenticate() first")

        success = False

        # Method 1 — OpenAPI /openapi/device/awaken
        iot_keys = self.session_data.get('iotPlatformKeys', {})
        if iot_keys and 'accessid' in iot_keys and 'accesskey' in iot_keys:
            try:
                formatted_sn = self._format_sn(serial_number)
                sid = (formatted_sn + str(int(time.time() * 1000)))[:30]

                params = {
                    'action': 'set',
                    'deviceid': formatted_sn,
                    'sid': sid,
                }
                headers = {
                    "Accept": "*/*",
                    "User-Agent": DEFAULT_HEADERS['User-Agent'],
                }
                response = self._make_openapi_request(
                    "/openapi/device/awaken", "set", params, headers,
                )
                if response.status_code == 200:
                    self._log(f"OpenAPI wake sent for {serial_number}")
                    success = True
            except Exception as e:
                self._log(f"OpenAPI wake failed: {e}")

        # Method 2 — /v1/app/bell/remote/wake (requires device_id)
        if device_id is not None:
            try:
                headers = {
                    "Accept": "*/*",
                    "Content-Type": "application/x-www-form-urlencoded",
                    "User-Agent": DEFAULT_HEADERS['User-Agent'],
                }
                # Use the same signed form for all sessions. The login uses
                # CA_KEY even when a caller did not persist it in the cache.
                ca_key = self.session_data.get("caKey") or CA_KEY
                device_body = self._signed_bell_wake_body(device_id)
                headers.update(self._generate_xca_headers(user_token=ca_key))
                response = self._make_request(
                    'POST',
                    f"{self.BASE_URL}/v1/app/bell/remote/wake",
                    headers=headers,
                    data=device_body,
                    timeout=DEFAULT_TIMEOUT,
                )
                if str(response.json().get("resultCode")) in ("1001", "0"):
                    self._log(f"Bell wake sent for device_id={device_id}")
                    success = True
            except Exception as e:
                self._log(f"Bell wake failed: {_safe_exception_text(e)}")

        if not success:
            self._log(
                f"All wake methods failed for {serial_number} — device may be offline"
            )
        return success

    def wait_for_online(
        self,
        serial_number: str,
        timeout: float = 30.0,
        poll_interval: float = 2.0,
    ) -> bool:
        """Poll until the device reports ``"online"`` status or the timeout expires.

        Typically called right after :meth:`wake_device` to confirm the camera
        has woken up before issuing commands.

        Args:
            serial_number (str): Device serial number.
            timeout (float): Maximum seconds to wait (default 30).
            poll_interval (float): Seconds between status checks (default 2).

        Returns:
            bool: ``True`` if the camera came online within *timeout* seconds.

        Rate limiting is respected: a 429 from the status endpoint backs
        off up to the server-provided ``Retry-After`` (bounded by the
        remaining wait budget) instead of hammering the endpoint.

        HTTP timeouts, retries and lock acquisition use the remaining budget.
        Requests cannot strictly bound DNS resolution or a trickling response.
        AuthenticationError is propagated rather than repeatedly polling.
        """
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                with self._request_budget(deadline):
                    status = self.get_device_online_status(serial_number)
                if status == DEVICE_STATUS_ONLINE and time.monotonic() < deadline:
                    self._log(f"Device {serial_number} is now online")
                    return True
                self._log(
                    f"Device {serial_number} status={status}, "
                    f"waiting ({deadline - time.monotonic():.0f}s left)..."
                )
            except RateLimitError as e:
                remaining = max(0.0, deadline - time.monotonic())
                backoff = min(e.retry_after or poll_interval, remaining)
                if backoff > 0:
                    self._log(f"Status check rate limited; backing off {backoff:.0f}s")
                    time.sleep(backoff)
                continue
            except AuthenticationError:
                raise
            except Exception as e:
                self._log(f"Status check error: {_safe_exception_text(e)}")

            remaining = deadline - time.monotonic()
            if remaining > 0:
                time.sleep(min(poll_interval, remaining))

        self._log(f"Timeout waiting for {serial_number} to come online")
        return False

    def ensure_online(
        self,
        serial_number: str,
        device_id: Optional[Union[int, str]] = None,
        timeout: float = 35.0,
        auto_wake: bool = True,
    ) -> bool:
        """Ensure a camera is online, waking it first if dormant.

        This is the recommended guard to call before any command that requires
        the camera to be awake (e.g. :meth:`set_device_config`,
        :meth:`get_device_config` on live parameters).

        Behaviour:

        * **online** → returns ``True`` immediately.
        * **dormancy** → sends a wake signal (if *auto_wake* is ``True``),
          then polls until online or *timeout* expires.
        * **offline** → returns ``False`` immediately (offline cameras cannot
          be woken over the cloud).
        * **unknown** → returns ``False`` (credentials or network issue).

        Args:
            serial_number (str): Device serial number.
            device_id (int | str | None): Numeric device ID, passed to
                :meth:`wake_device` for the secondary wake method.
            timeout (float): Max seconds to wait after waking (default 35).
            auto_wake (bool): Send wake signal when dormant (default ``True``).

        Returns:
            bool: ``True`` if the camera is (or becomes) online.

        Example::

            if client.ensure_online(sn, device_id):
                client.set_device_config(sn, {"1": 1})
            else:
                print("Camera unreachable — skipping command")
        """
        status = self.get_device_online_status(serial_number)

        if status == DEVICE_STATUS_ONLINE:
            return True

        if status == DEVICE_STATUS_OFFLINE:
            self._log(f"Device {serial_number} is offline — cannot wake")
            return False

        if status == DEVICE_STATUS_DORMANCY:
            if not auto_wake:
                self._log(
                    f"Device {serial_number} is dormant but auto_wake=False"
                )
                return False
            self._log(f"Device {serial_number} is dormant — sending wake signal")
            self.wake_device(serial_number, device_id)
            return self.wait_for_online(serial_number, timeout=timeout)

        # Unknown status
        self._log(
            f"Device {serial_number} status={status!r} — cannot determine reachability"
        )
        return False

    @_serialized
    def get_device_config(self, device_serial: str,
                          parameter_codes: Optional[List[str]] = None) -> Dict:
        """
        Get device configuration parameters.
        
        Args:
            device_serial (str): Device serial number
            parameter_codes (Optional[List[str]]): Specific parameter codes to retrieve
            
        Returns:
            Dict: Device configuration data. Failures raise; never returns None.
            
        Raises:
            AuthenticationError: If not authenticated
            ConfigurationError: If configuration retrieval fails
            NetworkError: If the HTTP request fails.
            RateLimitError: If the server requests a retry later.
        """
        if not self.session_data:
            raise AuthenticationError("Not authenticated - call authenticate() first")
            
        self._log(f"Getting device configuration for SN: {device_serial}")
        
        # Check if we have OpenAPI credentials
        iot_keys = self.session_data.get('iotPlatformKeys', {})
        if not iot_keys or 'accessid' not in iot_keys or 'accesskey' not in iot_keys:
            raise ConfigurationError(
                "No OpenAPI credentials available. Device may not support remote configuration.",
                details={"device_serial": device_serial}
            )
            
        
        
        # Format device SN
        formatted_sn = self._format_sn(device_serial)
        
        # Prepare IoT parameters
        iot_params = {
            'code': 100001,
            'action': 'get',
            'name': 'iot'
        }
        
        if parameter_codes:
            iot_params['iot'] = parameter_codes
        
        # Build request parameters
        params = {
            'action': 'get',
            'deviceid': formatted_sn,
            'target': 'server',
            'params': base64.b64encode(json.dumps(iot_params).encode()).decode()
        }
        
        headers = {
            "Accept": "*/*",
            "User-Agent": "Mozilla/5.0 (Linux; U; Android 10; en-us; Android SDK built for arm64 Build/QSR1.211112.002) AppleWebKit/533.1 (KHTML, like Gecko) Version/5.0 Mobile Safari/533.1",
            "Accept-Language": "en-US,en;q=1"
        }
        
        try:
            response = self._make_openapi_request(
                "/openapi/device/config", "get", params, headers,
            )
            
            if response.status_code == 200:
                response_data = response.json()
                self._log("Device configuration retrieved successfully")
                return response_data
            else:
                raise ConfigurationError(f"Config request failed: {response.status_code}")
                
        except requests.exceptions.RequestException as e:
            raise NetworkError(f"Config request failed: {_sanitize_request_exception(e)}") from None
        except json.JSONDecodeError as e:
            raise ConfigurationError(f"Failed to parse config response: {e}")
            
    def set_device_config(
        self,
        device_serial: str,
        parameters: Dict[str, Any],
        auto_wake: bool = True,
        device_id: Optional[Union[int, str]] = None,
        direct: bool = False,
    ) -> bool:
        """Set device configuration parameters.

        For battery cameras that may be in ``dormancy`` state, pass
        ``auto_wake=True`` (default) together with *device_id* so the method
        will automatically wake the camera and wait for it to come online
        before sending the command.

        Args:
            device_serial (str): Device serial number.
            parameters (Dict[str, Any]): Parameter codes and values to set,
                e.g. ``{"1": 1}`` or ``{"PIR_SWITCH": 1}``.
            auto_wake (bool): Wake a dormant camera automatically before
                issuing the command (default ``True``).
            device_id (int | str | None): Numeric device ID used by the
                secondary wake method.  Ignored when *auto_wake* is ``False``.
            direct (bool): Send the command directly to the device by
                omitting ``target=server``.  The official app uses this
                form for 800-series action codes; the default form stores
                configuration values server-side.

        Returns:
            bool: ``True`` if successful.

        Raises:
            AuthenticationError: If not authenticated.
            ConfigurationError: If configuration setting fails.
        """
        if not self.session_data:
            raise AuthenticationError("Not authenticated - call authenticate() first")

        # Wake dormant battery cameras before sending the command
        if auto_wake:
            status = self.get_device_online_status(device_serial)
            if status == DEVICE_STATUS_DORMANCY:
                self._log(
                    f"set_device_config: device {device_serial} is dormant — waking first"
                )
                self.wake_device(device_serial, device_id)
                if not self.wait_for_online(device_serial):
                    raise ConfigurationError(
                        "Device did not come online after wake signal",
                        details={"device_serial": device_serial},
                    )
            elif status == DEVICE_STATUS_OFFLINE:
                raise ConfigurationError(
                    "Device is offline — cannot send configuration",
                    details={"device_serial": device_serial},
                )

        return self._set_device_config(device_serial, parameters, direct=direct)

    @_serialized
    def _set_device_config(
        self,
        device_serial: str,
        parameters: Dict[str, Any],
        direct: bool = False,
    ) -> bool:
        """Send the command atomically; the optional wake wait runs unlocked."""
        if not self.session_data:
            raise AuthenticationError("Not authenticated - call authenticate() first")
        self._log(f"Setting device configuration for SN: {device_serial}")
        
        # Check if we have OpenAPI credentials
        iot_keys = self.session_data.get('iotPlatformKeys', {})
        if not iot_keys or 'accessid' not in iot_keys or 'accesskey' not in iot_keys:
            raise ConfigurationError(
                "No OpenAPI credentials available. Device may not support remote configuration.",
                details={"device_serial": device_serial, "parameters": list(parameters.keys())}
            )
            
        
        
        # Format device SN
        formatted_sn = self._format_sn(device_serial)
        
        # Prepare IoT parameters for SET operation
        iot_params = {
            'code': 100001,
            'action': 'set',
            'name': 'iot',
            'iot': parameters
        }
        
        # Encode parameters to base64
        params_json = json.dumps(iot_params)
        params_b64 = base64.b64encode(params_json.encode()).decode()
        
        # Build request parameters.  Direct action commands omit
        # target=server so the cloud forwards them to the device instead
        # of only storing the value in the server-side configuration.
        params = {
            'action': 'set',
            'deviceid': formatted_sn,
            'params': params_b64
        }
        if not direct:
            params['target'] = 'server'
        
        headers = {
            "Accept": "*/*",
            "User-Agent": "Mozilla/5.0 (Linux; U; Android 10; en-us; Android SDK built for arm64 Build/QSR1.211112.002) AppleWebKit/533.1 (KHTML, like Gecko) Version/5.0 Mobile Safari/533.1",
            "Accept-Language": "en-US,en;q=1"
        }
        
        try:
            response = self._make_openapi_request(
                "/openapi/device/config", "set", params, headers,
                retry=not direct,
            )
            
            if response.status_code == 200:
                response_data = response.json()
                
                # Check if the operation was successful
                if response_data.get('code') == 100001 or response_data.get('resultCode') == '1001':
                    self._log("Device configuration set successfully")
                    return True
                else:
                    raise ConfigurationError("Set config response did not confirm success")
            else:
                raise ConfigurationError(f"Set config request failed: {response.status_code}")
                
        except requests.exceptions.RequestException as e:
            raise NetworkError(f"Set config request failed: {_sanitize_request_exception(e)}") from None
        except json.JSONDecodeError as e:
            raise ConfigurationError(f"Failed to parse set config response: {e}")
            
    def find_device_by_name(self, device_name: str) -> Optional[Dict]:
        """
        Find a device by its name.
        
        Args:
            device_name (str): Device name to search for
            
        Returns:
            Optional[Dict]: Device information or None if not found
        """
        # First try the get_all_devices method for comprehensive search
        devices = self.get_all_devices()
        
        name = device_name.lower()
        # A device listed with a null deviceName has name None.
        matches = [device for device in devices if (device.get("name") or "").lower() == name]
        if not matches:
            matches = [device for device in devices if name in (device.get("name") or "").lower()]
        if len(matches) > 1:
            raise DeviceNotFoundError(
                f"Device name '{device_name}' is ambiguous; use a unique device name",
                details={"device_name": device_name, "matches": len(matches)},
            )
        return matches[0] if matches else None

    def set_device_parameter(
        self,
        device_name: str,
        parameter_name: str,
        value: Union[int, str, float],
        auto_wake: bool = True,
    ) -> bool:
        """Set a single device parameter by name.

        Args:
            device_name (str): Device name.
            parameter_name (str): Parameter name, e.g. ``"FRONT_LIGHT_SWITCH"``.
            value (int | str | float): Parameter value.
            auto_wake (bool): Wake a dormant camera before sending the command
                (default ``True``).  The device's numeric ID is resolved
                automatically from the device list.

        Returns:
            bool: ``True`` if successful.

        Raises:
            DeviceNotFoundError: If device not found.
            ConfigurationError: If parameter is invalid or setting fails.
        """
        device = self.find_device_by_name(device_name)
        if not device:
            raise DeviceNotFoundError(f"Device '{device_name}' not found")

        parameter_code = get_parameter_code_by_name(parameter_name)
        if not parameter_code:
            raise ConfigurationError(
                f"Unknown parameter: {parameter_name}",
                details={"parameter_name": parameter_name, "device": device_name},
            )

        parameters = {parameter_code: value}
        success = self.set_device_config(
            device['serial_number'],
            parameters,
            auto_wake=auto_wake,
            device_id=device.get('device_id'),
        )

        if success:
            param_display = get_parameter_name(parameter_code)
            formatted_value = (
                "(hidden)" if parameter_code in SECRET_PARAMETER_CODES
                else format_parameter_value(param_display, value)
            )
            self._log(f"Set {param_display} = {formatted_value} on device '{device_name}'")

        return success

    def send_device_action(
        self,
        device_name: str,
        action_name: str,
        value: Union[int, str, float] = 1,
        auto_wake: bool = True,
    ) -> bool:
        """Send an 800-series action directly to a device.

        Unlike ordinary configuration writes, action codes must omit
        ``target=server`` or the cloud stores the value without forwarding
        the action to the device.  This is the form the official app uses
        for actions such as ``PET_FEED`` (845).

        Args:
            device_name (str): Device name.
            action_name (str): Action parameter name or numeric code.
            value (int | str | float): Action payload.
            auto_wake (bool): Wake a dormant camera before sending.

        Returns:
            bool: ``True`` if successful.
        """
        if not str(device_name).strip():
            raise DeviceNotFoundError(
                "Device name must not be empty for a device action",
                details={"device_name": device_name},
            )
        device = self.find_device_by_name(device_name)
        if not device:
            raise DeviceNotFoundError(f"Device '{device_name}' not found")

        action = str(action_name).strip()
        action_code = action if action.isdigit() else get_parameter_code_by_name(action)
        if (not action_code or action_code not in IOT_PARAMETERS
                or not 800 <= int(action_code) <= 899):
            raise ConfigurationError(
                f"Unknown or non-action parameter: {action_name}",
                details={"parameter_name": action_name, "device": device_name},
            )

        success = self.set_device_config(
            device['serial_number'],
            {action_code: value},
            auto_wake=auto_wake,
            device_id=device.get('device_id'),
            direct=True,
        )
        if success:
            self._log(
                f"Sent action {get_parameter_name(action_code)} = {value} "
                f"to device '{device_name}'"
            )
        return success

    def trigger_pet_feed(
        self,
        device_name: str,
        auto_wake: bool = True,
    ) -> bool:
        """Trigger manual feeding on a pet camera (``PET_FEED``, 845)."""
        return self.send_device_action(
            device_name,
            "PET_FEED",
            1,
            auto_wake=auto_wake,
        )

    def dispense_pet_food(
        self,
        device_name: str,
        portions: int = 1,
        auto_wake: bool = True,
    ) -> bool:
        """Dispense portions on a portion feeder (``PET_FEED_2``, 850).

        The experimental 850 action sends an integer portion count.
        Thrower-style pet cameras use :meth:`trigger_pet_feed` instead.
        """
        if isinstance(portions, bool) or not isinstance(portions, int) or portions < 1:
            raise ConfigurationError(
                "Portions must be a positive integer",
                details={"portions": portions, "device": device_name},
            )
        return self.send_device_action(
            device_name,
            "PET_FEED_2",
            portions,
            auto_wake=auto_wake,
        )

    def get_device_info(self, device_name: str, include_config: bool = True) -> Dict:
        """
        Get comprehensive device information including status and configuration.
        
        Args:
            device_name (str): Device name
            include_config (bool): Whether to include device configuration
            
        Returns:
            Dict: Device information; optional configuration may be unavailable.
                ``online`` is the inventory status (as in :meth:`get_devices`);
                the ``getDeviceOnLine.action`` flag, ``False`` for every
                sleeping battery camera, is under ``legacy_online``.
            
        Raises:
            DeviceNotFoundError: If device not found
            CloudEdgeError: If inventory or status retrieval fails.
        """
        # Find device
        device = self.find_device_by_name(device_name)
        if not device:
            raise DeviceNotFoundError(f"Device '{device_name}' not found")
            
        # Get device status: keep the legacy flag on its own key, it must
        # not turn a dormant camera the inventory lists as online offline.
        status = self.get_device_status(device['device_id'])
        if status:
            status = dict(status)
            device['legacy_online'] = status.pop('online', None)
            device.update(status)
            
        # Get device configuration if requested
        if include_config:
            try:
                config = self.get_device_config(device['serial_number'])
                iot_data = None
                if isinstance(config, dict):
                    result = config.get('result')
                    if isinstance(result, dict) and isinstance(result.get('iot'), dict):
                        iot_data = result['iot']
                    elif isinstance(config.get('iot'), dict):
                        # Live /openapi/device/config responses carry
                        # top-level action/code/iot/name (no 'result').
                        iot_data = config['iot']
                if iot_data is not None:
                    # Process IoT parameters for display
                    processed_config = {}
                    
                    for param_code, value in iot_data.items():
                        param_name = get_parameter_name(param_code)
                        formatted_value = format_parameter_value(param_name, value)
                        # Use parameter CODE as key (not name) for consistent lookups
                        processed_config[param_code] = {
                            'name': param_name,
                            'code': param_code,
                            'value': value,
                            'formatted': formatted_value
                        }
                        
                    device['configuration'] = processed_config
            except Exception as e:
                self._log(f"Failed to get device configuration: {_safe_exception_text(e)}")
                device['configuration'] = None
                
        return device
    
    def refresh_device_status(self, device: Dict) -> bool:
        """
        Refresh the online status of a device using enhanced checking.
        
        Args:
            device (Dict): Device dictionary to refresh
            
        Returns:
            bool: Updated online status
        """
        updated_status = self._get_enhanced_device_status(device)
        device['online'] = updated_status
        return updated_status
    
    def get_network_info(self) -> Dict:
        """
        Get network configuration information.
        
        Returns:
            Dict: Network configuration info
        """
        return {
            'ping_enabled': self.enable_network_ping,
            'ping_timeout': self.ping_timeout,
            'local_network': self._detect_local_network(),
            'network_detected': self._network_detected
        }
