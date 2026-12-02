"""FP400 firmware: Aqara's Matter OTA image from its CDN, installed through the Matter server.

Aqara does not publish FP400 firmware on the CSA DCL, so the Matter integration's own update entity
never offers one. Aqara's CDN serves the images without a login, though: the file is downloaded from
there, checked against its size and checksum, stored in the Matter server's OTA image store
(`upload_ota_file`, OHF Matter Server 1.4.0+) and then installed with `update_node`, so the server's
OTA provider hands it to the device over Matter like any other update.

The CDN cannot be listed. New versions are found in the community Aqara Firmware Archive
(https://github.com/absent42/Aqara-Firmware-Archive), which lists each image's file name, size and MD5;
the file itself always comes from Aqara's CDN folder for the FP400. The built-in list below (pinned to
SHA-256) is used when the archive cannot be reached.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import hashlib
import re
from typing import Any
from urllib.parse import quote

import aiohttp
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from matter_server.client.exceptions import ServerVersionTooOld
from matter_server.common.errors import OtaUploadError

from .const import LOGGER, PRODUCT_ID_FP400, VENDOR_ID
from .node import FP400Node
from .repairs import async_report_upload_refused, clear_upload_refused

MODEL = "aqara.matter.4447_8201"  # Aqara's model id of the FP400 in Matter mode
CDN_FOLDER = f"https://cdn.aqara.com/cdn/opencloud-product/mainland/product-firmware/prd/{MODEL}/"
ARCHIVE_PATH = f"Spatial Multi-Sensor FP400/{MODEL}"
ARCHIVE_API = "https://api.github.com/repos/absent42/Aqara-Firmware-Archive/contents/"
ARCHIVE_RAW = "https://raw.githubusercontent.com/absent42/Aqara-Firmware-Archive/main/"
ARCHIVE_TIMEOUT_S = 30
DOWNLOAD_TIMEOUT_S = 300
MAX_IMAGE_SIZE = 64 * 1024 * 1024  # the Matter server's default upload limit
ENABLE_TEST_NET_HINT = (
    "The Matter server serves firmware files only with test-net DCL on: turn on enable_test_net_dcl in the "
    "Matter Server add-on, set ENABLE_TEST_NET_DCL=true on a matterjs-server Docker container, or start the "
    "server with --enable-test-net-dcl"
)
_VERSION = re.compile(r"\d+(?:\.\d+){1,3}")
_FILE_NAME = re.compile(r"[\w.-]+\.ota")
_MD5 = re.compile(r"[0-9a-f]{32}")


def parse_version(text: str | None) -> tuple[int, ...] | None:
    """Version string such as 1.2.0.6 as a comparable tuple; None if it is not one."""
    if not text or not _VERSION.fullmatch(text):
        return None
    return tuple(int(part) for part in text.split("."))


@dataclass(frozen=True)
class Firmware:
    """One FP400 Matter firmware image on Aqara's CDN."""

    version: str  # BasicInformation SoftwareVersionString, e.g. 1.2.0.0
    file_name: str
    size: int
    released: str
    notes: tuple[str, ...]
    sha256: str | None = None
    md5: str | None = None
    from_archive: bool = False

    @property
    def version_tuple(self) -> tuple[int, ...]:
        """The version as a comparable tuple."""
        return parse_version(self.version) or ()

    @property
    def url(self) -> str:
        """Download URL on Aqara's CDN."""
        return CDN_FOLDER + self.file_name

    @property
    def release_notes(self) -> str:
        """Aqara's release notes as a Markdown list."""
        released = f"Released {self.released}.\n\n" if self.released else ""
        return released + "\n".join(f"- {note}" for note in self.notes)


