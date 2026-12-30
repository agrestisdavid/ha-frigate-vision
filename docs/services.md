# Services

All three services return response data and can be used with
`response_variable` in Home Assistant actions.

## `frigate_vision.analyze_event`

Analyze one exact Frigate event. The configured default prefers a
recording/main-stream frame, then tries the clean event snapshot and finally
the normal annotated event snapshot.

```yaml
action: frigate_vision.analyze_event
data:
  event_id: example-event-id
  camera_entity: camera.driveway
  prompt: >-
    Describe only what is visibly happening in one short sentence.
  store: true
  force: false
response_variable: analysis
```

Inputs:

| Field | Required | Meaning |
| --- | --- | --- |
| `event_id` | yes | Exact Frigate event ID |
| `camera_entity` | no | Frigate camera used for routing and key-frame URL |
| `entry_id` | no | Frigate Vision config entry when more than one exists |
| `prompt` | no | Analysis instruction |
| `store` | no | Store a successful new description in Frigate |
| `force` | no | Ignore an existing description and analyze again |

When `force` is false, the event is re-read on every readiness attempt. If a
description appears, it is returned as a cache hit without a model call.

The frame time is selected from `data.snapshot_frame_time`, then
`data.frame_time`, then `start_time`. Recording readiness uses the configured
timeout, 20 seconds by default. HTTP 404, 408, 425, 429, 5xx, connection
errors, timeouts, and empty images are retried. After that deadline, the detect
snapshot gets a separate five-second fallback window. Authentication failures
never fall back silently.

If every event lookup during the whole wait, including the fallback window,
returns 404, the service does not fail. It returns a result without a
description, and Home Assistant logs no error:

```yaml
response_text: ""
event_id: example-event-id
stored: false
cached: false
event_not_stored: true
message: "Frigate-Ereignis example-event-id: Zum Zeitpunkt der Analyse war das Ereignis in Frigate nicht verfügbar."
```

No other response fields are present, and `event_not_stored` appears only in
this case. **Automations that reacted to the error in version 0.5.9 or earlier
must now check `event_not_stored`**, for example with
`{{ analysis.event_not_stored | default(false) }}`.

The event ID is also listed in the `event_ids` attribute of
`frigate_vision.unstored_events` until a later call for that event ends
differently. All other failures still raise an error. This includes a wait in
which a single lookup succeeded or failed differently, such as with a 5xx, a
connection error, or a 404 from the login. All of this also applies to
`analyze_event_video`.

Provider errors are not retried, including 401, 500, timeout, invalid JSON, and
empty model output. This prevents duplicate model cost. Frigate is written
once only after a non-empty response.

Concurrent non-forced calls for the same event share one analysis. Concurrent
callers requesting storage also share one description write. For both event
services, an unconfirmed write does **not** discard a completed analysis:
`response_text` remains usable, `stored` is `false`, and `store_error` explains
the storage failure. An ordinary `store: false` result has no storage error.

## `frigate_vision.analyze_event_video`

Analyze an exact one-frame-per-second recording window:

```yaml
action: frigate_vision.analyze_event_video
data:
  event_id: example-event-id
  camera_entity: camera.driveway
  prompt: Describe the visible movement in chronological order.
  duration_seconds: 15
  pre_seconds: 5
  store: false
response_variable: analysis
```

`duration_seconds` accepts 5–15 and defaults to 15. `pre_seconds` defaults to
5 and cannot exceed the duration. A 15/5 request samples 15 frames at offsets
`-5` through `+9`, representing the half-open interval `[best-5, best+10)`.
The camera and best-frame timestamp are captured once when the service starts.

Frames are reduced to at most 1080 pixels high without upscaling; width follows
the recording aspect ratio. Fifteen frames are the tested stable maximum for
this release. The video provider request has its own configurable timeout,
180 seconds by default, after the separate recording-readiness window.
If the Base64 size of the collected frames already exceeds the 25 MB request
limit, frame collection stops before calling the provider. The final serialized
request is still checked because the JSON and prompt also take up space.

Identical concurrent calls share frame acquisition and one provider request.
An existing still-image description does not suppress video analysis. If the
complete recording window cannot be assembled within the recording readiness
timeout, a fresh normal event-image analysis is returned with
`media_type: image_fallback`. Provider, authentication, and payload-limit
errors remain visible and do not trigger that fallback.

## `frigate_vision.analyze_image`

Analyze one explicitly allowed still-image source:

```yaml
action: frigate_vision.analyze_image
data:
  image_entity: camera.driveway
  prompt: Describe the visible scene.
response_variable: analysis
```

Provide exactly one of:

- `image_entity`: a `camera.*` or `image.*` entity;
- `media_source`: a Home Assistant `media-source://` item;
- `file_path`: a local image below `allowlist_external_dirs`.

Arbitrary remote image URLs are intentionally unsupported.

## Response

```yaml
response_text: "A person walks toward the entrance."
event_id: example-event-id
key_frame: /api/frigate/frigate/notifications/example-event-id/snapshot.jpg
stored: true
cached: false
image_source: recording
source_frame_time: 1720000000.125
image_has_overlay: false
sub_label: Alex
sub_label_score: 0.98
duration_ms: 1842
```

For `analyze_image`, `event_id` is `null` and `stored` is always false.
`duration_ms` includes source-readiness waiting for event analysis.

Event services refresh Frigate metadata once after a new model response and
return the latest `sub_label` and `sub_label_score`. This captures face
recognition that completed while the image or video was being analyzed. The
refresh is best-effort and never invalidates an otherwise successful analysis.
The identity is not appended to the provider prompt or stored AI description.
`analyze_image` returns both fields as `null` because it has no Frigate event.

Video results additionally return `media_type`, `frame_count`, `window_start`,
and `window_end`. A cached event result has `image_source: null`, because no
image was read, and `image_has_overlay: null`. Recording frames and Frigate's
clean event snapshot report `image_has_overlay: false`; the annotated
last-resort event fallback reports `true`. `key_frame` remains the authenticated
notification snapshot URL and is not a claim about the bytes that were
analyzed.
