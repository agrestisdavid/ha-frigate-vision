# Frigate Vision

![Frigate Vision: violet eye with wings](custom_components/frigate_vision/brand/icon.png)

Frigate Vision is a Home Assistant custom integration for analyzing exact
Frigate event recording frames with an OpenAI-compatible multimodal endpoint. The
single HACS package also ships the `custom:frigate-vision-card` frontend module
and a reusable notification Blueprint.

Frigate Vision is independent of LLM Vision:

- Frigate remains the canonical source for events, clips, and descriptions.
- Recording/main-stream frames are preferred. Frigate's clean event snapshot
  is the first fallback; the annotated event snapshot is used only as a final
  compatibility fallback.
- Event video analysis sends 5–15 exact 1-fps recording frames, reduced to at
  most 1080 pixels high without upscaling, instead of an opaque MP4 upload.
- Video provider requests use a separate 180-second default timeout.
- Concurrent requests for the same event share one model analysis.
- Descriptions are written only after a successful, non-empty model response.
- Frigate face-recognition sub-labels are refreshed after event analysis and
  exposed without sending a person's identity to the model provider.
- The bundled Card has its own custom elements and deep-link key.
- No provider credentials, fixed hosts, or private addresses are embedded in
  the Card or Blueprint.

**New in 0.5.0:** In the [Doorbell-only card](https://agrestisdavid.github.io/ha-frigate-vision/card/#doorbell-only-card),
**Camera sound** and **Start talking** work without a call: the player starts
muted, listening and talking stay independent, and the live video keeps running
after you hang up. A [quick reply](https://agrestisdavid.github.io/ha-frigate-vision/card/#doorbell-calls-and-quick-replies)
silences the local ringtone without ending the call, so you can still answer
or decline. You can keep the two bundled German replies or use a Home Assistant
`tts.*` entity to prepare up to three custom replies of 120 characters each.
Update Frigate Vision in HACS and restart Home Assistant; no Card migration, new
Lovelace resource or Blueprint re-import is needed.

**New in 0.4.2:** An active [Doorbell call](https://agrestisdavid.github.io/ha-frigate-vision/card/#doorbell-calls-and-quick-replies)
survives entering and leaving the Card's fullscreen view on browsers that
support element fullscreen: the live image, camera sound, microphone and the
hang-up control stay together, and returning does not end the call. Closing the
popup itself still ends it. No dashboard change or Blueprint re-import is
needed.

**New in 0.4.1:** Set up [Doorbell calls and quick replies](https://agrestisdavid.github.io/ha-frigate-vision/card/#doorbell-calls-and-quick-replies) in a live view or a dedicated single-camera card. Answer, mute your microphone, or send a prerecorded German reply.

**New in 0.4.0:** Use the [PTZ controls](https://agrestisdavid.github.io/ha-frigate-vision/card/#ptz-button)
or [talk to the camera](https://agrestisdavid.github.io/ha-frigate-vision/card/#talk-to-the-camera)
from a single live view or a multiview tile. Opening the Card does not move a
camera or request the microphone.

**Upgrade from 0.3.13:** Update Frigate Vision in HACS, restart Home Assistant,
then reload the dashboard. No Card migration, new Lovelace resource, or
Blueprint re-import is needed.

**Multiple Frigate instances (0.3.12):** The Card reads clips and event metadata from the
same Frigate instance. If multiple instances are available, see
[selecting a Card profile](docs/card.md#multiple-frigate-vision-entries).
No Blueprint re-import or configuration migration is required for this fix.

**Alarm-based intervals (introduced in 0.3.11):** Existing automations keep their fixed cooldown. To use
[alarm-based notification intervals](docs/blueprint.md#alarm-based-notification-intervals),
re-import the notification Blueprint after updating in HACS, configure a
restoring date-and-time helper, and enable the option. No migration is required.

Since `0.3.10`, the integration preserves completed analyses when saving to Frigate times out. It checks
whether the exact description was already saved and reports unconfirmed storage
separately. The updated Blueprint also replaces a pending notification with an
error update when analysis fails. Re-import the Blueprint after updating HACS.

`0.3.9` added **Reasoning: Server default / Off** to the integration settings.
Compatible providers can disable internal thinking for image and video analyses,
preventing it from consuming the budget intended for short camera descriptions.
Existing installations keep the server default; the default token limit remains
500. See [Configuration and providers](docs/configuration.md#options).

The per-camera **Ultra-Wide** Card option introduced in `0.3.8` remains available;
see the [Card documentation](docs/card.md#ultra-wide-cameras-in-multiview).

Home Assistant 2026.3 or newer displays the bundled violet winged-eye brand
images directly. The German beta-test checklist for
`0.3.5-beta.1` is kept in [Beta-Test: 0.3.5-beta.1](docs/beta-testing.md) as a
reference for the productive installation, testing, and manual-downgrade
procedure used during the beta phase.

## Installation with HACS

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=agrestisdavid&repository=ha-frigate-vision&category=integration)

1. Use the button above, or add `agrestisdavid/ha-frigate-vision` to HACS
   manually as a custom repository with category **Integration**.
2. Download Frigate Vision and restart Home Assistant.
3. Open **Settings → Devices & services → Add integration**, search for
   **Frigate Vision**, and complete the two-step config flow.
4. Add a Manual card with `type: custom:frigate-vision-card`. No separate
   Lovelace resource is required.

If a split Frigate Vision 0.1.x test Card was installed previously, remove only
that separate Lovelace resource before loading the bundled Card. Do not remove an LLM
Vision or legacy timeline Card resource.

The config flow first selects an existing Frigate config entry, then asks for
the OpenAI-compatible endpoint, API key, model, analysis limits, and optional
advanced go2rtc overrides. Leave both direct go2rtc URL fields empty to use the
authenticated Home Assistant Frigate proxy, which is the default for local and
remote Home Assistant access.

## Live streaming

- **Move a camera:** On a supported Frigate camera, open **PTZ**, then tap an
  arrow or **+ / −**. Each movement is followed by a Stop request. The panel
  shows only the controls the camera reports.
- **Talk to a camera:** On a WebRTC stream with a speaker backchannel, tap the
  microphone to start and again to stop, or set `talk_mode: hold` for push-to-talk.
  Listening alone does not need microphone permission. MSE remains listen-only.

The bundled Card tries WebRTC first and falls back to MSE before continuing
through the remaining configured transports. A separate external go2rtc URL is
not required when the Card is opened through Home Assistant.

WebRTC signaling uses the Home Assistant path, but its media connection still
depends on reachable ICE candidates and go2rtc's WebRTC port `8555`. During
initial negotiation, a signaling answer alone is not considered success: the
Card waits for a media track and a connected/completed ICE state. An initial
failure or readiness timeout cleans up that attempt and falls back to MSE,
whose complete media path runs through Home Assistant.

Direct internal or external go2rtc URLs remain available only as advanced
overrides for trusted reverse-proxy or standalone deployments. The direct MP4,
HLS, and MJPEG transports are used only with such an override; proxy mode uses
WebRTC followed by MSE. `go2rtc_url` applies only to local clients. An external
client uses `go2rtc_url_external` when explicitly configured and otherwise
uses the Home Assistant proxy; it never falls back to the local direct URL.

With one Frigate Vision config entry, the Card selects its central profile
automatically. With multiple entries, set `frigate_vision_entry_id` on each
Card to the exact Frigate Vision config-entry ID. Existing LLM Vision
integrations, Cards, and automations remain independent and can continue
running in parallel.

## Services

`frigate_vision.analyze_event` analyzes the recording/main-stream frame at the
best timestamp of an exact Frigate event ID and falls back to its detect
snapshot. With `store: true`, a successful description is stored on that
event. Existing descriptions are returned as cache hits unless `force: true`
is requested.

`frigate_vision.analyze_event_video` analyzes a 1-fps recording window around
the best event frame. The default is 15 seconds, with five seconds before and
ten seconds after that frame. If the complete recording window is unavailable,
the service returns a marked single-image fallback.

`frigate_vision.analyze_image` analyzes exactly one camera/image entity, Home
Assistant Media Source, or allowlisted local image file. Arbitrary remote image
URLs are intentionally rejected.

All three services return response data:

```yaml
response_text: "A person walks toward the entrance."
event_id: "example-event-id"
key_frame: "/api/frigate/example/notifications/example-event-id/snapshot.jpg"
stored: true
cached: false
image_source: recording
source_frame_time: 1720000000.125
image_has_overlay: false
sub_label: Alex
sub_label_score: 0.98
duration_ms: 1842
```

## Notification Blueprint

[![Open your Home Assistant instance and show the Blueprint import dialog with the Frigate Vision Blueprint pre-filled.](https://my.home-assistant.io/badges/blueprint_import.svg)](https://my.home-assistant.io/redirect/blueprint_import/?blueprint_url=https%3A%2F%2Fgithub.com%2Fagrestisdavid%2Fha-frigate-vision%2Fblob%2Fmain%2Fblueprints%2Fautomation%2Ffrigate_vision%2Fevent_notification.yaml)

The Blueprint is located at
[`blueprints/automation/frigate_vision/event_notification.yaml`](https://github.com/agrestisdavid/ha-frigate-vision/blob/main/blueprints/automation/frigate_vision/event_notification.yaml).
Importing it does not create an automation. Its default `shadow` mode analyzes
without notifications or Frigate writes.

In `active` mode, allowed events are analyzed sequentially. Mute and cooldown
settings suppress only notifications; analysis continues. By default, a
dedicated restoring timer helper is required when the fixed notification
cooldown is greater than zero.

Optional **alarm-based intervals** provide a separate cooldown for every alarm
state: `armed_home` defaults to 30 minutes, `armed_away` to 5 minutes, and all
other states inherit the fixed cooldown unless overridden. Changes apply to
the next event, measured from the last notification start. This mode needs a
dedicated restoring date-and-time helper instead of the timer, even for
interval 0. It never sends a push on an alarm-state change alone. Re-import the
Blueprint and explicitly enable the option; see the
[setup and state table](docs/blueprint.md#alarm-based-notification-intervals).

The initial and completed notification use the same tag. The initial push uses
Frigate's lightweight thumbnail, while the completed push uses the stored
event snapshot. Both relative URLs deliberately have no query parameters,
because the iOS notification attachment loader treats them as part of a path
and can otherwise receive HTTP 404 from the Home Assistant Frigate proxy.

## Documentation

The complete installation, configuration, Card, Blueprint, service reference,
troubleshooting, security, architecture, and development documentation is
published at:

<https://agrestisdavid.github.io/ha-frigate-vision/>

## Development

Follow the [complete local setup and validation instructions](docs/development.md)
for Python 3.12, Node.js 24, and the pinned development/documentation dependencies.
Install Chromium with `npx playwright install chromium` after `npm ci` and before
`npm run verify`; installing the npm packages alone does not install the browser.
The validation includes Python checks, actual Chromium rendering tests, vendor
reproducibility checks, and a strict documentation build.

## License

Frigate Vision is licensed under the [MIT License](LICENSE). Third-party
runtime notices are listed in [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