# Images checked by hand, pinned to SHA-256 (and Aqara's MD5). Release notes are Aqara's.
FIRMWARE: tuple[Firmware, ...] = (
    Firmware(
        version="1.2.0.0",
        file_name="20261012221407_rel_enc_ota_app_smi_aqara.matter.4447_8201_1.2.0.0_202610121304_6d55f5.ota",
        size=2479708,
        sha256="80c4f046338e0f6dfd2d421c4f08ece0ef5c5388d5321e475234697bb9f80462",
        md5="6d55f58b2863639cb5339e8467c37c23",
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


def _release_notes(text: Any) -> tuple[str, ...]:
    """Split the archive's release notes ("1. …<br>2. …" or one item per line) into items."""
    items = re.split(r"<br\s*/?>|\n", str(text or ""))
    return tuple(note for item in items if (note := re.sub(r"^\s*\d+[.)]\s*", "", item).strip()))


def firmware_from_archive(version: str, files: list[str], release: dict[str, Any]) -> Firmware | None:
    """Build an entry from an archive version folder; None unless everything about it is consistent.

    The file must be the FP400 Matter image of that version (Aqara names it …_<model>_<version>_<date>_<md5
    prefix>.ota), and the size and MD5 must be plausible; the download is checked against both.
    """
    md5 = str(release.get("firmwareMD5") or "").lower()
    size = release.get("fileSize")
    if (
        release.get("firmwareVersion") != version
        or not _MD5.fullmatch(md5)
        or not isinstance(size, int)
        or not 0 < size <= MAX_IMAGE_SIZE
    ):
        return None
    names = [
        name
        for name in files
        if _FILE_NAME.fullmatch(name) and f"_{MODEL}_{version}_" in name and name.endswith(f"_{md5[:6]}.ota")
    ]
    if len(names) != 1:
        return None
    return Firmware(
        version=version,
        file_name=names[0],
        size=size,
        md5=md5,
        released=str(release.get("releaseDate") or ""),
        notes=_release_notes(release.get("releaseNotes")),
        from_archive=True,
    )


class FirmwareCatalog:
    """The newest FP400 firmware: the built-in list plus what the community archive lists."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.hass = hass
        self.discovered: Firmware | None = None
        self.offered: dict[int, bool] = {}  # node id -> an update is offered to that sensor
        self._check: asyncio.Task[None] | None = None
        self._failing = False

    @property
    def latest(self) -> Firmware:
        """The newest known image."""
        candidates = [*FIRMWARE, *([self.discovered] if self.discovered else [])]
        return max(candidates, key=lambda firmware: firmware.version_tuple)

    async def async_refresh(self) -> None:
        """Look for a newer image in the archive; entities polled together share one check."""
        if self._check is None:
            self._check = self.hass.async_create_background_task(self._async_check(), "FP400 firmware check")
        check = self._check
        try:
            await check
        finally:
            if self._check is check:
                self._check = None

    async def _async_check(self) -> None:
        # Network or format trouble must never break the entity: keep the last answer and warn once.
        try:
            self.discovered = await self._async_newest_in_archive()
        except Exception as err:
            if not self._failing:
                LOGGER.warning(
                    "Could not check the Aqara Firmware Archive for new FP400 firmware (%s); offering %s "
                    "until it works again",
                    err or type(err).__name__,
                    self.latest.version,
                )
            self._failing = True
            return
        if self._failing:
            LOGGER.info("The Aqara Firmware Archive can be checked again")
        self._failing = False

    async def _async_newest_in_archive(self) -> Firmware | None:
        session = async_get_clientsession(self.hass)
        listing = await _async_get_json(session, ARCHIVE_API + quote(ARCHIVE_PATH))
        versions = [
            entry["name"] for entry in listing if entry.get("type") == "dir" and parse_version(entry.get("name"))
        ]
        if not versions:
            return None
        newest = max(versions, key=parse_version)
        if parse_version(newest) <= max(firmware.version_tuple for firmware in FIRMWARE):
            return None  # the built-in list already has it, with a SHA-256 pin
        folder = await _async_get_json(session, ARCHIVE_API + quote(f"{ARCHIVE_PATH}/{newest}"))
        files = [entry["name"] for entry in folder if entry.get("type") == "file"]
        release = await _async_get_json(session, ARCHIVE_RAW + quote(f"{ARCHIVE_PATH}/{newest}/release.json"))
        firmware = firmware_from_archive(newest, files, release)
        if firmware is None:
            LOGGER.warning(
                "The Aqara Firmware Archive lists FP400 firmware %s in an unexpected form; ignoring it", newest
            )
        return firmware


async def _async_get_json(session: aiohttp.ClientSession, url: str) -> Any:
    async with session.get(
        url, headers={"Accept": "application/vnd.github+json"}, timeout=aiohttp.ClientTimeout(total=ARCHIVE_TIMEOUT_S)
    ) as response:
        response.raise_for_status()
        return await response.json(content_type=None)


async def async_download(hass: HomeAssistant, firmware: Firmware) -> bytes:
    """Download an image from Aqara's CDN and check it against its size and checksums."""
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
    if (
        len(data) != firmware.size
        or not (firmware.sha256 or firmware.md5)
        or (firmware.sha256 and hashlib.sha256(data).hexdigest() != firmware.sha256)
        or (firmware.md5 and hashlib.md5(data, usedforsecurity=False).hexdigest() != firmware.md5)
    ):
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
        await async_report_upload_refused(hass)
        raise HomeAssistantError(
            f"The Matter server did not take the firmware file ({err}). {ENABLE_TEST_NET_HINT}"
        ) from err
    except Exception as err:
        raise HomeAssistantError(f"{fp.name}: storing the firmware in the Matter server failed: {err}") from err
    clear_upload_refused(hass)
    if (stored.vid, stored.pid, stored.software_version_string) != (VENDOR_ID, PRODUCT_ID_FP400, firmware.version):
        raise HomeAssistantError(
            f"The Matter server read the file as vendor {stored.vid:#06x}, product {stored.pid:#06x}, version "
            f"{stored.software_version_string}; expected the FP400's {firmware.version}. Not installing"
        )
    try:
        await client.update_node(node_id=fp.node_id, software_version=stored.software_version)
    except Exception as err:
        raise HomeAssistantError(f"{fp.name}: the firmware update did not start: {err}") from err
