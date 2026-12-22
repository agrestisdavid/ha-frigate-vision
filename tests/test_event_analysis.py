"""Behavior tests for event readiness and event-scoped single-flight."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = ROOT / "custom_components" / "frigate_vision"


def _module(name: str, **attributes):
    module = types.ModuleType(name)
    module.__dict__.update(attributes)
    sys.modules[name] = module
    return module


def load_analysis():
    """Load analysis.py with small dependency stubs instead of Home Assistant."""
    package_name = "frigate_vision_event_test"
    package = _module(package_name)
    package.__path__ = [str(COMPONENT)]

    const_spec = importlib.util.spec_from_file_location(
        f"{package_name}.const",
        COMPONENT / "const.py",
    )
    const_module = importlib.util.module_from_spec(const_spec)
    sys.modules[const_spec.name] = const_module
    const_spec.loader.exec_module(const_module)

    utils_spec = importlib.util.spec_from_file_location(
        f"{package_name}.utils",
        COMPONENT / "utils.py",
    )
    utils_module = importlib.util.module_from_spec(utils_spec)
    sys.modules[utils_spec.name] = utils_module
    utils_spec.loader.exec_module(utils_module)

    class ClientError(Exception):
        pass

    class ClientResponseError(ClientError):
        def __init__(self, status: int) -> None:
            super().__init__(str(status))
            self.status = status

    class ClientTimeout:
        def __init__(self, total: float) -> None:
            self.total = total

    _module(
        "aiohttp",
        ClientError=ClientError,
        ClientResponse=object,
        ClientResponseError=ClientResponseError,
        ClientTimeout=ClientTimeout,
    )

    homeassistant = _module("homeassistant")
    homeassistant.__path__ = []
    components = _module("homeassistant.components")
    components.__path__ = []
    media_source = _module(
        "homeassistant.components.media_source",
        is_media_source_id=lambda _value: True,
        async_resolve_media=None,
    )
    components.media_source = media_source
    _module("homeassistant.components.camera", async_get_image=None)
    _module("homeassistant.components.image", async_get_image=None)
    media_player = _module("homeassistant.components.media_player")
    media_player.__path__ = []
    _module(
        "homeassistant.components.media_player.browse_media",
        async_process_play_media_url=lambda value: value,
    )
    _module("homeassistant.config_entries", ConfigEntry=object)
    _module("homeassistant.const", CONF_URL="url")
    _module("homeassistant.core", HomeAssistant=object)
    helpers = _module("homeassistant.helpers")
    helpers.__path__ = []
    _module(
        "homeassistant.helpers.aiohttp_client",
        async_get_clientsession=lambda _hass: None,
    )

    class UnidentifiedImageError(Exception):
        pass

    class FakeImage:
        def __init__(self, width: int, height: int) -> None:
            self.width = width
            self.height = height

        def __enter__(self):
            return self

        def __exit__(self, _exc_type, _exc, _traceback):
            return False

        def load(self) -> None:
            return None

        def convert(self, _mode: str):
            return self

        def resize(self, size, _resampling):
            return FakeImage(*size)

        def save(self, output, **_kwargs) -> None:
            output.write(f"fake:{self.width}x{self.height}".encode())

    class ImageStub:
        class DecompressionBombError(Exception):
            pass

        class Resampling:
            LANCZOS = 1

        @staticmethod
        def open(stream):
            value = stream.getvalue().decode(errors="ignore")
            if not value.startswith("fake:") or "x" not in value:
                raise UnidentifiedImageError
            width, height = value.removeprefix("fake:").split("x", 1)
            return FakeImage(int(width), int(height))

    _module("PIL", Image=ImageStub, UnidentifiedImageError=UnidentifiedImageError)

    class URL:
        def __init__(self, value: str) -> None:
            self.value = value

        def __truediv__(self, path: str):
            return URL(f"{self.value.rstrip('/')}/{path}")

        def __str__(self) -> str:
            return self.value

    _module("yarl", URL=URL)

    analysis_spec = importlib.util.spec_from_file_location(
        f"{package_name}.analysis",
        COMPONENT / "analysis.py",
    )
    analysis_module = importlib.util.module_from_spec(analysis_spec)
    sys.modules[analysis_spec.name] = analysis_module
    analysis_spec.loader.exec_module(analysis_module)
    return analysis_module


class FakeHass:
    def async_create_task(self, coroutine, name=None):
        return asyncio.create_task(coroutine, name=name)

    async def async_add_executor_job(self, target, *args):
        return target(*args)


class FakeEntry:
    def __init__(self) -> None:
        self.background_tasks = 0
        self.data = {"event_image_source": "event_snapshot"}
        self.options = {}

    def async_create_background_task(self, _hass, coroutine, name):
        self.background_tasks += 1
        return asyncio.create_task(coroutine, name=name)


class FakeProvider:
    def __init__(self, module, error=None, wait=False) -> None:
        self.module = module
        self.error = error
        self.wait = wait
        self.calls = 0
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.video_target_height = 1080
        self.video_frames = []
        self.images = []
        self.prompts = []

    async def analyze(self, snapshot: bytes, prompt: str) -> str:
        self.calls += 1
        self.images.append(snapshot)
        self.prompts.append(prompt)
        self.started.set()
        if self.wait:
            await self.release.wait()
        if self.error is not None:
            raise self.error
        return "Eine Person geht zur Einfahrt."

    async def analyze_video_frames(self, frames, prompt: str) -> str:
        self.calls += 1
        self.video_frames = list(frames)
        self.prompts.append(prompt)
        self.started.set()
        if self.wait:
            await self.release.wait()
        if self.error is not None:
            raise self.error
        return "Eine Person geht durch die Szene."


class FakeFrigate:
    def __init__(
        self,
        event_outcomes,
        snapshot_outcomes,
        recording_outcomes=None,
        clean_snapshot_outcomes=None,
    ) -> None:
        self.event_outcomes = list(event_outcomes)
        self.snapshot_outcomes = list(snapshot_outcomes)
        self.clean_snapshot_outcomes = list(
            snapshot_outcomes
            if clean_snapshot_outcomes is None
            else clean_snapshot_outcomes
        )
        self.event_calls = 0
        self.event_timeouts = []
        self.snapshot_calls = 0
        self.clean_snapshot_calls = 0
        self.recording_calls = 0
        self.recording_requests = []
        self.recording_timeouts = []
        self.recording_outcomes = list(recording_outcomes or [b"recording-jpeg"])
        self.write_calls = 0
        self.descriptions = []

    @staticmethod
    def _next(outcomes):
        value = outcomes.pop(0) if len(outcomes) > 1 else outcomes[0]
        if isinstance(value, BaseException):
            raise value
        return value

    async def get_event(self, _event_id: str, *, timeout: float):
        self.event_calls += 1
        self.event_timeouts.append(timeout)
        return self._next(self.event_outcomes)

    async def get_snapshot(self, _event_id: str, *, timeout: float):
        self.snapshot_calls += 1
        return self._next(self.snapshot_outcomes)

    async def get_clean_snapshot(self, _event_id: str, *, timeout: float):
        self.clean_snapshot_calls += 1
        return self._next(self.clean_snapshot_outcomes)

    async def get_recording_snapshot(
        self, _event_id: str, camera: str, frame_time: float, *, timeout: float
    ):
        self.recording_calls += 1
        self.recording_requests.append((camera, frame_time))
        self.recording_timeouts.append(timeout)
        return self._next(self.recording_outcomes)

    async def set_description(self, _event_id: str, _description: str) -> None:
        self.write_calls += 1
        self.descriptions.append(_description)

    @staticmethod
    def key_frame_url(event_id: str, _camera_entity: str | None) -> str:
        return f"/snapshot/{event_id}.jpg"


class Clock:
    def __init__(self) -> None:
        self.value = 0.0

    def monotonic(self) -> float:
        return self.value

    async def sleep(self, delay: float) -> None:
        self.value += delay


class SequenceProvider:
    def __init__(self) -> None:
        self.calls = 0

    async def analyze(self, _snapshot: bytes, _prompt: str) -> str:
        self.calls += 1
        return f"description-{self.calls}"


class BlockingWriteFrigate(FakeFrigate):
    def __init__(self, event) -> None:
        super().__init__([event], [b"jpeg"])
        self.first_write_started = asyncio.Event()
        self.release_first_write = asyncio.Event()

    async def set_description(self, event_id: str, description: str) -> None:
        await super().set_description(event_id, description)
        if self.write_calls == 1:
            self.first_write_started.set()
            await self.release_first_write.wait()


class FailedWriteFrigate(FakeFrigate):
    """Simulate a lost HTTP response, including commit-before-timeout."""

    def __init__(self, event, module, outcome):
        super().__init__([event], [jpeg()], [jpeg()])
        self.module = module
        self.outcome = outcome

    async def set_description(self, event_id: str, description: str) -> None:
        await super().set_description(event_id, description)
        if self.outcome == "cancelled":
            raise asyncio.CancelledError
        if self.outcome == "unreachable":
            self.event_outcomes = [self.module.FrigateEventError("Read timed out")]
        else:
            self.event_outcomes = [
                {
                    "id": "different-event"
                    if self.outcome == "wrong_event"
                    else event_id,
                    "data": {
                        "description": description
                        if self.outcome in ("committed", "wrong_event")
                        else "A different description"
                    },
                }
            ]
        raise self.module.FrigateEventError("Write timed out")


class EarlyVideoAuthFrigate(FakeFrigate):
    def __init__(self, event, module) -> None:
        super().__init__([event], [jpeg()])
        self.module = module
        self.cancelled_siblings = 0
        self.block_siblings = asyncio.Event()

    async def get_recording_snapshot(
        self, _event_id: str, camera: str, frame_time: float, *, timeout: float
    ):
        self.recording_calls += 1
        self.recording_requests.append((camera, frame_time))
        self.recording_timeouts.append(timeout)
        if frame_time == 100.0:
            raise self.module.FrigateAuthenticationError(
                "permanent auth-header failure without status"
            )
        try:
            await self.block_siblings.wait()
        except asyncio.CancelledError:
            self.cancelled_siblings += 1
            raise


ANALYSIS = load_analysis()


def jpeg(width: int = 640, height: int = 360) -> bytes:
    return f"fake:{width}x{height}".encode()


def jpeg_size(image_bytes: bytes) -> tuple[int, int]:
    width, height = image_bytes.decode().removeprefix("fake:").split("x", 1)
    return int(width), int(height)


class EventAnalysisTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.analysis = ANALYSIS
        cls.event_id = "example-event-id"

    def runtime(self, frigate, provider):
        return self.analysis.RuntimeData(
            hass=FakeHass(),
            entry=FakeEntry(),
            frigate_entry=None,
            provider=provider,
            frigate=frigate,
        )

    def recording_runtime(self, frigate, provider):
        runtime = self.runtime(frigate, provider)
        runtime.entry.data = {
            "event_image_source": "recording_preferred",
            "recording_wait_timeout": 20,
        }
        return runtime

    def test_event_frame_time_uses_strict_precedence(self) -> None:
        event = {
            "data": {"snapshot_frame_time": "12.5", "frame_time": 11},
            "start_time": 10,
        }
        self.assertEqual(self.analysis.event_frame_time(event), 12.5)
        event["data"]["snapshot_frame_time"] = float("nan")
        self.assertEqual(self.analysis.event_frame_time(event), 11)
        event["data"]["frame_time"] = True
        self.assertEqual(self.analysis.event_frame_time(event), 10)
        event["start_time"] = float("inf")
        self.assertIsNone(self.analysis.event_frame_time(event))

    def test_event_sub_label_normalizes_api_and_mqtt_formats(self) -> None:
        self.assertEqual(
            self.analysis.event_sub_label(
                {
                    "sub_label": " Alex ",
                    "data": {"sub_label_score": "0.98"},
                }
            ),
            ("Alex", 0.98),
        )
        self.assertEqual(
            self.analysis.event_sub_label({"sub_label": ["Jamie", 0.91]}),
            ("Jamie", 0.91),
        )
        self.assertEqual(
            self.analysis.event_sub_label(
                {"sub_label": "Alex", "sub_label_score": 0.96}
            ),
            ("Alex", 0.96),
        )
        for event in (
            {"sub_label": None},
            {"sub_label": [None, 0.9]},
            {"sub_label": ""},
        ):
            with self.subTest(event=event):
                self.assertEqual(self.analysis.event_sub_label(event), (None, None))
        self.assertEqual(
            self.analysis.event_sub_label(
                {"sub_label": "Alex", "data": {"sub_label_score": 1.5}}
            ),
            ("Alex", None),
        )

    async def test_analysis_refreshes_a_late_face_recognition(self) -> None:
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {"frame_time": 101.5},
        }
        recognized_event = {
            **event,
            "sub_label": "Alex",
            "data": {"frame_time": 101.5, "sub_label_score": 0.98},
        }
        frigate = FakeFrigate([event, recognized_event], [jpeg()])
        provider = FakeProvider(self.analysis)

        result = await self.analysis.analyze_event(
            self.runtime(frigate, provider),
            event_id=self.event_id,
            camera_entity=None,
            prompt="Describe only what is visible.",
            store=False,
            force=False,
        )

        self.assertEqual(result["sub_label"], "Alex")
        self.assertEqual(result["sub_label_score"], 0.98)
        self.assertEqual(frigate.event_calls, 2)
        self.assertNotIn("Alex", provider.prompts[0])

    async def test_sub_label_refresh_failure_keeps_successful_analysis(self) -> None:
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "sub_label": "Alex",
            "data": {"sub_label_score": 0.91},
        }
        unavailable = self.analysis.FrigateEventError(
            "metadata unavailable",
            transient=True,
        )
        frigate = FakeFrigate([event, unavailable], [jpeg()])

        result = await self.analysis.analyze_event(
            self.runtime(frigate, FakeProvider(self.analysis)),
            event_id=self.event_id,
            camera_entity=None,
            prompt="Describe.",
            store=False,
            force=False,
        )

        self.assertEqual(result["sub_label"], "Alex")
        self.assertEqual(result["sub_label_score"], 0.91)
        self.assertEqual(frigate.event_calls, 2)

    async def test_cached_event_returns_existing_sub_label_without_provider(
        self,
    ) -> None:
        event = {
            "id": self.event_id,
            "sub_label": "Alex",
            "data": {
                "description": "Already described.",
                "sub_label_score": 0.97,
            },
        }
        frigate = FakeFrigate([event], [jpeg()])
        provider = FakeProvider(self.analysis)

        result = await self.analysis.analyze_event(
            self.runtime(frigate, provider),
            event_id=self.event_id,
            camera_entity=None,
            prompt="Describe.",
            store=False,
            force=False,
        )

        self.assertTrue(result["cached"])
        self.assertEqual(result["sub_label"], "Alex")
        self.assertEqual(result["sub_label_score"], 0.97)
        self.assertEqual(frigate.event_calls, 1)
        self.assertEqual(provider.calls, 0)

    async def test_cached_description_skips_media_for_both_image_policies(
        self,
    ) -> None:
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 1720000000.5,
            "data": {
                "description": "Already described.",
                "snapshot_frame_time": 1720000003.25,
            },
        }
        for policy in ("event_snapshot", "recording_preferred"):
            with self.subTest(policy=policy):
                frigate = FakeFrigate([event], [jpeg()])
                provider = FakeProvider(self.analysis)
                runtime = (
                    self.recording_runtime(frigate, provider)
                    if policy == "recording_preferred"
                    else self.runtime(frigate, provider)
                )

                result = await self.analysis.analyze_event(
                    runtime,
                    event_id=self.event_id,
                    camera_entity=None,
                    prompt="Describe.",
                    store=True,
                    force=False,
                )

                result.pop("duration_ms")
                self.assertEqual(
                    result,
                    {
                        "response_text": "Already described.",
                        "event_id": self.event_id,
                        "key_frame": f"/snapshot/{self.event_id}.jpg",
                        "stored": False,
                        "store_error": None,
                        "cached": True,
                        "image_source": None,
                        "source_frame_time": 1720000003.25,
                        "image_has_overlay": None,
                        "sub_label": None,
                        "sub_label_score": None,
                    },
                )
                self.assertEqual(frigate.event_calls, 1)
                self.assertEqual(frigate.recording_calls, 0)
                self.assertEqual(frigate.clean_snapshot_calls, 0)
                self.assertEqual(frigate.snapshot_calls, 0)
                self.assertEqual(frigate.write_calls, 0)
                self.assertEqual(provider.calls, 0)

    async def test_direct_image_result_has_null_sub_label_fields(self) -> None:
        runtime = self.runtime(FakeFrigate([{}], [jpeg()]), FakeProvider(self.analysis))
        with patch.object(
            self.analysis,
            "load_entity_image",
            AsyncMock(return_value=(jpeg(), "/image.jpg")),
        ):
            result = await self.analysis.analyze_image(
                runtime,
                image_entity="camera.driveway",
                media_source_id=None,
                file_path=None,
                prompt="Describe.",
            )

        self.assertIsNone(result["sub_label"])
        self.assertIsNone(result["sub_label_score"])

    def test_image_resize_never_upscales_and_preserves_panorama_ratio(self) -> None:
        small = self.analysis._prepare_jpeg(jpeg(640, 360), 1280)
        panorama = self.analysis._prepare_jpeg(jpeg(5120, 1552), 2048)
        self.assertEqual(jpeg_size(small), (640, 360))
        self.assertEqual(jpeg_size(panorama), (2048, 621))

    def test_video_resize_limits_height_without_upscaling(self) -> None:
        standard = self.analysis._prepare_jpeg(jpeg(3840, 2160), 0, 1080)
        panorama = self.analysis._prepare_jpeg(jpeg(5120, 1552), 0, 1080)
        smaller = self.analysis._prepare_jpeg(jpeg(1280, 720), 0, 1080)
        self.assertEqual(jpeg_size(standard), (1920, 1080))
        self.assertEqual(jpeg_size(panorama), (3563, 1080))
        self.assertEqual(jpeg_size(smaller), (1280, 720))

    async def test_recording_snapshot_is_preferred_and_reported(self) -> None:
        event = {
            "id": self.event_id,
            "camera": "wide_driveway",
            "start_time": 100.0,
            "data": {"snapshot_frame_time": 105.25},
        }
        recording_image = jpeg()
        frigate = FakeFrigate([event], [b"detect"], [recording_image])
        provider = FakeProvider(self.analysis)

        result = await self.analysis.analyze_event(
            self.recording_runtime(frigate, provider),
            event_id=self.event_id,
            camera_entity="camera.driveway",
            prompt="Describe.",
            store=False,
            force=False,
        )

        self.assertEqual(frigate.recording_requests, [("wide_driveway", 105.25)])
        self.assertEqual(frigate.snapshot_calls, 0)
        self.assertEqual(result["image_source"], "recording")
        self.assertEqual(result["source_frame_time"], 105.25)
        self.assertFalse(result["image_has_overlay"])
        self.assertEqual(provider.images, [recording_image])

    async def test_detect_snapshot_policy_skips_recording(self) -> None:
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {"frame_time": 101.5},
        }
        frigate = FakeFrigate([event], [jpeg()], [jpeg(3840, 2160)])

        result = await self.analysis.analyze_event(
            self.runtime(frigate, FakeProvider(self.analysis)),
            event_id=self.event_id,
            camera_entity=None,
            prompt="Describe.",
            store=False,
            force=False,
        )

        self.assertEqual(frigate.recording_calls, 0)
        self.assertEqual(frigate.clean_snapshot_calls, 1)
        self.assertEqual(frigate.snapshot_calls, 0)
        self.assertEqual(result["image_source"], "event_snapshot")
        self.assertEqual(result["source_frame_time"], 101.5)
        self.assertFalse(result["image_has_overlay"])

    async def test_clean_event_snapshot_is_sent_to_provider(self) -> None:
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {"frame_time": 101.5},
        }
        frigate = FakeFrigate(
            [event],
            [b"annotated-snapshot"],
            clean_snapshot_outcomes=[b"clean-snapshot"],
        )
        provider = FakeProvider(self.analysis)

        result = await self.analysis.analyze_event(
            self.runtime(frigate, provider),
            event_id=self.event_id,
            camera_entity=None,
            prompt="Describe.",
            store=False,
            force=False,
        )

        self.assertEqual(provider.images, [b"clean-snapshot"])
        self.assertEqual(frigate.clean_snapshot_calls, 1)
        self.assertEqual(frigate.snapshot_calls, 0)
        self.assertFalse(result["image_has_overlay"])

    async def test_annotated_snapshot_is_last_resort_and_reported(self) -> None:
        unavailable = self.analysis.FrigateEventError(
            "clean snapshot unavailable",
            transient=True,
            status=404,
        )
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {"frame_time": 101.5},
        }
        frigate = FakeFrigate(
            [event],
            [b"annotated-snapshot"],
            clean_snapshot_outcomes=[unavailable],
        )
        provider = FakeProvider(self.analysis)

        result = await self.analysis.analyze_event(
            self.runtime(frigate, provider),
            event_id=self.event_id,
            camera_entity=None,
            prompt="Describe.",
            store=False,
            force=False,
        )

        self.assertEqual(provider.images, [b"annotated-snapshot"])
        self.assertEqual(frigate.clean_snapshot_calls, 1)
        self.assertEqual(frigate.snapshot_calls, 1)
        self.assertEqual(result["image_source"], "event_snapshot")
        self.assertTrue(result["image_has_overlay"])

    async def test_old_entry_without_new_options_uses_runtime_defaults(self) -> None:
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {},
        }
        frigate = FakeFrigate([event], [jpeg()], [jpeg(3840, 2160)])
        runtime = self.runtime(frigate, FakeProvider(self.analysis))
        runtime.entry.data = {}

        result = await self.analysis.analyze_event(
            runtime,
            event_id=self.event_id,
            camera_entity=None,
            prompt="Describe.",
            store=False,
            force=False,
        )

        self.assertEqual(result["image_source"], "recording")
        self.assertEqual(frigate.recording_calls, 1)

    async def test_missing_recording_metadata_uses_detect_fallback(self) -> None:
        event = {"id": self.event_id, "data": {}}
        frigate = FakeFrigate([event], [jpeg()])

        result = await self.analysis.analyze_event(
            self.recording_runtime(frigate, FakeProvider(self.analysis)),
            event_id=self.event_id,
            camera_entity=None,
            prompt="Describe.",
            store=False,
            force=False,
        )

        self.assertEqual(frigate.recording_calls, 0)
        self.assertEqual(frigate.clean_snapshot_calls, 1)
        self.assertEqual(frigate.snapshot_calls, 0)
        self.assertEqual(result["image_source"], "event_snapshot")
        self.assertIsNone(result["source_frame_time"])
        self.assertFalse(result["image_has_overlay"])

    async def test_recording_auth_error_never_falls_back(self) -> None:
        unauthorized = self.analysis.FrigateEventError(
            "unauthorized", transient=False, status=401
        )
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {},
        }
        frigate = FakeFrigate([event], [jpeg()], [unauthorized])

        with self.assertRaises(self.analysis.FrigateEventError):
            await self.analysis.analyze_event(
                self.recording_runtime(frigate, FakeProvider(self.analysis)),
                event_id=self.event_id,
                camera_entity=None,
                prompt="Describe.",
                store=False,
                force=False,
            )

        self.assertEqual(frigate.snapshot_calls, 0)
        self.assertEqual(frigate.clean_snapshot_calls, 0)

    async def test_permanent_recording_source_error_still_uses_fallback(self) -> None:
        unsupported = self.analysis.FrigateEventError(
            "recording route unsupported",
            transient=False,
            status=400,
        )
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {},
        }
        frigate = FakeFrigate([event], [jpeg()], [unsupported])

        result = await self.analysis.analyze_event(
            self.recording_runtime(frigate, FakeProvider(self.analysis)),
            event_id=self.event_id,
            camera_entity=None,
            prompt="Describe.",
            store=False,
            force=False,
        )

        self.assertEqual(frigate.recording_calls, 1)
        self.assertEqual(frigate.clean_snapshot_calls, 1)
        self.assertEqual(frigate.snapshot_calls, 0)
        self.assertEqual(result["image_source"], "event_snapshot")

    async def test_zero_recording_wait_still_attempts_once_then_falls_back(
        self,
    ) -> None:
        transient = self.analysis.FrigateEventError(
            "not ready", transient=True, status=404
        )
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {},
        }
        frigate = FakeFrigate([event], [jpeg()], [transient])
        runtime = self.recording_runtime(frigate, FakeProvider(self.analysis))
        runtime.entry.data["recording_wait_timeout"] = 0

        result = await self.analysis.analyze_event(
            runtime,
            event_id=self.event_id,
            camera_entity=None,
            prompt="Describe.",
            store=False,
            force=False,
        )

        self.assertEqual(frigate.recording_calls, 1)
        self.assertEqual(frigate.clean_snapshot_calls, 1)
        self.assertEqual(frigate.snapshot_calls, 0)
        self.assertEqual(frigate.event_timeouts[0], 1.0)
        self.assertEqual(frigate.recording_timeouts[0], 1.0)
        self.assertEqual(result["image_source"], "event_snapshot")

    async def test_zero_recording_wait_can_use_an_immediately_available_frame(
        self,
    ) -> None:
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {},
        }
        frigate = FakeFrigate([event], [jpeg()], [jpeg(3840, 2160)])
        runtime = self.recording_runtime(frigate, FakeProvider(self.analysis))
        runtime.entry.data["recording_wait_timeout"] = 0

        result = await self.analysis.analyze_event(
            runtime,
            event_id=self.event_id,
            camera_entity=None,
            prompt="Describe.",
            store=False,
            force=False,
        )

        self.assertEqual(result["image_source"], "recording")
        self.assertEqual(frigate.snapshot_calls, 0)
        self.assertEqual(frigate.clean_snapshot_calls, 0)
        self.assertEqual(frigate.recording_timeouts, [1.0])

    async def test_recording_404_retries_for_full_window_before_detect_fallback(
        self,
    ) -> None:
        transient = self.analysis.FrigateEventError(
            "not ready",
            transient=True,
            status=404,
        )
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {},
        }
        frigate = FakeFrigate([event], [jpeg()], [transient])
        runtime = self.recording_runtime(frigate, FakeProvider(self.analysis))
        clock = Clock()

        with (
            patch.object(self.analysis, "monotonic", clock.monotonic),
            patch.object(self.analysis.asyncio, "sleep", clock.sleep),
        ):
            result = await self.analysis.analyze_event(
                runtime,
                event_id=self.event_id,
                camera_entity=None,
                prompt="Describe.",
                store=False,
                force=False,
            )

        self.assertEqual(clock.value, 20.0)
        self.assertGreater(frigate.recording_calls, 4)
        self.assertEqual(frigate.clean_snapshot_calls, 1)
        self.assertEqual(frigate.snapshot_calls, 0)
        self.assertEqual(result["image_source"], "event_snapshot")

    async def test_video_uses_exact_fifteen_ordered_recording_frames(self) -> None:
        event = {
            "id": self.event_id,
            "camera": "ultra_wide",
            "start_time": 100.0,
            "data": {"snapshot_frame_time": 120.0},
        }
        frigate = FakeFrigate([event], [jpeg()], [jpeg(5120, 1552)])
        provider = FakeProvider(self.analysis)

        result = await self.analysis.analyze_event_video(
            self.recording_runtime(frigate, provider),
            event_id=self.event_id,
            camera_entity="camera.ultra_wide",
            prompt="Describe movement.",
            store=False,
            duration_seconds=15,
            pre_seconds=5,
        )

        self.assertEqual(result["media_type"], "video_frames")
        self.assertFalse(result["image_has_overlay"])
        self.assertEqual(result["frame_count"], 15)
        self.assertEqual(result["window_start"], 115.0)
        self.assertEqual(result["window_end"], 130.0)
        self.assertEqual(
            [item[0] for item in provider.video_frames], list(range(-5, 10))
        )
        self.assertEqual(
            [timestamp for _camera, timestamp in frigate.recording_requests],
            [float(value) for value in range(115, 130)],
        )
        self.assertEqual(jpeg_size(provider.video_frames[0][1]), (3563, 1080))

    async def test_video_refreshes_a_late_face_recognition(self) -> None:
        event = {
            "id": self.event_id,
            "camera": "ultra_wide",
            "start_time": 100.0,
            "data": {"snapshot_frame_time": 120.0},
        }
        recognized_event = {
            **event,
            "sub_label": "Jamie",
            "data": {"snapshot_frame_time": 120.0, "sub_label_score": 0.94},
        }
        frigate = FakeFrigate(
            [event, recognized_event],
            [jpeg()],
            [jpeg(5120, 1552)],
        )
        provider = FakeProvider(self.analysis)

        result = await self.analysis.analyze_event_video(
            self.recording_runtime(frigate, provider),
            event_id=self.event_id,
            camera_entity="camera.ultra_wide",
            prompt="Describe only visible movement.",
            store=False,
            duration_seconds=5,
            pre_seconds=2,
        )

        self.assertEqual(result["sub_label"], "Jamie")
        self.assertEqual(result["sub_label_score"], 0.94)
        self.assertEqual(frigate.event_calls, 2)
        self.assertNotIn("Jamie", provider.prompts[0])

    async def test_video_rejects_durations_outside_stable_range(self) -> None:
        runtime = self.recording_runtime(
            FakeFrigate([{}], [jpeg()]),
            FakeProvider(self.analysis),
        )
        for duration in (4, 16):
            with (
                self.subTest(duration=duration),
                self.assertRaisesRegex(
                    self.analysis.FrigateEventError,
                    "5 und 15",
                ),
            ):
                await self.analysis.analyze_event_video(
                    runtime,
                    event_id=self.event_id,
                    camera_entity=None,
                    prompt="Describe.",
                    store=False,
                    duration_seconds=duration,
                    pre_seconds=0,
                )

    async def test_video_missing_recording_uses_image_fallback(self) -> None:
        unavailable = self.analysis.FrigateEventError(
            "bad recording request", transient=False, status=400
        )
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {"snapshot_frame_time": 105.0},
        }
        updated_event = {
            **event,
            "sub_label": "Alex",
            "data": {"snapshot_frame_time": 110.0, "sub_label_score": 0.95},
        }
        frigate = FakeFrigate(
            [event, updated_event],
            [jpeg()],
            [unavailable],
            clean_snapshot_outcomes=[unavailable],
        )

        result = await self.analysis.analyze_event_video(
            self.recording_runtime(frigate, FakeProvider(self.analysis)),
            event_id=self.event_id,
            camera_entity=None,
            prompt="Describe.",
            store=False,
            duration_seconds=15,
            pre_seconds=5,
        )

        self.assertEqual(result["media_type"], "image_fallback")
        self.assertEqual(result["frame_count"], 1)
        self.assertEqual(result["image_source"], "event_snapshot")
        self.assertEqual(result["source_frame_time"], 110.0)
        self.assertEqual(result["window_start"], 100.0)
        self.assertEqual(result["window_end"], 115.0)
        self.assertEqual(frigate.clean_snapshot_calls, 1)
        self.assertEqual(frigate.snapshot_calls, 1)
        self.assertTrue(result["image_has_overlay"])
        self.assertEqual(result["sub_label"], "Alex")
        self.assertEqual(result["sub_label_score"], 0.95)

    async def test_video_retry_requests_only_the_missing_frame(self) -> None:
        transient = self.analysis.FrigateEventError(
            "not finalized", transient=True, status=404
        )
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {"snapshot_frame_time": 105.0},
        }
        outcomes = [jpeg() for _index in range(15)]
        outcomes[4] = transient
        outcomes.append(jpeg())
        frigate = FakeFrigate([event], [jpeg()], outcomes)

        with patch.object(self.analysis, "EVENT_RETRY_DELAYS", (0, 0, 0, 0)):
            result = await self.analysis.analyze_event_video(
                self.recording_runtime(frigate, FakeProvider(self.analysis)),
                event_id=self.event_id,
                camera_entity=None,
                prompt="Describe.",
                store=False,
                duration_seconds=15,
                pre_seconds=5,
            )

        self.assertEqual(result["media_type"], "video_frames")
        self.assertEqual(frigate.recording_calls, 16)
        requested_times = [item[1] for item in frigate.recording_requests]
        self.assertEqual(requested_times.count(104.0), 2)
        for timestamp in [float(value) for value in range(100, 115) if value != 104]:
            self.assertEqual(requested_times.count(timestamp), 1)

    async def test_video_frame_budget_cancels_inflight_requests_without_fallback(
        self,
    ) -> None:
        event = {"id": self.event_id, "camera": "gate", "start_time": 100.0}
        frigate = FakeFrigate([event], [jpeg()])
        provider = FakeProvider(self.analysis)
        three_started = asyncio.Event()
        never = asyncio.Event()
        requested, cancelled = [], []

        async def recording(_event_id, _camera, timestamp, *, timeout):
            requested.append(timestamp)
            if len(requested) == 3:
                three_started.set()
            await three_started.wait()
            if timestamp == 100.0:
                return jpeg()
            try:
                await never.wait()
            except asyncio.CancelledError:
                cancelled.append(timestamp)
                raise

        with (
            patch.object(frigate, "get_recording_snapshot", recording),
            patch.object(self.analysis, "MAX_VIDEO_PAYLOAD_BYTES", 1),
            self.assertRaisesRegex(self.analysis.SourceError, "Base64-Payload"),
        ):
            await asyncio.wait_for(
                self.analysis.analyze_event_video(
                    self.recording_runtime(frigate, provider),
                    event_id=self.event_id,
                    camera_entity=None,
                    prompt="Describe.",
                    store=True,
                    duration_seconds=15,
                    pre_seconds=0,
                ),
                timeout=2,
            )
        self.assertEqual(len(requested), 3)
        self.assertCountEqual(cancelled, [101.0, 102.0])
        self.assertEqual(
            (
                provider.calls,
                frigate.write_calls,
                frigate.clean_snapshot_calls,
                frigate.snapshot_calls,
            ),
            (0, 0, 0, 0),
        )

    async def test_video_frame_budget_counts_successes_once_across_retries(
        self,
    ) -> None:
        event = {"id": self.event_id, "camera": "gate", "start_time": 100.0}
        frame = jpeg()
        exact = self.analysis._base64_size(len(frame)) * 5
        for limit in (exact, exact - 1):
            with self.subTest(limit=limit):
                retry = self.analysis.FrigateEventError("not ready", transient=True)
                frigate = FakeFrigate(
                    [event], [frame], [frame, retry, frame, frame, frame, frame]
                )
                provider = FakeProvider(self.analysis)
                with (
                    patch.object(self.analysis, "MAX_VIDEO_PAYLOAD_BYTES", limit),
                    patch.object(self.analysis, "EVENT_RETRY_DELAYS", (0,)),
                ):
                    result = self.analysis.analyze_event_video(
                        self.recording_runtime(frigate, provider),
                        event_id=self.event_id,
                        camera_entity=None,
                        prompt="Describe.",
                        store=False,
                        duration_seconds=5,
                        pre_seconds=0,
                    )
                    if limit == exact:
                        self.assertEqual((await result)["frame_count"], 5)
                        self.assertEqual(
                            [offset for offset, _ in provider.video_frames],
                            list(range(5)),
                        )
                    else:
                        with self.assertRaisesRegex(
                            self.analysis.SourceError, "Base64-Payload"
                        ):
                            await result
                        self.assertEqual(provider.calls, 0)
                self.assertEqual(frigate.recording_calls, 6)

    async def test_video_auth_error_cancels_queued_frame_requests(self) -> None:
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {"snapshot_frame_time": 105.0},
        }
        frigate = EarlyVideoAuthFrigate(event, self.analysis)

        with self.assertRaises(self.analysis.FrigateEventError):
            await asyncio.wait_for(
                self.analysis.analyze_event_video(
                    self.recording_runtime(
                        frigate,
                        FakeProvider(self.analysis),
                    ),
                    event_id=self.event_id,
                    camera_entity=None,
                    prompt="Describe.",
                    store=False,
                    duration_seconds=15,
                    pre_seconds=5,
                ),
                timeout=0.5,
            )

        self.assertLessEqual(frigate.recording_calls, 3)
        self.assertGreaterEqual(frigate.cancelled_siblings, 1)
        self.assertEqual(frigate.snapshot_calls, 0)
        self.assertEqual(frigate.clean_snapshot_calls, 0)

    async def test_video_event_auth_error_does_not_fall_back(self) -> None:
        auth_error = self.analysis.FrigateAuthenticationError(
            "permanent authentication error"
        )
        frigate = FakeFrigate([auth_error], [jpeg()])
        provider = FakeProvider(self.analysis)

        with self.assertRaises(self.analysis.FrigateAuthenticationError):
            await self.analysis.analyze_event_video(
                self.recording_runtime(frigate, provider),
                event_id=self.event_id,
                camera_entity=None,
                prompt="Describe.",
                store=False,
                duration_seconds=15,
                pre_seconds=5,
            )

        self.assertEqual(frigate.event_calls, 1)
        self.assertEqual(frigate.snapshot_calls, 0)
        self.assertEqual(frigate.clean_snapshot_calls, 0)
        self.assertEqual(provider.calls, 0)

    async def test_identical_video_calls_share_analysis_and_write(self) -> None:
        event = {
            "id": self.event_id,
            "camera": "driveway",
            "start_time": 100.0,
            "data": {"snapshot_frame_time": 105.0},
        }
        frigate = FakeFrigate([event], [jpeg()], [jpeg()])
        provider = FakeProvider(self.analysis, wait=True)
        runtime = self.recording_runtime(frigate, provider)
        calls = [
            asyncio.create_task(
                self.analysis.analyze_event_video(
                    runtime,
                    event_id=self.event_id,
                    camera_entity="camera.driveway",
                    prompt="Describe.",
                    store=True,
                    duration_seconds=15,
                    pre_seconds=5,
                )
            )
            for _index in range(2)
        ]
        await provider.started.wait()
        provider.release.set()
        results = await asyncio.gather(*calls)

        self.assertEqual(provider.calls, 1)
        self.assertEqual(frigate.recording_calls, 15)
        self.assertEqual(frigate.write_calls, 1)
        self.assertTrue(all(result["stored"] for result in results))
        self.assertEqual(runtime.event_video_flights, {})

    async def test_event_and_snapshot_404_retry_then_write_once(self) -> None:
        transient = self.analysis.FrigateEventError(
            "not ready",
            transient=True,
            status=404,
        )
        event = {"id": self.event_id, "data": {}}
        frigate = FakeFrigate(
            [transient, event, event],
            [transient, b"jpeg"],
        )
        provider = FakeProvider(self.analysis)
        runtime = self.runtime(frigate, provider)

        with patch.object(self.analysis, "EVENT_RETRY_DELAYS", (0, 0, 0, 0)):
            result = await self.analysis.analyze_event(
                runtime,
                event_id=self.event_id,
                camera_entity="camera.driveway",
                prompt="Describe the image.",
                store=True,
                force=False,
            )

        self.assertEqual(frigate.event_calls, 4)
        self.assertEqual(frigate.clean_snapshot_calls, 2)
        self.assertEqual(frigate.snapshot_calls, 1)
        self.assertEqual(provider.calls, 1)
        self.assertEqual(frigate.write_calls, 1)
        self.assertTrue(result["stored"])
        self.assertFalse(result["cached"])

    async def test_cache_is_rechecked_after_a_transient_event_error(self) -> None:
        transient = self.analysis.FrigateEventError("not ready", transient=True)
        event = {
            "id": self.event_id,
            "data": {"description": "Already described."},
        }
        frigate = FakeFrigate([transient, event], [b"unused"])
        provider = FakeProvider(self.analysis)

        with patch.object(self.analysis, "EVENT_RETRY_DELAYS", (0, 0, 0, 0)):
            result = await self.analysis.analyze_event(
                self.runtime(frigate, provider),
                event_id=self.event_id,
                camera_entity=None,
                prompt="Describe.",
                store=True,
                force=False,
            )

        self.assertEqual(frigate.event_calls, 2)
        self.assertEqual(frigate.snapshot_calls, 0)
        self.assertEqual(provider.calls, 0)
        self.assertEqual(frigate.write_calls, 0)
        self.assertTrue(result["cached"])
        self.assertIsNone(result["image_source"])
        self.assertIsNone(result["image_has_overlay"])

    async def test_permanently_missing_event_expires_without_provider(self) -> None:
        transient = self.analysis.FrigateEventError(
            "not ready",
            transient=True,
            status=404,
        )
        frigate = FakeFrigate([transient], [b"unused"])
        provider = FakeProvider(self.analysis)
        clock = Clock()

        with (
            patch.object(self.analysis, "monotonic", clock.monotonic),
            patch.object(self.analysis.asyncio, "sleep", clock.sleep),
            self.assertRaisesRegex(
                self.analysis.EventNotStoredError,
                "Zum Zeitpunkt der Analyse war das Ereignis in Frigate nicht",
            ),
        ):
            await self.analysis.analyze_event(
                self.runtime(frigate, provider),
                event_id=self.event_id,
                camera_entity=None,
                prompt="Describe.",
                store=True,
                force=False,
            )

        self.assertEqual(clock.value, 20.0)
        self.assertGreater(frigate.event_calls, 4)
        self.assertEqual(provider.calls, 0)
        self.assertEqual(frigate.write_calls, 0)

    async def failed_analysis(
        self, frigate, *, video, recording, provider=None, clock=None
    ):
        """Return the error and simulated duration of one failing analysis."""
        clock = clock or Clock()
        provider = provider or FakeProvider(self.analysis)
        build = self.recording_runtime if recording else self.runtime
        call = {
            "event_id": self.event_id,
            "camera_entity": None,
            "prompt": "Describe.",
            "store": False,
        }
        with (
            patch.object(self.analysis, "monotonic", clock.monotonic),
            patch.object(self.analysis.asyncio, "sleep", clock.sleep),
            self.assertRaises(self.analysis.FrigateVisionError) as caught,
        ):
            if video:
                await self.analysis.analyze_event_video(
                    build(frigate, provider), **call, duration_seconds=5, pre_seconds=1
                )
            else:
                await self.analysis.analyze_event(
                    build(frigate, provider), **call, force=False
                )
        return caught.exception, clock.value

    async def test_unstored_event_is_reported_on_every_path(self) -> None:
        missing = self.analysis.FrigateEventError("n/a", transient=True, status=404)
        for video, recording, seconds in (
            (False, False, 20),
            (False, True, 25),
            (True, False, 40),
            (True, True, 45),
        ):
            with self.subTest(video=video, recording=recording):
                error, waited = await self.failed_analysis(
                    FakeFrigate([missing], [b"unused"]),
                    video=video,
                    recording=recording,
                )
                self.assertIs(type(error), self.analysis.EventNotStoredError)
                self.assertEqual(
                    str(error),
                    f"Frigate-Ereignis {self.event_id}: Zum Zeitpunkt der Analyse "
                    "war das Ereignis in Frigate nicht verfügbar.",
                )
                self.assertEqual(waited, seconds)

    async def test_other_failures_are_not_reported_as_unstored(self) -> None:
        def error(status=None, *, during_auth=False):
            result = self.analysis.FrigateEventError(
                "n/a", transient=True, status=status
            )
            result.during_auth = during_auth
            return result

        event = {"id": self.event_id, "camera": "driveway", "start_time": 100.0}
        missing = error(404)
        cases = {
            "server error": ([error(503)], [jpeg()]),
            "unreachable": ([error()], [jpeg()]),
            "server error after 404": ([missing, error(503)], [jpeg()]),
            "login route 404": ([error(404, during_auth=True)], [jpeg()]),
            "image file missing": ([event], [missing]),
            "event deleted while waiting": ([event, missing], [missing]),
        }
        for name, (events, snapshots) in cases.items():
            for video in (False, True):
                for recording in (False, True):
                    with self.subTest(case=name, video=video, recording=recording):
                        failure, _waited = await self.failed_analysis(
                            FakeFrigate(events, snapshots, [missing]),
                            video=video,
                            recording=recording,
                        )
                        self.assertNotIsInstance(
                            failure, self.analysis.EventNotStoredError
                        )
                        self.assertIn("nicht vollständig verfügbar", str(failure))

        for video in (False, True):
            timeout = self.analysis.ProviderError("Zeitlimit überschritten")
            failure, _waited = await self.failed_analysis(
                FakeFrigate([event], [jpeg()], [jpeg()]),
                video=video,
                recording=True,
                provider=FakeProvider(self.analysis, error=timeout),
            )
            self.assertIs(failure, timeout)

    async def test_any_other_lookup_failure_before_404s_keeps_general_error(
        self,
    ) -> None:
        def error(status=None, *, during_auth=False):
            result = self.analysis.FrigateEventError(
                "n/a", transient=True, status=status
            )
            result.during_auth = during_auth
            return result

        # Only the first lookup differs. With a recording or video phase it
        # belongs to that phase, and every fallback lookup returns 404.
        for name, first in (
            ("server error", error(503)),
            ("unreachable", error()),
            ("login route 404", error(404, during_auth=True)),
        ):
            for video in (False, True):
                for recording in (False, True):
                    with self.subTest(case=name, video=video, recording=recording):
                        frigate = FakeFrigate([first, error(404)], [b"unused"])
                        failure, _waited = await self.failed_analysis(
                            frigate, video=video, recording=recording
                        )
                        self.assertIs(type(failure), self.analysis.FrigateEventError)
                        self.assertIn("nicht vollständig verfügbar", str(failure))
                        self.assertGreater(frigate.event_calls, 4)

    async def test_event_arriving_exactly_at_the_deadline_keeps_general_error(
        self,
    ) -> None:
        missing = self.analysis.FrigateEventError("n/a", transient=True, status=404)
        event = {"id": self.event_id, "camera": "driveway", "start_time": 100.0}

        class DeadlineFrigate(FakeFrigate):
            """Return the event only when its response lands on the deadline."""

            def __init__(self, clock, deadline):
                super().__init__([missing], [b"unused"])
                self.clock = clock
                self.deadline = deadline
                self.delivered = 0

            async def get_event(self, event_id, *, timeout):
                if self.deadline - self.clock.value <= 1.5:
                    self.event_calls += 1
                    self.clock.value = self.deadline
                    self.delivered += 1
                    return event
                return await super().get_event(event_id, timeout=timeout)

        # The detect wait ends after 20 s, or after 20 + 5 s as a fallback.
        for recording, deadline in ((False, 20.0), (True, 25.0)):
            with self.subTest(recording=recording):
                clock = Clock()
                frigate = DeadlineFrigate(clock, deadline)
                failure, waited = await self.failed_analysis(
                    frigate, video=False, recording=recording, clock=clock
                )
                self.assertIs(type(failure), self.analysis.FrigateEventError)
                self.assertIn("nicht vollständig verfügbar", str(failure))
                self.assertEqual(waited, deadline)
                self.assertEqual(frigate.delivered, 1)
                # No image request: the wait ended at the deadline check.
                self.assertEqual(frigate.clean_snapshot_calls, 0)
                self.assertEqual(frigate.snapshot_calls, 0)

    async def test_late_stored_event_is_analyzed_normally(self) -> None:
        missing = self.analysis.FrigateEventError("n/a", transient=True, status=404)
        event = {"id": self.event_id, "camera": "driveway", "start_time": 100.0}
        clock = Clock()
        with (
            patch.object(self.analysis, "monotonic", clock.monotonic),
            patch.object(self.analysis.asyncio, "sleep", clock.sleep),
        ):
            result = await self.analysis.analyze_event_video(
                self.recording_runtime(
                    FakeFrigate([missing, missing, event], [jpeg()], [jpeg()]),
                    FakeProvider(self.analysis),
                ),
                event_id=self.event_id,
                camera_entity=None,
                prompt="Describe.",
                store=False,
                duration_seconds=5,
                pre_seconds=1,
            )
        self.assertEqual(result["media_type"], "video_frames")
        self.assertEqual(clock.value, 1.5)

    async def test_permanent_source_error_stops_immediately(self) -> None:
        unauthorized = self.analysis.FrigateEventError(
            "unauthorized",
            transient=False,
            status=401,
        )
        frigate = FakeFrigate([unauthorized], [b"unused"])
        provider = FakeProvider(self.analysis)

        with self.assertRaises(self.analysis.FrigateEventError):
            await self.analysis.analyze_event(
                self.runtime(frigate, provider),
                event_id=self.event_id,
                camera_entity=None,
                prompt="Describe.",
                store=True,
                force=False,
            )

        self.assertEqual(frigate.event_calls, 1)
        self.assertEqual(provider.calls, 0)
        self.assertEqual(frigate.write_calls, 0)

    async def test_provider_errors_are_not_retried_or_written(self) -> None:
        for message in (
            "HTTP 401",
            "HTTP 500",
            "timeout",
            "empty response",
        ):
            with self.subTest(message=message):
                event = {"id": self.event_id, "data": {}}
                frigate = FakeFrigate([event], [b"jpeg"])
                provider = FakeProvider(
                    self.analysis,
                    error=self.analysis.ProviderError(message),
                )
                with self.assertRaises(self.analysis.ProviderError):
                    await self.analysis.analyze_event(
                        self.runtime(frigate, provider),
                        event_id=self.event_id,
                        camera_entity=None,
                        prompt="Describe.",
                        store=True,
                        force=False,
                    )
                self.assertEqual(provider.calls, 1)
                self.assertEqual(frigate.write_calls, 0)

    async def test_concurrent_calls_share_provider_and_write(self) -> None:
        event = {"id": self.event_id, "data": {}}
        frigate = FakeFrigate([event], [b"jpeg"])
        provider = FakeProvider(self.analysis, wait=True)
        runtime = self.runtime(frigate, provider)

        first = asyncio.create_task(
            self.analysis.analyze_event(
                runtime,
                event_id=self.event_id,
                camera_entity="camera.driveway",
                prompt="Describe.",
                store=False,
                force=False,
            )
        )
        await provider.started.wait()
        provider.release.set()
        second = asyncio.create_task(
            self.analysis.analyze_event(
                runtime,
                event_id=self.event_id,
                camera_entity="camera.driveway",
                prompt="Describe.",
                store=True,
                force=False,
            )
        )
        first_result, second_result = await asyncio.gather(first, second)

        self.assertEqual(provider.calls, 1)
        self.assertEqual(frigate.write_calls, 1)
        self.assertFalse(first_result["stored"])
        self.assertTrue(second_result["stored"])
        self.assertEqual(runtime.event_flights, {})
        self.assertEqual(runtime.event_write_flights, {})
        self.assertEqual(runtime.entry.background_tasks, 2)

    async def test_two_store_callers_share_one_description_write(self) -> None:
        event = {"id": self.event_id, "data": {}}
        frigate = FakeFrigate([event], [b"jpeg"])
        provider = FakeProvider(self.analysis, wait=True)
        runtime = self.runtime(frigate, provider)

        calls = [
            asyncio.create_task(
                self.analysis.analyze_event(
                    runtime,
                    event_id=self.event_id,
                    camera_entity=None,
                    prompt="Describe.",
                    store=True,
                    force=False,
                )
            )
            for _index in range(2)
        ]
        await provider.started.wait()
        provider.release.set()
        results = await asyncio.gather(*calls)

        self.assertEqual(provider.calls, 1)
        self.assertEqual(frigate.write_calls, 1)
        self.assertTrue(all(result["stored"] for result in results))

    async def test_write_timeout_keeps_image_and_video_results(self) -> None:
        for video in (False, True):
            for outcome in ("committed", "unreachable", "conflict", "wrong_event"):
                with self.subTest(video=video, outcome=outcome):
                    event = {
                        "id": self.event_id,
                        "camera": "driveway",
                        "start_time": 100.0,
                        "data": {"snapshot_frame_time": 105.0},
                    }
                    frigate = FailedWriteFrigate(event, self.analysis, outcome)
                    provider = FakeProvider(self.analysis)
                    runtime = self.recording_runtime(frigate, provider)
                    args = {
                        "event_id": self.event_id,
                        "camera_entity": None,
                        "prompt": "Describe.",
                        "store": True,
                    }
                    if video:
                        result = await self.analysis.analyze_event_video(
                            runtime, **args, duration_seconds=5, pre_seconds=0
                        )
                    else:
                        result = await self.analysis.analyze_event(
                            runtime, **args, force=False
                        )
                    self.assertTrue(result["response_text"])
                    self.assertEqual(result["stored"], outcome == "committed")
                    self.assertEqual(
                        result["store_error"] is None, outcome == "committed"
                    )
                    self.assertEqual(provider.calls, 1)
                    self.assertEqual(frigate.write_calls, 1)
                    self.assertEqual(frigate.event_timeouts[-1], 5.0)
                    self.assertEqual(runtime.event_write_flights, {})

    async def test_cancelled_write_is_not_reported_as_a_completed_analysis(
        self,
    ) -> None:
        frigate = FailedWriteFrigate(
            {"id": self.event_id, "data": {}}, self.analysis, "cancelled"
        )
        runtime = self.runtime(frigate, FakeProvider(self.analysis))
        with self.assertRaises(asyncio.CancelledError):
            await self.analysis.analyze_event(
                runtime,
                event_id=self.event_id,
                camera_entity=None,
                prompt="Describe.",
                store=True,
                force=False,
            )
        self.assertEqual(runtime.event_write_flights, {})

    async def test_concurrent_timeout_callers_share_write_and_confirmation(
        self,
    ) -> None:
        frigate = FailedWriteFrigate(
            {"id": self.event_id, "data": {}}, self.analysis, "committed"
        )
        provider = FakeProvider(self.analysis, wait=True)
        runtime = self.runtime(frigate, provider)
        calls = [
            asyncio.create_task(
                self.analysis.analyze_event(
                    runtime,
                    event_id=self.event_id,
                    camera_entity=None,
                    prompt="Describe.",
                    store=True,
                    force=False,
                )
            )
            for _ in range(2)
        ]
        await provider.started.wait()
        provider.release.set()
        results = await asyncio.gather(*calls)
        self.assertTrue(all(result["stored"] for result in results))
        self.assertEqual(provider.calls, 1)
        self.assertEqual(frigate.write_calls, 1)
        # Initial event, post-analysis metadata, and one write confirmation.
        self.assertEqual(frigate.event_calls, 3)

    async def test_forced_results_do_not_share_a_different_description_write(
        self,
    ) -> None:
        event = {"id": self.event_id, "data": {}}
        frigate = BlockingWriteFrigate(event)
        provider = SequenceProvider()
        runtime = self.runtime(frigate, provider)

        calls = [
            asyncio.create_task(
                self.analysis.analyze_event(
                    runtime,
                    event_id=self.event_id,
                    camera_entity=None,
                    prompt="Describe.",
                    store=True,
                    force=True,
                )
            )
            for _index in range(2)
        ]
        await frigate.first_write_started.wait()
        await asyncio.sleep(0)
        frigate.release_first_write.set()
        results = await asyncio.gather(*calls)

        self.assertEqual(provider.calls, 2)
        self.assertCountEqual(
            frigate.descriptions,
            ["description-1", "description-2"],
        )
        self.assertEqual(
            {result["response_text"] for result in results},
            {"description-1", "description-2"},
        )
        self.assertTrue(all(result["stored"] for result in results))


class FakeContent:
    def __init__(self, body: bytes) -> None:
        self.body = body

    async def iter_chunked(self, _size: int):
        if self.body:
            yield self.body


class FakeResponse:
    def __init__(self, status: int, body: bytes = b"") -> None:
        self.status = status
        self.content_length = len(body)
        self.content = FakeContent(body)

    async def __aenter__(self):
        return self

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False


class FakeSession:
    def __init__(self, *responses: FakeResponse) -> None:
        self.responses = list(responses)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)

    def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.responses.pop(0)


class FakeClient:
    validate_ssl = False

    def __init__(self) -> None:
        self.legacy_event_calls = 0

    async def get_auth_headers(self):
        return {"Authorization": "test-header"}

    async def async_get_event(self, _event_id):
        self.legacy_event_calls += 1
        raise AssertionError("The noisy Frigate wrapper must not be used")


class SecondAuthCallFailsClient(FakeClient):
    def __init__(self) -> None:
        super().__init__()
        self.auth_calls = 0

    async def get_auth_headers(self):
        self.auth_calls += 1
        if self.auth_calls == 2:
            raise RuntimeError("permanent auth-header failure without status")
        return {"Authorization": "test-header"}


class FakeConfigEntry:
    def __init__(self) -> None:
        self.entry_id = "frigate-entry"
        self.data = {"url": "https://frigate.example.test"}


class ProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_reasoning_setting_controls_image_and_video_requests(self) -> None:
        for setting in (
            None,
            "server_default",
            "none",
            "low",
            "medium",
            "high",
            "xhigh",
        ):
            with self.subTest(setting=setting):
                config = {
                    "endpoint": "https://model.example.test/v1",
                    "model": "vision-model",
                    "max_tokens": 500,
                }
                if setting is not None:
                    config["reasoning_effort"] = setting
                provider = ANALYSIS.OpenAICompatibleProvider(FakeHass(), config)
                body = json.dumps(
                    {
                        "choices": [
                            {
                                "message": {
                                    "content": "Eine Person steht an der Tür.",
                                    "reasoning_content": "Internal reasoning.",
                                }
                            }
                        ]
                    }
                ).encode()
                provider._session = FakeSession(
                    FakeResponse(200, body), FakeResponse(200, body)
                )

                image_result = await provider.analyze(jpeg(), "Describe image.")
                video_result = await provider.analyze_video_frames(
                    [(0.0, jpeg())], "Describe video."
                )

                self.assertEqual(image_result, "Eine Person steht an der Tür.")
                self.assertEqual(video_result, image_result)
                for _url, kwargs in provider._session.calls:
                    request = json.loads(kwargs["data"])
                    self.assertEqual(request["max_tokens"], 500)
                    self.assertEqual(request["model"], "vision-model")
                    if setting in ("none", "low", "medium", "high", "xhigh"):
                        self.assertEqual(request["reasoning_effort"], setting)
                    else:
                        self.assertNotIn("reasoning_effort", request)
                    self.assertNotIn("chat_template_kwargs", request)

    async def test_request_limit_uses_exact_utf8_wire_bytes(self) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {
                "endpoint": "https://model.example.test/v1",
                "model": "vision",
                "max_tokens": 42,
                "reasoning_effort": "none",
            },
        )
        content = [{"type": "text", "text": 'Tür\n"'}]
        expected = (
            '{"model":"vision","messages":[{"role":"user","content":'
            '[{"type":"text","text":"Tür\\n\\""}]}],"max_tokens":42,'
            '"reasoning_effort":"none"}'
        ).encode()
        provider._session = FakeSession(
            FakeResponse(200, b'{"choices":[{"message":{"content":"ok"}}]}')
        )
        with self.assertRaisesRegex(ANALYSIS.SourceError, "Provider-Payload"):
            await provider._analyze_content(
                content, max_request_bytes=len(expected) - 1
            )
        self.assertEqual(provider._session.calls, [])
        await provider._analyze_content(content, max_request_bytes=len(expected))
        self.assertEqual(provider._session.calls[0][1]["data"], expected)

    async def test_reasoning_only_response_is_not_a_description(self) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {
                "endpoint": "https://model.example.test/v1",
                "model": "vision-model",
                "reasoning_effort": "none",
            },
        )
        body = json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": "", "reasoning_content": "Thinking."},
                    }
                ]
            }
        ).encode()
        provider._session = FakeSession(FakeResponse(200, body))

        with self.assertRaisesRegex(ANALYSIS.ProviderError, "Token-Limit"):
            await provider.analyze(jpeg(), "Describe.")

    async def test_empty_content_with_length_is_token_limit_error_and_logged(
        self,
    ) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {
                "endpoint": "https://model.example.test/v1",
                "model": "vision-model",
                "max_tokens": 500,
                "reasoning_effort": "none",
            },
        )
        body = json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {
                            "content": "",
                            "reasoning_content": "SECRET-THINKING",
                        },
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 500},
            }
        ).encode()
        provider._session = FakeSession(FakeResponse(200, body))

        with (
            self.assertLogs(ANALYSIS._LOGGER, "WARNING") as captured,
            self.assertRaises(ANALYSIS.ProviderError) as context,
        ):
            await provider.analyze(jpeg(), "Describe secret prompt.")

        self.assertIn("Token-Limit", str(context.exception))
        self.assertIn("max_tokens", str(context.exception))
        self.assertIn("500", str(context.exception))
        log_text = "\n".join(captured.output)
        self.assertIn("http_status=200", log_text)
        self.assertIn("finish_reason=length", log_text)
        self.assertIn("prompt_tokens=12", log_text)
        self.assertIn("completion_tokens=500", log_text)
        self.assertNotIn("SECRET-THINKING", log_text)
        self.assertNotIn("Describe secret prompt.", log_text)

    async def test_empty_content_with_length_without_reasoning_field(
        self,
    ) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {"endpoint": "https://model.example.test/v1", "model": "vision"},
        )
        body = json.dumps(
            {"choices": [{"finish_reason": "length", "message": {"content": ""}}]}
        ).encode()
        provider._session = FakeSession(FakeResponse(200, body))

        with self.assertRaisesRegex(ANALYSIS.ProviderError, "Token-Limit"):
            await provider.analyze(jpeg(), "Describe.")

    async def test_reasoning_content_never_becomes_description(
        self,
    ) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {"endpoint": "https://model.example.test/v1", "model": "vision"},
        )
        body = json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": "Eine Person steht an der Tür.",
                            "reasoning_content": "SECRET-THINKING",
                        },
                    }
                ]
            }
        ).encode()
        provider._session = FakeSession(FakeResponse(200, body))

        self.assertEqual(
            await provider.analyze(jpeg(), "Describe."),
            "Eine Person steht an der Tür.",
        )

    async def test_leading_think_block_is_removed_from_content(self) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {"endpoint": "https://model.example.test/v1", "model": "vision"},
        )
        body = json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": "<think>SECRET-THINKING</think>\n"
                            "Eine Person steht an der Tür."
                        },
                    }
                ]
            }
        ).encode()
        provider._session = FakeSession(FakeResponse(200, body))

        self.assertEqual(
            await provider.analyze(jpeg(), "Describe."),
            "Eine Person steht an der Tür.",
        )

    async def test_only_think_block_is_an_empty_response(self) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {"endpoint": "https://model.example.test/v1", "model": "vision"},
        )
        body = json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "<think>SECRET-THINKING</think>"},
                    }
                ]
            }
        ).encode()
        provider._session = FakeSession(FakeResponse(200, body))

        with self.assertRaisesRegex(ANALYSIS.ProviderError, "leere Antwort"):
            await provider.analyze(jpeg(), "Describe.")

    async def test_partial_length_response_is_kept_but_logged(
        self,
    ) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {
                "endpoint": "https://model.example.test/v1",
                "model": "vision",
                "max_tokens": 500,
            },
        )
        body = json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "length",
                        "message": {"content": "Eine Person steht an der Tür"},
                    }
                ],
                "usage": {"prompt_tokens": 12, "completion_tokens": 500},
            }
        ).encode()
        provider._session = FakeSession(FakeResponse(200, body))

        with self.assertLogs(ANALYSIS._LOGGER, "WARNING") as captured:
            result = await provider.analyze(jpeg(), "Describe.")

        self.assertEqual(result, "Eine Person steht an der Tür")
        log_text = "\n".join(captured.output)
        self.assertIn("finish_reason=length", log_text)
        self.assertIn("prompt_tokens=12", log_text)
        self.assertNotIn("Eine Person steht an der Tür", log_text)

    async def test_provider_http_error_is_logged_with_status(self) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {"endpoint": "https://model.example.test/v1", "model": "vision"},
        )
        provider._session = FakeSession(FakeResponse(503, b"upstream down"))

        with (
            self.assertLogs(ANALYSIS._LOGGER, "WARNING") as captured,
            self.assertRaisesRegex(ANALYSIS.ProviderError, "HTTP 503"),
        ):
            await provider.analyze(jpeg(), "Describe.")

        log_text = "\n".join(captured.output)
        self.assertIn("http_status=503", log_text)
        self.assertNotIn("upstream down", log_text)

    async def test_rejected_reasoning_effort_falls_back_to_server_default(
        self,
    ) -> None:
        for status in (400, 422):
            with self.subTest(status=status):
                provider = ANALYSIS.OpenAICompatibleProvider(
                    FakeHass(),
                    {
                        "endpoint": "https://model.example.test/v1",
                        "model": "vision",
                        "reasoning_effort": "xhigh",
                    },
                )
                success = json.dumps(
                    {
                        "choices": [
                            {
                                "finish_reason": "stop",
                                "message": {"content": "Eine Person steht an der Tür."},
                            }
                        ]
                    }
                ).encode()
                provider._session = FakeSession(
                    FakeResponse(status, b"unknown reasoning_effort"),
                    FakeResponse(200, success),
                )

                with self.assertLogs(ANALYSIS._LOGGER, "WARNING") as captured:
                    result = await provider.analyze(jpeg(), "Describe.")

                self.assertEqual(result, "Eine Person steht an der Tür.")
                self.assertEqual(len(provider._session.calls), 2)
                first = json.loads(provider._session.calls[0][1]["data"])
                second = json.loads(provider._session.calls[1][1]["data"])
                self.assertEqual(first["reasoning_effort"], "xhigh")
                self.assertNotIn("reasoning_effort", second)
                log_text = "\n".join(captured.output)
                self.assertIn("xhigh", log_text)
                self.assertIn(f"http_status={status}", log_text)
                self.assertNotIn("unknown reasoning_effort", log_text)
                # The warning must not claim the effort itself was rejected:
                # a 400/422 can have other causes.
                self.assertNotIn("rejected reasoning_effort", log_text)

    async def test_none_reasoning_effort_also_falls_back(self) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {
                "endpoint": "https://model.example.test/v1",
                "model": "vision",
                "reasoning_effort": "none",
            },
        )
        success = json.dumps(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {"content": "Eine Person steht an der Tür."},
                    }
                ]
            }
        ).encode()
        provider._session = FakeSession(
            FakeResponse(400, b"bad"),
            FakeResponse(200, success),
        )

        with self.assertLogs(ANALYSIS._LOGGER, "WARNING") as captured:
            result = await provider.analyze(jpeg(), "Describe.")

        self.assertEqual(result, "Eine Person steht an der Tür.")
        self.assertEqual(len(provider._session.calls), 2)
        first = json.loads(provider._session.calls[0][1]["data"])
        second = json.loads(provider._session.calls[1][1]["data"])
        self.assertEqual(first["reasoning_effort"], "none")
        self.assertNotIn("reasoning_effort", second)
        self.assertNotIn("rejected reasoning_effort", "\n".join(captured.output))

    async def test_rejected_reasoning_effort_falls_back_only_once(self) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {
                "endpoint": "https://model.example.test/v1",
                "model": "vision",
                "reasoning_effort": "high",
            },
        )
        provider._session = FakeSession(
            FakeResponse(400, b"bad"),
            FakeResponse(400, b"bad"),
        )

        with self.assertRaisesRegex(ANALYSIS.ProviderError, "HTTP 400"):
            await provider.analyze(jpeg(), "Describe.")

        self.assertEqual(len(provider._session.calls), 2)

    async def test_rejection_without_reasoning_effort_does_not_fall_back(
        self,
    ) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {
                "endpoint": "https://model.example.test/v1",
                "model": "vision",
                "reasoning_effort": "server_default",
            },
        )
        provider._session = FakeSession(FakeResponse(400, b"bad"))

        with self.assertRaisesRegex(ANALYSIS.ProviderError, "HTTP 400"):
            await provider.analyze(jpeg(), "Describe.")

        self.assertEqual(len(provider._session.calls), 1)

    async def test_server_error_does_not_fall_back(self) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {
                "endpoint": "https://model.example.test/v1",
                "model": "vision",
                "reasoning_effort": "xhigh",
            },
        )
        provider._session = FakeSession(FakeResponse(500, b"boom"))

        with self.assertRaisesRegex(ANALYSIS.ProviderError, "HTTP 500"):
            await provider.analyze(jpeg(), "Describe.")

        self.assertEqual(len(provider._session.calls), 1)

    async def test_transport_errors_are_logged_once_and_do_not_fall_back(
        self,
    ) -> None:
        class FailingResponse:
            def __init__(self, error: BaseException) -> None:
                self.error = error

            async def __aenter__(self):
                raise self.error

            async def __aexit__(self, _exc_type, _exc, _traceback):
                return False

        for error, fragment in (
            (ANALYSIS.ClientError("connection refused"), "nicht erreichbar"),
            (TimeoutError(), "Zeitlimit"),
        ):
            with self.subTest(error=type(error).__name__):
                provider = ANALYSIS.OpenAICompatibleProvider(
                    FakeHass(),
                    {
                        "endpoint": "https://model.example.test/v1",
                        "model": "vision",
                        "reasoning_effort": "xhigh",
                    },
                )
                provider._session = FakeSession(FailingResponse(error))

                with (
                    self.assertLogs(ANALYSIS._LOGGER, "WARNING") as captured,
                    self.assertRaises(ANALYSIS.ProviderError) as context,
                ):
                    await provider.analyze(jpeg(), "Describe.")

                self.assertIn(fragment, str(context.exception))
                self.assertIs(context.exception.__cause__, error)
                # Exactly one warning for this single failed attempt.
                self.assertEqual(len(captured.records), 1)
                self.assertIn("http_status=None", captured.output[0])
                # Transport errors never trigger the effort fallback.
                self.assertEqual(len(provider._session.calls), 1)

    async def test_provider_error_is_logged_exactly_once(self) -> None:
        cases = [
            FakeResponse(503, b"upstream down"),
            FakeResponse(
                200,
                json.dumps(
                    {"choices": [{"finish_reason": "stop", "message": {"content": ""}}]}
                ).encode(),
            ),
        ]
        for response in cases:
            with self.subTest(status=response.status):
                provider = ANALYSIS.OpenAICompatibleProvider(
                    FakeHass(),
                    {"endpoint": "https://model.example.test/v1", "model": "vision"},
                )
                provider._session = FakeSession(response)

                with (
                    self.assertLogs(ANALYSIS._LOGGER, "WARNING") as captured,
                    self.assertRaises(ANALYSIS.ProviderError),
                ):
                    await provider.analyze(jpeg(), "Describe.")

                self.assertEqual(len(captured.records), 1)

    async def test_empty_response_with_effort_does_not_fall_back(self) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {
                "endpoint": "https://model.example.test/v1",
                "model": "vision",
                "reasoning_effort": "high",
            },
        )
        body = json.dumps(
            {"choices": [{"finish_reason": "stop", "message": {"content": ""}}]}
        ).encode()
        provider._session = FakeSession(FakeResponse(200, body))

        with self.assertRaisesRegex(ANALYSIS.ProviderError, "leere Antwort"):
            await provider.analyze(jpeg(), "Describe.")

        self.assertEqual(len(provider._session.calls), 1)

    async def test_provider_uses_separate_default_image_and_video_timeouts(
        self,
    ) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {
                "endpoint": "https://model.example.test/v1",
                "model": "vision-model",
            },
        )
        body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
        provider._session = FakeSession(
            FakeResponse(200, body),
            FakeResponse(200, body),
        )

        await provider.analyze(jpeg(), "Describe image.")
        await provider.analyze_video_frames([(0.0, jpeg())], "Describe video.")

        self.assertEqual(
            [call[1]["timeout"].total for call in provider._session.calls],
            [60, 180],
        )

    async def test_provider_uses_configured_video_timeout(self) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {
                "endpoint": "https://model.example.test/v1",
                "model": "vision-model",
                "video_timeout": 237,
            },
        )
        body = json.dumps({"choices": [{"message": {"content": "ok"}}]}).encode()
        provider._session = FakeSession(FakeResponse(200, body))

        await provider.analyze_video_frames([(0.0, jpeg())], "Describe video.")

        self.assertEqual(provider._session.calls[0][1]["timeout"].total, 237)

    async def test_video_request_contains_ordered_labelled_images(self) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {
                "endpoint": "https://model.example.test/v1",
                "model": "vision-model",
            },
        )
        body = json.dumps({"choices": [{"message": {"content": "movement"}}]}).encode()
        provider._session = FakeSession(FakeResponse(200, body))

        with patch.object(
            ANALYSIS,
            "_prepare_jpeg",
            side_effect=AssertionError("prepared frames must not be transcoded again"),
        ):
            result = await provider.analyze_video_frames(
                [(-1.0, jpeg()), (0.0, jpeg())],
                "Describe.",
            )

        self.assertEqual(result, "movement")
        url, kwargs = provider._session.calls[0]
        self.assertEqual(url, "https://model.example.test/v1/chat/completions")
        request = json.loads(kwargs["data"])
        content = request["messages"][0]["content"]
        self.assertEqual(content[1], {"type": "text", "text": "Frame -1 s:"})
        self.assertEqual(content[3], {"type": "text", "text": "Frame +0 s:"})
        self.assertEqual(content[-1], {"type": "text", "text": "Describe."})
        image_items = [item for item in content if item["type"] == "image_url"]
        self.assertEqual(len(image_items), 2)
        self.assertTrue(
            all(
                item["image_url"]["url"].startswith("data:image/jpeg;base64,")
                for item in image_items
            )
        )

    async def test_video_limit_counts_serialized_base64_and_json(self) -> None:
        provider = ANALYSIS.OpenAICompatibleProvider(
            FakeHass(),
            {
                "endpoint": "https://model.example.test/v1",
                "model": "vision-model",
            },
        )
        provider._session = FakeSession()

        with (
            patch.object(ANALYSIS, "MAX_VIDEO_PAYLOAD_BYTES", 200),
            self.assertRaisesRegex(ANALYSIS.SourceError, "Provider-Payload"),
        ):
            await provider.analyze_video_frames([(0.0, jpeg())], "Describe.")

        self.assertEqual(provider._session.calls, [])


class UnreachableProviderTests(unittest.IsolatedAsyncioTestCase):
    async def test_transport_errors_become_provider_errors_without_retry(self) -> None:
        class FailingResponse:
            def __init__(self, error: BaseException) -> None:
                self.error = error

            async def __aenter__(self):
                raise self.error

            async def __aexit__(self, _exc_type, _exc, _traceback):
                return False

        for error, message in (
            (
                ANALYSIS.ClientError("connection refused"),
                "Der Modell-Endpunkt ist nicht erreichbar: connection refused",
            ),
            (
                ANALYSIS.ClientResponseError(502),
                "Der Modell-Endpunkt ist nicht erreichbar: 502",
            ),
            (
                TimeoutError(),
                "Die Analyse hat das Zeitlimit von 60 Sekunden überschritten.",
            ),
        ):
            with self.subTest(error=type(error).__name__):
                provider = ANALYSIS.OpenAICompatibleProvider(
                    FakeHass(),
                    {"endpoint": "https://model.example.test/v1", "model": "vision"},
                )
                provider._session = FakeSession(FailingResponse(error))

                with self.assertRaises(ANALYSIS.ProviderError) as context:
                    await provider.analyze(jpeg(), "Describe.")

                self.assertEqual(str(context.exception), message)
                self.assertIs(context.exception.__cause__, error)
                self.assertEqual(len(provider._session.calls), 1)


class AdapterTests(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.analysis = ANALYSIS
        cls.event_id = "example-event-id"

    def adapter(self, *responses):
        client = FakeClient()
        adapter = self.analysis.FrigateAdapter(
            FakeHass(),
            FakeConfigEntry(),
            client,
        )
        adapter._session = FakeSession(*responses)
        return adapter, client

    async def test_direct_event_request_forwards_auth_and_ssl(self) -> None:
        body = b'{"id":"example-event-id","data":{"description":""}}'
        adapter, client = self.adapter(FakeResponse(200, body))

        event = await adapter.get_event(self.event_id, timeout=3.0)

        self.assertEqual(event["id"], self.event_id)
        self.assertEqual(client.legacy_event_calls, 0)
        _url, kwargs = adapter._session.calls[0]
        self.assertEqual(kwargs["headers"]["Authorization"], "test-header")
        self.assertFalse(kwargs["ssl"])
        self.assertLessEqual(kwargs["timeout"].total, 3.0)

    def test_http_status_classification(self) -> None:
        for status in (404, 408, 425, 429, 500, 503, 599):
            with self.subTest(status=status):
                error = self.analysis.FrigateAdapter._http_error(
                    "Snapshot",
                    self.event_id,
                    status,
                )
                self.assertTrue(error.transient)
                self.assertEqual(error.status, status)

        for status in (400, 401, 403, 410, 422):
            with self.subTest(status=status):
                error = self.analysis.FrigateAdapter._http_error(
                    "Snapshot",
                    self.event_id,
                    status,
                )
                self.assertFalse(error.transient)
                self.assertEqual(error.status, status)

    async def test_wrapped_auth_errors_keep_status_and_retry_policy(self) -> None:
        # Prefer the outer status, then explicit cause, then implicit context.
        for outer_status, cause_status, expected in (
            (401, 503, 401),
            (None, 503, 503),
            (None, None, 403),
        ):
            with self.subTest(outer_status=outer_status, cause_status=cause_status):
                outer = RuntimeError()
                outer.status = outer_status
                outer.__context__ = ANALYSIS.ClientResponseError(403)
                if cause_status is not None:
                    outer.__cause__ = ANALYSIS.ClientResponseError(cause_status)
                adapter, client = self.adapter()
                client.get_auth_headers = AsyncMock(side_effect=outer)
                with self.assertRaises(ANALYSIS.FrigateEventError) as caught:
                    await adapter.get_event(self.event_id)
                self.assertEqual(caught.exception.status, expected)
                self.assertEqual(caught.exception.transient, expected == 503)
                if expected == 503:
                    self.assertIs(caught.exception.during_auth, True)
                self.assertEqual(
                    isinstance(caught.exception, ANALYSIS.FrigateAuthenticationError),
                    expected != 503,
                )

    async def test_statusless_auth_chains_handle_cycles_and_network_errors(
        self,
    ) -> None:
        for inner in (RuntimeError(), TimeoutError(), ANALYSIS.ClientError()):
            with self.subTest(inner=type(inner).__name__):
                outer = RuntimeError()
                outer.__cause__ = inner
                inner.__context__ = outer
                adapter, client = self.adapter()
                client.get_auth_headers = AsyncMock(side_effect=outer)
                with self.assertRaises(ANALYSIS.FrigateEventError) as caught:
                    await adapter.get_event(self.event_id)
                self.assertIsNone(caught.exception.status)
                self.assertEqual(
                    caught.exception.transient, not isinstance(inner, RuntimeError)
                )

    async def test_empty_snapshot_is_transient(self) -> None:
        adapter, _client = self.adapter(FakeResponse(200, b""))
        with self.assertRaises(self.analysis.FrigateEventError) as context:
            await adapter.get_snapshot(self.event_id, timeout=3.0)
        self.assertTrue(context.exception.transient)

    async def test_clean_snapshot_uses_annotation_free_frigate_route(self) -> None:
        adapter, _client = self.adapter(FakeResponse(200, b"clean-webp"))

        result = await adapter.get_clean_snapshot(self.event_id, timeout=3.0)

        self.assertEqual(result, b"clean-webp")
        url, kwargs = adapter._session.calls[0]
        self.assertEqual(
            str(url),
            "https://frigate.example.test/api/events/"
            "example-event-id/snapshot-clean.webp",
        )
        self.assertEqual(kwargs["headers"]["Authorization"], "test-header")
        self.assertFalse(kwargs["ssl"])

    async def test_recording_snapshot_uses_exact_camera_and_timestamp(self) -> None:
        adapter, _client = self.adapter(FakeResponse(200, jpeg()))

        result = await adapter.get_recording_snapshot(
            self.event_id,
            "ultra_wide",
            1720000000.125,
            timeout=3.0,
        )

        self.assertTrue(result)
        url, kwargs = adapter._session.calls[0]
        self.assertEqual(
            str(url),
            "https://frigate.example.test/api/ultra_wide/recordings/"
            "1720000000.125000/snapshot.jpg",
        )
        self.assertEqual(kwargs["headers"]["Authorization"], "test-header")
        self.assertFalse(kwargs["ssl"])

    async def test_statusless_auth_failure_does_not_enter_detect_fallback(self) -> None:
        event_body = (
            b'{"id":"example-event-id","camera":"driveway",'
            b'"start_time":100.0,"data":{}}'
        )
        client = SecondAuthCallFailsClient()
        adapter = self.analysis.FrigateAdapter(
            FakeHass(),
            FakeConfigEntry(),
            client,
        )
        adapter._session = FakeSession(
            FakeResponse(200, event_body),
            FakeResponse(200, event_body),
            FakeResponse(200, jpeg()),
        )
        runtime = self.analysis.RuntimeData(
            hass=FakeHass(),
            entry=FakeEntry(),
            frigate_entry=None,
            provider=FakeProvider(self.analysis),
            frigate=adapter,
        )

        with self.assertRaises(self.analysis.FrigateAuthenticationError) as context:
            await self.analysis._wait_for_recording_snapshot(
                runtime,
                event_id=self.event_id,
                force=False,
                wait_timeout=20,
            )

        self.assertIsNone(context.exception.status)
        self.assertEqual(client.auth_calls, 2)
        self.assertEqual(len(adapter._session.calls), 1)

    async def test_invalid_event_json_and_wrong_id_are_permanent(self) -> None:
        for body in (
            b"not-json",
            b'{"id":"another-event","data":{}}',
        ):
            with self.subTest(body=body):
                adapter, _client = self.adapter(FakeResponse(200, body))
                with self.assertRaises(self.analysis.FrigateEventError) as context:
                    await adapter.get_event(self.event_id, timeout=3.0)
                self.assertFalse(context.exception.transient)

    def test_non_image_content_is_a_permanent_source_error(self) -> None:
        with self.assertRaises(self.analysis.SourceError):
            self.analysis._prepare_jpeg(b"not-an-image", 1280)


class RaisingResponse:
    """A request whose response context raises before any status is read."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    async def __aenter__(self):
        raise self.error

    async def __aexit__(self, _exc_type, _exc, _traceback):
        return False


