"""Frigate Vision integration."""

from __future__ import annotations

from collections.abc import Awaitable, Mapping
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import ConfigEntryNotReady, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er

from .analysis import (
    EventNotStoredError,
    FrigateVisionError,
    RuntimeData,
    analyze_event,
    analyze_event_video,
    analyze_image,
    build_runtime,
    merged_config,
)
from .camera_streams import ws_camera_streams
from .const import (
    ATTR_FRONTEND_REGISTERED,
    ATTR_RUNTIME_ENTRIES,
    ATTR_SERVICES_REGISTERED,
    ATTR_UNSTORED_EVENTS,
    ATTR_WS_REGISTERED,
    CONF_GO2RTC_MODES,
    CONF_GO2RTC_URL,
    CONF_GO2RTC_URL_EXTERNAL,
    DEFAULT_PROMPT,
    DEFAULT_VIDEO_DURATION,
    DEFAULT_VIDEO_PRE_SECONDS,
    DEFAULT_VIDEO_PROMPT,
    DOMAIN,
    MAX_UNSTORED_EVENTS,
    MAX_VIDEO_DURATION,
    MIN_VIDEO_DURATION,
    SERVICE_ANALYZE_EVENT,
    SERVICE_ANALYZE_EVENT_VIDEO,
    SERVICE_ANALYZE_IMAGE,
    UNSTORED_EVENTS_ENTITY,
)
from .doorbell_replies import async_remove_reply_cache, reply_cache, ws_doorbell_replies
from .frontend import async_register_frontend
from .utils import sanitize_go2rtc_modes, validate_go2rtc_url

CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)

EVENT_SCHEMA = vol.Schema(
    {
        vol.Required("event_id"): cv.string,
        vol.Optional("camera_entity"): cv.entity_id,
        vol.Optional("entry_id"): cv.string,
        vol.Optional("prompt", default=DEFAULT_PROMPT): cv.string,
        vol.Optional("store", default=False): cv.boolean,
        vol.Optional("force", default=False): cv.boolean,
    }
)


def _valid_video_window(data: dict[str, Any]) -> dict[str, Any]:
    if data["pre_seconds"] > data["duration_seconds"]:
        raise vol.Invalid("pre_seconds must not exceed duration_seconds")
    return data


VIDEO_EVENT_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Required("event_id"): cv.string,
            vol.Optional("camera_entity"): cv.entity_id,
            vol.Optional("entry_id"): cv.string,
            vol.Optional("prompt", default=DEFAULT_VIDEO_PROMPT): cv.string,
            vol.Optional("store", default=False): cv.boolean,
            vol.Optional("duration_seconds", default=DEFAULT_VIDEO_DURATION): vol.All(
                vol.Coerce(int),
                vol.Range(min=MIN_VIDEO_DURATION, max=MAX_VIDEO_DURATION),
            ),
            vol.Optional("pre_seconds", default=DEFAULT_VIDEO_PRE_SECONDS): vol.All(
                vol.Coerce(int), vol.Range(min=0, max=MAX_VIDEO_DURATION)
            ),
        }
    ),
    _valid_video_window,
)


def _exactly_one_source(data: dict[str, Any]) -> dict[str, Any]:
    sources = ("image_entity", "media_source", "file_path")
    if sum(bool(data.get(key)) for key in sources) != 1:
        raise vol.Invalid(
            "Exactly one of image_entity, media_source or file_path is required"
        )
    return data


IMAGE_SCHEMA = vol.All(
    vol.Schema(
        {
            vol.Optional("image_entity"): cv.entity_id,
            vol.Optional("media_source"): vol.Any(
                cv.string,
                vol.Schema(
                    {
                        vol.Required("media_content_id"): cv.string,
                        vol.Optional("media_content_type"): cv.string,
                        vol.Optional("metadata"): object,
                    },
                    extra=vol.ALLOW_EXTRA,
                ),
            ),
            vol.Optional("file_path"): cv.string,
            vol.Optional("entry_id"): cv.string,
            vol.Optional("prompt", default=DEFAULT_PROMPT): cv.string,
        }
    ),
    _exactly_one_source,
)


def _domain_data(hass: HomeAssistant) -> dict[str, Any]:
    """Return the shared registry and registration flags across config entries."""
    return hass.data.setdefault(
        DOMAIN,
        {
            ATTR_RUNTIME_ENTRIES: {},
            ATTR_SERVICES_REGISTERED: False,
            ATTR_WS_REGISTERED: False,
            ATTR_FRONTEND_REGISTERED: False,
        },
    )


