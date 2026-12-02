"""Repairs for firmware updates: the Matter server hands firmware files to devices only with test-net DCL on.

Two issues, both explained in the README ("Turning on test-net DCL"):
- test_net_dcl_addon (fixable): the Matter Server add-on has `enable_test_net_dcl` off while firmware is offered.
  The fix turns the option on, keeping the add-on's other options, and restarts the add-on, after the user
  confirms.
- test_net_dcl_manual: any other Matter server refused a firmware file. Home Assistant cannot change that
  server's settings, so the issue says where to set it; it goes away after the next successful upload.
"""

from __future__ import annotations

from typing import Any

from homeassistant.components.hassio import AddonError
from homeassistant.components.matter.addon import get_addon_manager
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers import issue_registry as ir
import voluptuous as vol

from .const import DOMAIN, LOGGER, REPO_URL

ISSUE_ADDON = "test_net_dcl_addon"
ISSUE_MANUAL = "test_net_dcl_manual"
ADDON_OPTION = "enable_test_net_dcl"
DOCS_URL = f"{REPO_URL}#turning-on-test-net-dcl"


def matter_uses_addon(hass: HomeAssistant) -> bool:
    """True when the Matter integration runs its server as the Matter Server add-on."""
    return any(entry.data.get("use_addon") for entry in hass.config_entries.async_entries("matter"))


async def async_addon_test_net_enabled(hass: HomeAssistant) -> bool | None:
    """The add-on's test-net DCL option; None when the server is not the add-on or the Supervisor did not answer."""
    if not matter_uses_addon(hass):
        return None
    try:
        info = await get_addon_manager(hass).async_get_addon_info()
    except AddonError as err:
        LOGGER.debug("Could not read the Matter Server add-on's options: %s", err)
        return None
    return bool(info.options.get(ADDON_OPTION))


async def async_update_addon_issue(hass: HomeAssistant, update_offered: bool) -> None:
    """Show the add-on fix while firmware is offered and the add-on would not serve it."""
    if update_offered and await async_addon_test_net_enabled(hass) is False:
        ir.async_create_issue(
            hass,
            DOMAIN,
            ISSUE_ADDON,
            is_fixable=True,
            severity=ir.IssueSeverity.WARNING,
            translation_key=ISSUE_ADDON,
            learn_more_url=DOCS_URL,
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_ADDON)


async def async_report_upload_refused(hass: HomeAssistant) -> None:
    """The Matter server refused a firmware file: point to the fix that fits this setup."""
    if matter_uses_addon(hass):
        await async_update_addon_issue(hass, update_offered=True)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_MANUAL,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_MANUAL,
        learn_more_url=DOCS_URL,
    )


def clear_upload_refused(hass: HomeAssistant) -> None:
    """A firmware file was accepted: the manual hint is no longer needed."""
    ir.async_delete_issue(hass, DOMAIN, ISSUE_MANUAL)


class EnableTestNetFlow(RepairsFlow):
    """Turn on test-net DCL in the Matter Server add-on and restart it, once the user confirms."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Start with the confirmation."""
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input: dict[str, Any] | None = None) -> FlowResult:
        """Explain the change; apply it on submit."""
        if user_input is None:
            return self.async_show_form(step_id="confirm", data_schema=vol.Schema({}))
        manager = get_addon_manager(self.hass)
        try:
            info = await manager.async_get_addon_info()
            # The Supervisor replaces all options, so keep the others (e.g. matter_server_args with --vendorid).
            await manager.async_set_addon_options({**info.options, ADDON_OPTION: True})
            await manager.async_restart_addon()
        except AddonError as err:
            return self.async_abort(reason="addon_error", description_placeholders={"error": str(err)})
        LOGGER.info("Turned on test-net DCL in the Matter Server add-on and restarted it")
        return self.async_create_entry(data={})


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, str | int | float | None] | None
) -> RepairsFlow:
    """Only the add-on issue is fixable."""
    return EnableTestNetFlow()
