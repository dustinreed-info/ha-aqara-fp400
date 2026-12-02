"""FP400 firmware: Aqara's Matter OTA image from its CDN, installed through the Matter server.

Aqara does not publish FP400 firmware on the CSA DCL, so the Matter integration's own update entity
never offers one. Aqara's CDN serves the images without a login, though: the file is downloaded from
there, checked against the size and SHA-256 pinned below, stored in the Matter server's OTA image
store (`upload_ota_file`, OHF Matter Server 1.4.0+) and then installed with `update_node`, so the
server's OTA provider hands it to the device over Matter like any other update.

The CDN cannot be listed, so new versions are added here by hand. The file names come from the
community archive https://github.com/absent42/Aqara-Firmware-Archive (folder
"Spatial Multi-Sensor FP400/aqara.matter.4447_8201"); the URL is the CDN folder plus that name.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from matter_server.client.exceptions import ServerVersionTooOld
from matter_server.common.errors import OtaUploadError

from .const import PRODUCT_ID_FP400, VENDOR_ID
from .node import FP400Node

CDN_FOLDER = "https://cdn.aqara.com/cdn/opencloud-product/mainland/product-firmware/prd/aqara.matter.4447_8201/"
DOWNLOAD_TIMEOUT_S = 300
ENABLE_TEST_NET_HINT = (
    "The Matter server serves firmware files only with test-net DCL on: turn on enable_test_net_dcl in the "
    "Matter Server add-on, set ENABLE_TEST_NET_DCL=true on a matterjs-server Docker container, or start the "
    "server with --enable-test-net-dcl"
)


@dataclass(frozen=True)
class Firmware:
    """One FP400 Matter firmware image on Aqara's CDN."""

    version: str  # BasicInformation SoftwareVersionString, e.g. 1.2.0.0
    software_version: int  # BasicInformation SoftwareVersion, e.g. 1200
    file_name: str
    size: int
    sha256: str
    released: str
    notes: tuple[str, ...]

    @property
    def url(self) -> str:
        """Download URL on Aqara's CDN."""
        return CDN_FOLDER + self.file_name

    @property
    def release_notes(self) -> str:
        """Aqara's release notes as a Markdown list."""
        return f"Released {self.released}.\n\n" + "\n".join(f"- {note}" for note in self.notes)


# Newest last. Release notes are Aqara's.
FIRMWARE: tuple[Firmware, ...] = (
    Firmware(
        version="1.2.0.0",
        software_version=1200,
        file_name="20261012221407_rel_enc_ota_app_smi_aqara.matter.4447_8201_1.2.0.0_202610121304_6d55f5.ota",
        size=2479708,
        sha256="80c4f046338e0f6dfd2d421c4f08ece0ef5c5388d5321e475234697bb9f80462",
        released="2026-10-19",
        notes=(
            "Optimized long-distance and wide-angle human tracking to reduce target loss",
            "Improved recognition of sitting and sleeping scenarios to enhance state detection accuracy",
            "Enhanced false target filtering to reduce false triggers",
            "Fixed abnormal coordinate display issue when installed in reverse",
            "Optimized high-precision sleep detection; after setting the bed zone, reduces frequent false switching",
        ),
    ),
)


def latest_firmware() -> Firmware:
    """The newest known firmware."""
    return max(FIRMWARE, key=lambda firmware: firmware.software_version)


async def async_download(hass: HomeAssistant, firmware: Firmware) -> bytes:
    """Download an image from Aqara's CDN and check it against the pinned size and SHA-256."""
    data = bytearray()
    try:
        async with async_get_clientsession(hass).get(
            firmware.url, timeout=aiohttp.ClientTimeout(total=DOWNLOAD_TIMEOUT_S)
        ) as response:
            response.raise_for_status()
            async for chunk in response.content.iter_chunked(1 << 16):
                data += chunk
                if len(data) > firmware.size:
                    break
    except (aiohttp.ClientError, TimeoutError) as err:
        raise HomeAssistantError(f"Could not download firmware {firmware.version} from Aqara: {err}") from err
    if len(data) != firmware.size or hashlib.sha256(data).hexdigest() != firmware.sha256:
        raise HomeAssistantError(
            f"The firmware {firmware.version} file from Aqara is not the expected one (size or checksum differ); "
            "nothing was installed"
        )
    return bytes(data)


async def async_install_firmware(hass: HomeAssistant, fp: FP400Node, firmware: Firmware) -> None:
    """Download the image, store it in the Matter server and start the update on the node."""
    data = await async_download(hass, firmware)
    client = fp.matter_client
    try:
        stored = await client.upload_ota_file(data)
    except ServerVersionTooOld as err:
        raise HomeAssistantError("Installing firmware needs the OHF Matter Server 1.4.0 or newer") from err
    except OtaUploadError as err:
        raise HomeAssistantError(
            f"The Matter server did not take the firmware file ({err}). {ENABLE_TEST_NET_HINT}"
        ) from err
    except Exception as err:
        raise HomeAssistantError(f"{fp.name}: storing the firmware in the Matter server failed: {err}") from err
    if (stored.vid, stored.pid, stored.software_version) != (VENDOR_ID, PRODUCT_ID_FP400, firmware.software_version):
        raise HomeAssistantError(
            f"The Matter server read the file as vendor {stored.vid:#06x}, product {stored.pid:#06x}, version "
            f"{stored.software_version}; expected the FP400's {firmware.version}. Not installing"
        )
    try:
        await client.update_node(node_id=fp.node_id, software_version=firmware.software_version)
    except Exception as err:
        raise HomeAssistantError(f"{fp.name}: the firmware update did not start: {err}") from err