async def async_setup(hass: HomeAssistant, config: dict[str, Any]) -> bool:
    """Initialize domain-level storage."""
    domain_data = _domain_data(hass)
    await async_register_frontend(hass)
    if not domain_data[ATTR_WS_REGISTERED]:
        websocket_api.async_register_command(hass, ws_profile)
        websocket_api.async_register_command(hass, ws_camera_streams)
        websocket_api.async_register_command(hass, ws_doorbell_replies)
        domain_data[ATTR_WS_REGISTERED] = True
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up one Frigate Vision config entry."""
    domain_data = _domain_data(hass)
    # Before anything can fail: automations refer to this state by its fixed name.
    _publish_unstored_events(hass, domain_data.get(ATTR_UNSTORED_EVENTS, []))
    try:
        runtime = await build_runtime(hass, entry)
    except FrigateVisionError as err:
        raise ConfigEntryNotReady(str(err)) from err

    await reply_cache(hass, entry.entry_id).async_load()
    domain_data[ATTR_RUNTIME_ENTRIES][entry.entry_id] = runtime
    # Another entry may have removed the state while this one was still loading.
    _publish_unstored_events(hass, domain_data.get(ATTR_UNSTORED_EVENTS, []))
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    if not domain_data[ATTR_SERVICES_REGISTERED]:
        _register_services(hass)
        domain_data[ATTR_SERVICES_REGISTERED] = True
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload one config entry without affecting Frigate or LLM Vision."""
    domain_data = hass.data.get(DOMAIN, {})
    entries: dict[str, RuntimeData] = domain_data.get(ATTR_RUNTIME_ENTRIES, {})
    entries.pop(entry.entry_id, None)
    if not entries and domain_data.get(ATTR_SERVICES_REGISTERED):
        hass.services.async_remove(DOMAIN, SERVICE_ANALYZE_EVENT)
        hass.services.async_remove(DOMAIN, SERVICE_ANALYZE_EVENT_VIDEO)
        hass.services.async_remove(DOMAIN, SERVICE_ANALYZE_IMAGE)
        domain_data[ATTR_SERVICES_REGISTERED] = False
        _remove_unstored_events(hass)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete cached speech and its settings when the entry is removed."""
    # Home Assistant does not unload an entry whose setup never succeeded.
    if not _domain_data(hass)[ATTR_RUNTIME_ENTRIES]:
        _remove_unstored_events(hass)
    await async_remove_reply_cache(hass, entry.entry_id)


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)


def _runtime_entries(hass: HomeAssistant) -> dict[str, RuntimeData]:
    return hass.data.get(DOMAIN, {}).get(ATTR_RUNTIME_ENTRIES, {})


def _entry_id_for_entity(hass: HomeAssistant, entity_id: str | None) -> str | None:
    if not entity_id:
        return None
    entity = er.async_get(hass).async_get(entity_id)
    return entity.config_entry_id if entity else None


def _resolve_runtime(
    hass: HomeAssistant,
    *,
    entry_id: str | None,
    entity_id: str | None,
) -> RuntimeData:
    entries = _runtime_entries(hass)
    if entry_id:
        runtime = entries.get(entry_id)
        if runtime:
            return runtime
        raise ServiceValidationError(
            "Die angegebene Frigate-Vision-Config-Entry wurde nicht gefunden."
        )

    source_entry_id = _entry_id_for_entity(hass, entity_id)
    if source_entry_id:
        for runtime in entries.values():
            if runtime.frigate_entry.entry_id == source_entry_id:
                return runtime

    if len(entries) == 1:
        return next(iter(entries.values()))
    if not entries:
        raise ServiceValidationError("Frigate Vision ist noch nicht konfiguriert.")
    raise ServiceValidationError(
        "Mehrere Frigate-Vision-Instanzen sind vorhanden. "
        "Bitte entry_id oder eine zuordenbare Kamera angeben."
    )


def _publish_unstored_events(hass: HomeAssistant, events: list[str]) -> None:
    _domain_data(hass)[ATTR_UNSTORED_EVENTS] = events
    hass.states.async_set(
        UNSTORED_EVENTS_ENTITY,
        str(len(events)),
        {"friendly_name": "Frigate Vision unstored events", "event_ids": events},
    )


def _remove_unstored_events(hass: HomeAssistant) -> None:
    if _domain_data(hass).pop(ATTR_UNSTORED_EVENTS, None) is not None:
        hass.states.async_remove(UNSTORED_EVENTS_ENTITY)


def _mark_event_unstored(hass: HomeAssistant, event_id: str, unstored: bool) -> None:
    """Publish events that recent analyses skipped as every lookup was a 404.

    Only the latest outcome of an event counts, so any other result clears it.
    """
    previous: list[str] = _domain_data(hass).get(ATTR_UNSTORED_EVENTS, [])
    if not unstored and event_id not in previous:
        return
    events = [known for known in previous if known != event_id]
    if unstored:
        events = [*events, event_id][-MAX_UNSTORED_EVENTS:]
    _publish_unstored_events(hass, events)


async def _event_service_result(
    hass: HomeAssistant, event_id: str, analysis: Awaitable[dict[str, Any]]
) -> dict[str, Any]:
    """Await an event analysis and translate its errors.

    An event that Frigate does not have is an expected outcome. It returns a
    result, because Home Assistant logs every raised error even when the caller
    uses continue_on_error.
    """
    unstored = False
    try:
        return await analysis
    except EventNotStoredError as err:
        unstored = True
        return {
            "response_text": "",
            "event_id": event_id,
            "stored": False,
            "cached": False,
            "event_not_stored": True,
            "message": str(err),
        }
    except FrigateVisionError as err:
        raise ServiceValidationError(str(err)) from err
    finally:
        _mark_event_unstored(hass, event_id, unstored)


def _register_services(hass: HomeAssistant) -> None:
    def media_source_id(value: Any) -> str | None:
        if isinstance(value, str):
            return value
        if isinstance(value, Mapping):
            media_id = value.get("media_content_id")
            return str(media_id) if media_id else None
        return None

    async def handle_analyze_event(call: ServiceCall) -> dict[str, Any]:
        runtime = _resolve_runtime(
            hass,
            entry_id=call.data.get("entry_id"),
            entity_id=call.data.get("camera_entity"),
        )
        event_id = call.data["event_id"].strip()
        return await _event_service_result(
            hass,
            event_id,
            analyze_event(
                runtime,
                event_id=event_id,
                camera_entity=call.data.get("camera_entity"),
                prompt=call.data["prompt"].strip() or DEFAULT_PROMPT,
                store=call.data["store"],
                force=call.data["force"],
            ),
        )

    async def handle_analyze_image(call: ServiceCall) -> dict[str, Any]:
        runtime = _resolve_runtime(
            hass,
            entry_id=call.data.get("entry_id"),
            entity_id=call.data.get("image_entity"),
        )
        try:
            return await analyze_image(
                runtime,
                image_entity=call.data.get("image_entity"),
                media_source_id=media_source_id(call.data.get("media_source")),
                file_path=call.data.get("file_path"),
                prompt=call.data["prompt"].strip() or DEFAULT_PROMPT,
            )
        except FrigateVisionError as err:
            raise ServiceValidationError(str(err)) from err

    async def handle_analyze_event_video(call: ServiceCall) -> dict[str, Any]:
        runtime = _resolve_runtime(
            hass,
            entry_id=call.data.get("entry_id"),
            entity_id=call.data.get("camera_entity"),
        )
        event_id = call.data["event_id"].strip()
        return await _event_service_result(
            hass,
            event_id,
            analyze_event_video(
                runtime,
                event_id=event_id,
                camera_entity=call.data.get("camera_entity"),
                prompt=call.data["prompt"].strip() or DEFAULT_VIDEO_PROMPT,
                store=call.data["store"],
                duration_seconds=call.data["duration_seconds"],
                pre_seconds=call.data["pre_seconds"],
            ),
        )

    hass.services.async_register(
        DOMAIN,
        SERVICE_ANALYZE_EVENT,
        handle_analyze_event,
        schema=EVENT_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_ANALYZE_EVENT_VIDEO,
        handle_analyze_event_video,
        schema=VIDEO_EVENT_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN,
        SERVICE_ANALYZE_IMAGE,
        handle_analyze_image,
        schema=IMAGE_SCHEMA,
        supports_response=SupportsResponse.ONLY,
    )


def _card_go2rtc_url(config: Mapping[str, Any], key: str) -> str | None:
    """Return a stored go2rtc override only when it is still a valid URL."""
    value = str(config.get(key, "")).strip()
    if not value:
        return None
    try:
        return validate_go2rtc_url(value) or None
    except ValueError:
        return None


def _profile_for_runtime(runtime: RuntimeData) -> dict[str, Any]:
    config = merged_config(runtime.entry)
    return {
        "frigate_client_id": runtime.frigate.instance_id,
        "go2rtc_url": _card_go2rtc_url(config, CONF_GO2RTC_URL),
        "go2rtc_url_external": _card_go2rtc_url(config, CONF_GO2RTC_URL_EXTERNAL),
        "go2rtc_modes": sanitize_go2rtc_modes(str(config.get(CONF_GO2RTC_MODES, ""))),
    }


@websocket_api.websocket_command(
    {
        vol.Required("type"): "frigate_vision/profile",
        vol.Optional("entry_id"): str,
    }
)
@websocket_api.async_response
async def ws_profile(
    hass: HomeAssistant,
    connection: websocket_api.ActiveConnection,
    msg: dict[str, Any],
) -> None:
    """Return only non-secret central Card profile values."""
    try:
        runtime = _resolve_runtime(hass, entry_id=msg.get("entry_id"), entity_id=None)
    except ServiceValidationError as err:
        connection.send_error(msg["id"], "not_found", str(err))
        return
    connection.send_result(msg["id"], {"profile": _profile_for_runtime(runtime)})
