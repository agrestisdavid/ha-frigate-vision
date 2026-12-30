# Troubleshooting

## Notification remains at “being analyzed” after a storage timeout

An error posting `/api/events/<id>/description` can happen after Frigate has
already saved a completed model response. Version 0.3.10 checks the exact event
once after a failed write. A matching description confirms success; otherwise
the service still returns the analysis with `stored: false` and `store_error`.
It does not repeat inference or silently overwrite a different description.

Re-import the notification Blueprint as well as updating the integration. Its
error path now updates an already-started notification with the same tag before
running optional error actions. It does not send new error pushes for muted,
cooldown-suppressed or shadow events. Existing notifications from older runs
are not replayed by the update.

## Event is not available yet

Symptom: an automation fires immediately, while the Frigate REST event or
snapshot temporarily returns 404.

Frigate can publish `new`, `update`, and `end` MQTT messages for the same event,
and REST availability may trail the first message. Frigate Vision waits
up to the configured recording timeout, then gives the detect event snapshot a
separate five-second fallback window.

## Event was not available in Frigate

Symptom: the notification or the `message` of the service response says “Zum
Zeitpunkt der Analyse war das Ereignis in Frigate nicht verfügbar.”

Every event lookup during the wait returned 404. The response does not say why.
Frigate publishes a tracked object over MQTT before it stores the event, so
possible reasons include:

- the object has not changed position, and Frigate has not stored it;
- the object did not enter the configured `required_zones`;
- the event was deleted;
- Frigate had not stored the event yet and may still do so later.

