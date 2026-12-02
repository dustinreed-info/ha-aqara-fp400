"""Firmware update entity: Aqara's image from its CDN, installed through the Matter server (see firmware.py)."""

from __future__ import annotations

from datetime import timedelta
from functools import partial
from typing import Any

from homeassistant.components.update import UpdateDeviceClass, UpdateEntity, UpdateEntityFeature
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from matter_server.common.models import EventType

from . import SIGNAL_NEW_NODE, FP400ConfigEntry
from .const import (
    FIRMWARE_PATHS,
    LOGGER,
    OTA_STATE_DOWNLOADING,
    OTA_STATE_IDLE,
    PATH_SOFTWARE_VERSION_STRING,
    PATH_UPDATE_POSSIBLE,
    PATH_UPDATE_STATE,
    PATH_UPDATE_STATE_PROGRESS,
)
from .entity import FP400Entity
from .firmware import FirmwareCatalog, async_install_firmware, parse_version
from .node import FP400Node
from .repairs import async_update_addon_issue

# How often the community archive is checked for new firmware (also on "Check for updates").
SCAN_INTERVAL = timedelta(hours=12)


async def async_setup_entry(
    hass: HomeAssistant, entry: FP400ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Create the firmware update entity for every node; they share one firmware catalog."""
    catalog = FirmwareCatalog(hass)

    @callback
    def _add(fp: FP400Node) -> None:
        async_add_entities([FirmwareUpdate(fp, catalog)])

    for fp in entry.runtime_data.nodes.values():
        _add(fp)
    entry.async_on_unload(async_dispatcher_connect(hass, SIGNAL_NEW_NODE, _add))


class FirmwareUpdate(FP400Entity, UpdateEntity):
    """The newest known FP400 firmware, installed over Matter OTA."""

    _attr_device_class = UpdateDeviceClass.FIRMWARE
    _attr_should_poll = True  # the firmware check; device state still arrives pushed
    _attr_entity_category = EntityCategory.CONFIG
    _attr_supported_features = (
        UpdateEntityFeature.INSTALL | UpdateEntityFeature.PROGRESS | UpdateEntityFeature.RELEASE_NOTES
    )
    _attr_title = "Aqara FP400 firmware"

    def __init__(self, fp: FP400Node, catalog: FirmwareCatalog) -> None:
        super().__init__(fp, "firmware")
        self._catalog = catalog
        self._preparing = False  # downloading the image and handing it to the Matter server

    def _root(self, path: str) -> Any:
        return self.fp.node.node_data.attributes.get(path)

    @property
    def installed_version(self) -> str | None:
        """SoftwareVersionString of the device."""
        version = self._root(PATH_SOFTWARE_VERSION_STRING)
        return str(version) if version else None

    @property
    def latest_version(self) -> str | None:
        """The newest known firmware, or the installed one when the device already runs it or newer."""
        firmware = self._catalog.latest
        installed = parse_version(self.installed_version)
        if installed is None or installed >= firmware.version_tuple:
            return self.installed_version
        return firmware.version

    @property
    def release_summary(self) -> str:
        """Where the image comes from and what to expect."""
        found = " Listed by the community Aqara Firmware Archive." if self._catalog.latest.from_archive else ""
        return (
            f"From Aqara's CDN, installed through the Matter server.{found} Takes a while over Thread; keep the "
            "sensor powered until it restarts. Firmware cannot be downgraded."
        )

    @property
    def in_progress(self) -> bool:
        """Preparing here, or the device's OTA requestor is past idle (querying, downloading, applying)."""
        state = self._root(PATH_UPDATE_STATE)
        return self._preparing or (isinstance(state, int) and state > OTA_STATE_IDLE)

    @property
    def update_percentage(self) -> int | None:
        """Download progress the device reports."""
        progress = self._root(PATH_UPDATE_STATE_PROGRESS)
        if self._root(PATH_UPDATE_STATE) == OTA_STATE_DOWNLOADING and isinstance(progress, int) and progress > 0:
            return progress
        return None

    async def async_update(self) -> None:
        """Look for newer firmware in the community archive; flag the add-on setting it would need."""
        await self._catalog.async_refresh()
        self._catalog.offered[self.fp.node_id] = (
            self.installed_version is not None and self.latest_version != self.installed_version
        )
        await async_update_addon_issue(self.hass, any(self._catalog.offered.values()))

    async def async_will_remove_from_hass(self) -> None:
        """Forget this sensor's offer."""
        await super().async_will_remove_from_hass()
        self._catalog.offered.pop(self.fp.node_id, None)

    async def async_release_notes(self) -> str | None:
        """Aqara's release notes of the newest known firmware."""
        return self._catalog.latest.release_notes

    async def async_install(self, version: str | None, backup: bool, **kwargs: Any) -> None:
        """Download the newest known firmware and have the Matter server install it."""
        firmware = self._catalog.latest
        if self.latest_version != firmware.version:
            raise HomeAssistantError(f"{self.fp.name} already runs firmware {self.installed_version}")
        if not self._root(PATH_UPDATE_POSSIBLE):
            raise HomeAssistantError(f"{self.fp.name} is not ready to install updates")
        self._preparing = True
        self.async_write_ha_state()
        try:
            await async_install_firmware(self.hass, self.fp, firmware)
        finally:
            self._preparing = False
            self.async_write_ha_state()

    async def async_added_to_hass(self) -> None:
        """Follow the installed version and the device's OTA progress; check for new firmware once now."""
        await super().async_added_to_hass()
        self.async_schedule_update_ha_state(force_refresh=True)
        for path in FIRMWARE_PATHS:
            self.async_on_remove(
                self.fp.matter_client.subscribe_events(
                    callback=partial(self._on_attribute_updated, path),
                    event_filter=EventType.ATTRIBUTE_UPDATED,
                    node_filter=self.fp.node_id,
                    attr_path_filter=path,
                )
            )

    @callback
    def _on_attribute_updated(self, path: str, event: EventType, value: Any) -> None:
        # Runs inside the Matter client's listen loop, where an exception drops the server connection.
        try:
            self.fp.node.node_data.attributes[path] = value
            self.async_write_ha_state()
        except Exception:
            LOGGER.exception("%s: failed to handle update of %s = %s", self.fp.name, path, value)