class FrigateRequestErrorTests(unittest.IsolatedAsyncioTestCase):
    """Pin the exact error mapping of every authenticated Frigate request."""

    event_id = "example-event-id"
    mb = 1024 * 1024
    # name, source, request path, response limit, size label, "is" verb
    requests = (
        ("event", "Ereignisdaten", "api/events/example-event-id", 2, "sind"),
        ("snapshot", "Snapshot", "api/events/example-event-id/snapshot.jpg", 25, "ist"),
        (
            "clean",
            "Clean-Snapshot",
            "api/events/example-event-id/snapshot-clean.webp",
            25,
            "ist",
        ),
        (
            "recording",
            "Recording-Snapshot",
            "api/driveway/recordings/1720000000.500000/snapshot.jpg",
            25,
            "ist",
        ),
    )

    def adapter(self, *responses):
        adapter = ANALYSIS.FrigateAdapter(FakeHass(), FakeConfigEntry(), FakeClient())
        adapter._session = FakeSession(*responses)
        return adapter

    async def fetch(self, name: str, adapter):
        if name == "event":
            return await adapter.get_event(self.event_id, timeout=3.0)
        if name == "snapshot":
            return await adapter.get_snapshot(self.event_id, timeout=3.0)
        if name == "clean":
            return await adapter.get_clean_snapshot(self.event_id, timeout=3.0)
        return await adapter.get_recording_snapshot(
            self.event_id, "driveway", 1720000000.5, timeout=3.0
        )

    async def assert_error(self, name, response, message, *, transient, status):
        adapter = self.adapter(response)
        with self.assertRaises(ANALYSIS.FrigateEventError) as context:
            await self.fetch(name, adapter)
        error = context.exception
        self.assertEqual(str(error), message)
        self.assertIs(type(error), ANALYSIS.FrigateEventError)
        self.assertIs(error.transient, transient)
        self.assertEqual(error.status, status)
        self.assertEqual(len(adapter._session.calls), 1)
        return error

    async def test_requests_use_exact_route_auth_ssl_and_remaining_timeout(self):
        for name, _source, path, _limit, _verb in self.requests:
            with self.subTest(request=name):
                body = b'{"id":"example-event-id"}' if name == "event" else jpeg()
                adapter = self.adapter(FakeResponse(200, body))

                await self.fetch(name, adapter)

                url, kwargs = adapter._session.calls[0]
                self.assertEqual(str(url), f"https://frigate.example.test/{path}")
                self.assertEqual(kwargs["headers"], {"Authorization": "test-header"})
                self.assertIs(kwargs["ssl"], False)
                self.assertGreater(kwargs["timeout"].total, 2.5)
                self.assertLessEqual(kwargs["timeout"].total, 3.0)

    async def test_http_status_errors_are_classified_before_reading(self):
        for name, source, _path, limit, _verb in self.requests:
            prefix = f"{source} für Frigate-Ereignis {self.event_id}"
            denied = (
                f"Frigate hat den Zugriff auf {source} für Ereignis "
                f"{self.event_id} abgelehnt"
            )
            for status, message, transient in (
                (401, f"{denied} (HTTP 401).", False),
                (403, f"{denied} (HTTP 403).", False),
                (404, f"{prefix} ist noch nicht verfügbar.", True),
                (410, f"{prefix} antwortete mit HTTP 410.", False),
                (503, f"{prefix} antwortete mit HTTP 503.", True),
            ):
                with self.subTest(request=name, status=status):
                    response = FakeResponse(status, b"error page")
                    # The status wins even over an oversized error body.
                    response.content_length = limit * self.mb + 1
                    error = await self.assert_error(
                        name, response, message, transient=transient, status=status
                    )
                    self.assertIsNone(error.__cause__)

    async def test_client_response_errors_use_the_http_classification(self):
        for name, source, _path, _limit, _verb in self.requests:
            with self.subTest(request=name):
                raised = ANALYSIS.ClientResponseError(502)
                error = await self.assert_error(
                    name,
                    RaisingResponse(raised),
                    f"{source} für Frigate-Ereignis {self.event_id} "
                    "antwortete mit HTTP 502.",
                    transient=True,
                    status=502,
                )
                self.assertIs(error.__cause__, raised)

    async def test_network_errors_and_timeouts_are_transient(self):
        for name, source, _path, _limit, verb in self.requests:
            for raised in (ANALYSIS.ClientError("reset"), TimeoutError()):
                with self.subTest(request=name, error=type(raised).__name__):
                    error = await self.assert_error(
                        name,
                        RaisingResponse(raised),
                        f"{source} für Frigate-Ereignis {self.event_id} "
                        f"{verb} vorübergehend nicht erreichbar.",
                        transient=True,
                        status=None,
                    )
                    self.assertIs(error.__cause__, raised)

    async def test_declared_and_streamed_bodies_over_the_limit_are_permanent(self):
        for name, source, _path, limit, _verb in self.requests:
            message = (
                f"{source} für Frigate-Ereignis {self.event_id} "
                f"überschreitet die erlaubte Größe von {limit} MB."
            )
            declared = FakeResponse(200, b"{}")
            declared.content_length = limit * self.mb + 1
            streamed = FakeResponse(200, bytes(limit * self.mb + 1))
            streamed.content_length = None
            for kind, response in (("declared", declared), ("streamed", streamed)):
                with self.subTest(request=name, body=kind):
                    await self.assert_error(
                        name, response, message, transient=False, status=None
                    )

    async def test_bodies_at_the_exact_limit_are_accepted(self):
        for name, _source, _path, limit, _verb in self.requests:
            with self.subTest(request=name):
                size = limit * self.mb
                if name == "event":
                    head = b'{"id":"example-event-id","pad":"'
                    body = head + b"x" * (size - len(head) - 2) + b'"}'
                else:
                    body = b"x" * size
                self.assertEqual(len(body), size)
                response = FakeResponse(200, body)
                response.content_length = None

                result = await self.fetch(name, self.adapter(response))

                if name == "event":
                    self.assertEqual(result["id"], self.event_id)
                else:
                    self.assertEqual(len(result), size)

    async def test_only_binary_requests_reject_an_empty_body_as_transient(self):
        for name, source, _path, _limit, _verb in self.requests[1:]:
            with self.subTest(request=name):
                await self.assert_error(
                    name,
                    FakeResponse(200, b""),
                    f"{source} für Frigate-Ereignis {self.event_id} ist noch leer.",
                    transient=True,
                    status=None,
                )
        await self.assert_error(
            "event",
            FakeResponse(200, b""),
            f"Frigate lieferte für Ereignis {self.event_id} keine gültigen "
            "Ereignisdaten.",
            transient=False,
            status=None,
        )


if __name__ == "__main__":
    unittest.main()