This is an expected outcome, so the service returns a result with
`event_not_stored: true` and an empty `response_text` instead of an error.
Version 0.5.9 and earlier raised an error, which Home Assistant logged every
time even with `continue_on_error`. If your own automation reacted to that
error, check `event_not_stored` in the response instead. See
[Services](services.md#frigate_visionanalyze_event).

Other failures still raise an error with their own message. The integration
lists the last 50 affected event IDs in the `event_ids` attribute of the state
`frigate_vision.unstored_events`. The state is the number of listed events and
is `0` when there are none. It exists from the setup of the first Frigate Vision
entry until the last one is unloaded, and the list starts empty after a restart.
The Blueprint reads this state to show the message in notifications. A Blueprint
imported with version 0.5.9 already does so and needs no re-import; re-import
an older one.

## Recording frames fall back to an event snapshot

An in-progress event can be visible before Frigate has finalized the recording
segment containing its best frame. HTTP 404 from the recording-snapshot route
is retried for up to 20 seconds by default. `analyze_event` then prefers
Frigate's clean event snapshot without annotations. If that copy is not
available, it uses the normal event snapshot as the final fallback and reports
`image_source: event_snapshot` together with `image_has_overlay: true`.

Video needs the complete time window. If one or more frames remain unavailable,
it reports `media_type: image_fallback`. Check Frigate recording retention,
the camera's `record` role, and segment availability before increasing the
timeout.

## Multi-frame requests restart the model server

Keep video mode disabled until the OpenAI-compatible endpoint can repeatedly
process the configured frame count without restarting. A llama.cpp error such
as `Output buffer size mismatch` is a model-runtime failure, not a Frigate
camera-resolution problem. Still-image analysis remains usable independently.

## The model returns an empty or incomplete description

A reasoning model can spend the entire token limit on internal thinking and
return no final answer, even with HTTP 200. Check the model server for a token
limit stop before increasing camera timeouts. Version 0.3.9 adds this per-integration option;
Server default leaves existing requests unchanged. More tokens alone do not
guarantee that thinking finishes. Separately returned reasoning is intentionally
not stored or sent as a camera description.

### Thinking (reasoning) models

Reasoning models count internal thinking toward `max_tokens`, so the default
of 500 tokens is often exhausted before any answer is produced. Symptoms:

- The error says the model used the token limit thinking before answering.
  The Home Assistant log shows a warning with `finish_reason=length` and the
  prompt/completion token counts.
- The description is cut short. The partial answer is kept, but a warning
  with `finish_reason=length` is logged.
- The description is empty even though the model produced thinking. Thinking
  returned separately (for example in `reasoning_content`) or inline in
  `<think>...</think>` blocks is never stored as a description.

Recommended setup for thinking models, such as a llama.cpp model served
with `--reasoning-format deepseek`:

- Set **Maximum response tokens** to at least 1500 so thinking and the
  description share one budget.
- Prefer **Reasoning: Low** (`low`) for fast descriptions when the model
  supports levels, or keep **Reasoning** on **Server default**
  (`server_default`, the parameter is omitted). Many thinking models do not
  understand `reasoning_effort: "none"` and keep thinking anyway; sending it
  can also make the provider reject the request. Only select **Reasoning: Off**
  when the provider and model are known to support `reasoning_effort: "none"`.
  If the server rejects the request with HTTP 400 or 422, Frigate Vision
  retries once without `reasoning_effort` and logs a warning with the HTTP
  status and the configured value. This fallback also applies to **Off**
  (`none`): the retry omits `reasoning_effort`, so the model then thinks
  according to the server default.

## The model claims it cannot see the image

Check:

- the configured model is vision-capable;
- the endpoint implements OpenAI-compatible multimodal Chat Completions;
- the provider accepts `image_url` data URLs;
- the model identifier is exact.

Frigate Vision sends a JPEG in a multimodal content array. A text-only reply in
this situation usually indicates provider or model routing, not a missing
camera field.

## The Card says no clip exists

The message should appear only when Frigate reports `has_clip: false` or the
clip endpoint confirms HTTP 404/410. Historical or in-progress events may not
have a clip.

A timeout, network failure, or decoder failure has a different message. Do not
add a second event database to work around clip availability; verify the exact
Frigate event and retention policy.

## MP4 or HLS times out

A cold MP4 can remain in the loading state for up to 40 seconds. The HLS
fallback can take up to 60 seconds. Check Home Assistant's Frigate proxy,
Frigate Media Source, retention, reverse-proxy timeouts, and browser codec
support.

## The live tile is blank

Verify that `main` and `sub` match actual go2rtc stream names. A camera display
name and a stream key are not necessarily identical.

Leave both direct go2rtc URL fields empty while diagnosing the integrated
installation. The Card should use the authenticated Home Assistant Frigate
proxy locally and remotely; an external go2rtc URL is not required.

If MSE works but WebRTC does not, the proxy itself is functioning. Check the
ICE candidates advertised by Frigate/go2rtc and reachability of the candidate
and WebRTC media port `8555`. WebRTC is attempted first, but its media plane is
not relayed by Home Assistant. During initial negotiation, a signaling answer
without a media track and a connected/completed ICE state is deliberately
rejected. An initial failure or readiness timeout advances to MSE, which runs
completely through Home Assistant. This diagnostic does not imply that a later
disconnect of an already running WebRTC stream automatically switches to MSE.

If neither WebRTC nor MSE works, check the selected Frigate instance, stream
key, Home Assistant Frigate proxy, and browser console. A direct override can
also introduce mixed-content or certificate failures; remove it to return to
the default proxy path.

For an external browser, `go2rtc_url` is intentionally ignored. Configure
`go2rtc_url_external` only for a deliberate direct deployment; when it is
empty, the Card uses the Home Assistant proxy.

## I can watch the camera but cannot talk or move it

First open a **live** player (not a clip or a recording) and check that the
live controls overlay is enabled in the Card editor for regular live views.
The Doorbell-only card has its own overlay.

- **No PTZ button:** Use WebRTC or MSE. Enable ONVIF/PTZ in Frigate and select
  the correct instance and camera. For a custom stream name, check the camera’s
  `live.streams` mapping. If the panel opens but a command fails, check the
  HA user's control permission for that camera. See [PTZ button](card.md#ptz-button).
- **I can hear the camera but it cannot hear me:** Unmuting the video enables
  listening, not the microphone. Use HTTPS (or localhost), allow microphone
  access, and select a WebRTC stream with a speaker backchannel. If only the
  main stream has one, switch to HD. MSE works for viewing but cannot send
  microphone audio. If a direct stream cannot be verified, use HA proxy
  playback; do not expose another public endpoint. See [Talk to the camera](card.md#talk-to-the-camera).
- **The stream is not offered at all:** when no alias with a backchannel is
  available to select, check [The talk alias is configured but no microphone
  appears](#the-talk-alias-is-configured-but-no-microphone-appears).
- **No camera sound in the Doorbell-only view:** that player starts muted. Use
  the **Camera sound** button. If it turns muted again with *Camera sound is
  off…*, the browser blocked audible playback; tap the button once more. MJPEG
  playback carries no audio at all. See
  [Doorbell-only card](card.md#doorbell-only-card).

## The talk alias is configured but no microphone appears

Symptom: the active Frigate configuration defines the two-way audio alias, but
`frigate_vision/camera_streams` does not return it in the offered stream list,
so the Card shows no microphone for that camera's stream.

A talk alias must be listed in **two** places in the Frigate configuration:
the global `go2rtc.streams` block and the camera's `live.streams` mapping. An
alias present in only one of them is not offered; see the alias lookup under
[Visual editor](card.md#visual-editor) and the requirements under
[Talk to the camera](card.md#talk-to-the-camera).

If both places do list the alias, the Frigate integration is the reason. It
keeps the Frigate configuration in memory from the moment its config entry was
set up, and `frigate_vision/camera_streams` reads exactly that stored copy
rather than a freshly requested Frigate configuration. Reload the Frigate
config entry once from its overflow menu under **Settings → Devices &
services**, then check the offered stream list again and reopen the live popup
if it was already open. A Home Assistant restart is not required.

None of the following is needed for this case: clearing a cache, including the
browser cache, restarting Home Assistant, restarting Frigate or go2rtc, or
restarting the camera. When Frigate does not define the alias at all, add it in
Frigate first; that is a missing configuration, not the stored copy described
here.

## The Card cannot load its central profile

With one loaded Frigate Vision entry, the backend resolves the profile
automatically. With multiple entries, add the exact Frigate Vision
config-entry ID to the affected Card:

```yaml
frigate_vision_entry_id: example-frigate-vision-entry
```

Do not use `frigate_client_id`, a camera entity, or a Frigate event ID in this
field.

## The Card is registered twice

Remove any old manual or HACS Lovelace resource that points to a separate
`frigate-vision-card.js`. The integration loads its own versioned Card.
After removal, restart Home Assistant and hard-refresh the browser.

Do not remove a resource belonging to a different legacy Card.

## Descriptions are missing on old events

Frigate Vision reads `event.data.description`. Historical descriptions stored
only in another integration's private timeline are not migrated. New active
analyses with `store: true` appear on the exact Frigate event after success.

## The config flow is empty

The integration uses a two-step flow with a normal dropdown instead of a
config-entry selector. Confirm the installed integration version, restart Home
Assistant, and reload the frontend. The first step aborts clearly when no
Frigate integration exists.
