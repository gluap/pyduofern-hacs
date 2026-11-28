import logging
import os
import time
from functools import partial
from typing import Any

# from homeassistant.const import 'serial_port', 'config_file', 'code'
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.config_entries import ConfigEntry
import homeassistant.helpers.config_validation as cv
import voluptuous as vol
from homeassistant.helpers.typing import ConfigType

from pyduofern.duofern_stick import DuofernStickThreaded

_LOGGER = logging.getLogger(__name__)

from .const import DOMAIN, DUOFERN_COMPONENTS
from .domain_data import getDuofernStick, setupDomainData

from homeassistant.helpers.device_registry import DeviceEntry

SERVICES = ['start_pairing', 'start_unpairing', 'clean_config', 'dump_device_state', 'ask_for_update',
            'set_update_interval', 'sync_devices']

# Validation of the user's configuration
CONFIG_SCHEMA = vol.Schema({DOMAIN: vol.Schema({
    vol.Optional('serial_port',
                 default="/dev/serial/by-id/usb-Rademacher_DuoFern_USB-Stick_WR04ZFP4-if00-port0"): cv.string,
    vol.Optional('config_file', default=os.path.join(os.path.dirname(__file__), "../../duofern.json")): cv.string,
    # config file: default to homeassistant config directory (assuming this is a custom component)
    vol.Optional('code', default="0000"): cv.string,
}),
}, extra=vol.ALLOW_EXTRA)


async def async_remove_config_entry_device(
        hass: HomeAssistant, config_entry: ConfigEntry, device_entry: DeviceEntry
) -> bool:
    """Remove a config entry from a device."""
    stick = getDuofernStick(hass)
    if device_entry.name in stick.duofern_parser.modules["by_code"]:
        del stick.duofern_parser.modules["by_code"][device_entry.name]
    stick.config['devices'] = [dev for dev in stick.config['devices'] if dev['id'] != device_entry.name]
    return True


async def async_unload_entry(hass: HomeAssistant, config_entry: ConfigEntry) -> bool:
    """Unload platforms and release the serial connection."""
    if not await hass.config_entries.async_unload_platforms(config_entry, DUOFERN_COMPONENTS):
        return False

    data = hass.data.get(DOMAIN)
    if data is None:
        return True

    async_unload_services(hass)
    remove_start_listener = data.pop('remove_start_listener', None)
    if remove_start_listener is not None:
        remove_start_listener()

    stick = data['stick']
    try:
        await hass.async_add_executor_job(_stop_stick, stick)
    finally:
        if hass.data.get(DOMAIN, {}).get('stick') is stick:
            hass.data.pop(DOMAIN, None)

    return True


@callback
def async_unload_services(hass: HomeAssistant) -> None:
    for service in SERVICES:
        hass.services.async_remove(DOMAIN, service)


def setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Legacy YAML setup is intentionally handled by the config entry instead."""
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up the stick and its platforms for a config entry."""
    if DOMAIN in hass.data:
        raise ValueError("Only one Duofern config entry can be active")
    stick = await hass.async_add_executor_job(partial(
        DuofernStickThreaded,
        serial_port=entry.data['serial_port'],
        system_code=entry.data['code'],
        config_file_json=entry.data['config_file'],
        ephemeral=False,
    ))
    stick.updating_interval = 5 * 60
    setupDomainData(hass, stick)

    platforms_started = False
    try:
        _registerUpdateHassFromStickCallback(hass, stick)
        _registerServices(hass)
        if hass.is_running:
            stick.start()
        else:
            _registerStartStickHook(hass, stick)

        platforms_started = True
        await hass.config_entries.async_forward_entry_setups(entry, DUOFERN_COMPONENTS)
    except BaseException:
        if platforms_started:
            try:
                await hass.config_entries.async_unload_platforms(entry, DUOFERN_COMPONENTS)
            except Exception:
                _LOGGER.exception("Failed to unload platforms after setup failure")
        async_unload_services(hass)
        remove_start_listener = hass.data.get(DOMAIN, {}).pop('remove_start_listener', None)
        if remove_start_listener is not None:
            remove_start_listener()
        try:
            await hass.async_add_executor_job(_stop_stick, stick)
        finally:
            if hass.data.get(DOMAIN, {}).get('stick') is stick:
                hass.data.pop(DOMAIN, None)
        raise

    return True


def _registerStartStickHook(hass: HomeAssistant, stick: DuofernStickThreaded) -> None:
    @callback
    def started_callback(event: Any) -> None:
        data = hass.data.get(DOMAIN)
        if data is None or data['stick'] is not stick:
            return
        data.pop('remove_start_listener', None)
        stick.start()

    remove_listener = hass.bus.async_listen_once("homeassistant_started", started_callback)
    hass.data[DOMAIN]['remove_start_listener'] = remove_listener


def _stop_stick(stick: DuofernStickThreaded) -> None:
    # Thread.start() can return before pyduofern's run() sets running to True.
    while stick.is_alive() and not stick.running:
        time.sleep(0.01)

    try:
        stick.sync_devices()
    except Exception:
        _LOGGER.exception("Synchronizing Duofern devices before unload failed")

    try:
        stick.stop()
    finally:
        try:
            if stick.ident is not None:
                stick.join()
        finally:
            stick.serial_connection.close()


