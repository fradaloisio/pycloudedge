"""Both encrypted and plain JPEG responses occur for alarm URLs."""
from unittest.mock import Mock

import pytest

from cloudedge.image_decrypt import decrypt_jpgx3, decrypt_jpgx3_from_url


@pytest.mark.parametrize("encrypted", [False, True])
def test_alarm_jpeg_under_encrypted_suffix(encrypted):
    jpeg = b"\xff\xd8\xff" + bytes(1500)
    session = Mock()
    session.get.return_value.content = decrypt_jpgx3(jpeg, "sn") if encrypted else jpeg
    assert decrypt_jpgx3_from_url(
        "https://example.test/a.jpgx3?sig=abc", "sn", session=session
    ) == jpeg