def _registerUpdateHassFromStickCallback(hass: HomeAssistant, stick: DuofernStickThreaded) -> None:
    def update_callback(id: str | None, key: Any, value: Any) -> None:
        if id is not None:
            try:
                _LOGGER.debug(f"Updatecallback for {id}: {key}: {value}")
                device = hass.data[DOMAIN]['devices'][id]  # Get device by id
                if device.enabled:
                    try:
                        device.schedule_update_ha_state(True)  # Trigger update on the updated entity
                    except AssertionError:
                        _LOGGER.info("Update callback called before HA is ready")  # Trying to update before HA is ready
            except KeyError:
                _LOGGER.info("Update callback called on unknown device id")  # Ignore invalid device ids

    stick.add_updates_callback(update_callback)


def _registerServices(hass: HomeAssistant) -> None:
    def start_pairing(call: ServiceCall) -> None:
        _LOGGER.warning("start pairing")
        getDuofernStick(hass).pair(call.data.get('timeout', 60))

    def start_unpairing(call: ServiceCall) -> None:
        _LOGGER.warning("start pairing")
        getDuofernStick(hass).unpair(call.data.get('timeout', 60))

    def sync_devices(call: ServiceCall) -> None:
        getDuofernStick(hass).sync_devices()

    def dump_device_state(call: ServiceCall) -> None:
        _LOGGER.warning(getDuofernStick(hass).duofern_parser.modules)

    def clean_config(call: ServiceCall) -> None:
        stick = getDuofernStick(hass)
        stick.clean_config()
        stick.duofern_parser.modules = {'by_code': {}}
        stick.sync_devices()

    def ask_for_update(call: ServiceCall) -> None:
        device_id = None

        def get_device_id(hass_entity_id):
            for ent in hass.data[DOMAIN]['devices'].values():
                if ent.entity_id == hass_entity_id:
                    return ent._duofernId
            return None

        try:
            get_all = call.data.get('all', None)
            hass_device_id = call.data.get('device_id', None)
            if get_all:
                _LOGGER.info("Asking all devices for update")
                hass.data[DOMAIN]['stick'].status_request()
                return
            else:
                _LOGGER.info("Asking specific devices for update")
                device_ids = [get_device_id(i) for i in hass_device_id]
        except Exception:
            _LOGGER.exception(
                f"Exception while getting device id {call}, {call.data}, i know {hass.data[DOMAIN]['deviceByHassId']}, fyi deviceByID is {hass.data[DOMAIN]['devices']}")
            for id, dev in hass.data[DOMAIN]['deviceByHassId'].items():
                _LOGGER.warning(f"{id}, {dev.__dict__}")
            raise
        if device_ids is None:
            _LOGGER.warning(f"device_id missing from call {call.data}")
            return
        _LOGGER.info(f"Updating these devices {' '.join(device_ids)}")
        if not device_ids or all([i is None for i in device_ids]):
            _LOGGER.warning("Found no valid device ids???")
        for device_id in device_ids:
            if device_id is not None:
                if device_id not in hass.data[DOMAIN]['stick'].duofern_parser.modules['by_code']:
                    _LOGGER.warning(
                        f"{device_id} is not a valid duofern device, I only know {hass.data[DOMAIN]['stick'].duofern_parser.modules['by_code'].keys()}. Gonna handle the other devices in {device_ids} though.")
                    continue
                _LOGGER.info(f"asking {device_id} for update")
                getDuofernStick(hass).command(device_id, 'getStatus')

    def set_update_interval(call: ServiceCall) -> None:
        try:
            period_minutes = call.data.get('period_minutes', None)
            if period_minutes == 0:
                period_minutes = None
                _LOGGER.warning("set period_minutes to 0 - no updates will be triggered automatically")
        except Exception:
            _LOGGER.warning("something went wrong while reading period from parameters")
            return
        getDuofernStick(hass).updating_interval = period_minutes*60 if period_minutes is not None else None

    PAIRING_SCHEMA = vol.Schema({
        vol.Optional('timeout', default=30): cv.positive_int,
    })

    UPDATE_SCHEMA = vol.Schema({
        vol.Optional('all', default=False): bool,
        vol.Optional('device_id', default=list, ): list,
    })

    UPDATE_INTERVAL_SCHEMA = vol.Schema({
        vol.Optional('period_minutes', default=5): cv.positive_float,
    })

    hass.services.async_register(DOMAIN, 'start_pairing', start_pairing, PAIRING_SCHEMA)
    hass.services.async_register(DOMAIN, 'start_unpairing', start_unpairing, PAIRING_SCHEMA)
    hass.services.async_register(DOMAIN, 'sync_devices', sync_devices)
    hass.services.async_register(DOMAIN, 'dump_device_state', dump_device_state)
    hass.services.async_register(DOMAIN, 'ask_for_update', ask_for_update, UPDATE_SCHEMA)
    hass.services.async_register(DOMAIN, 'set_update_interval', set_update_interval, UPDATE_INTERVAL_SCHEMA)
