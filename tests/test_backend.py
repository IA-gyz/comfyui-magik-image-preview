"""Unit tests for comfyui-magik-image-preview (MagikImagePreview + delete endpoint).

Run in the isolated dev environment only (never against production):

    .dev-comfyui/dev-venv/bin/python comfyui-magik-image-preview/tests/test_backend.py

(run from the workspace root; stdlib unittest, no pytest required)

Environment notes:
- The ComfyUI core modules the pack imports at load time (``folder_paths``,
  ``comfy.cli_args``, ``server``) are replaced with lightweight stubs installed
  in ``sys.modules`` before the pack is loaded from disk as a package. Only
  NumPy, Pillow and aiohttp are real (all present in the dev venv). Batch
  inputs use a small NumPy tensor adapter exposing the torch API subset the
  node uses (``detach().cpu().float().numpy()`` plus the sequence/array
  protocol), so no Torch install and no running ComfyUI are required.
- Every test redirects the stubbed ``folder_paths`` temp directory to a fresh
  temporary directory, so nothing is written outside it and production paths
  are never touched.

Coverage (mirrors the README "Validation" section):
1. Ordered batches and metadata: UI payload contract, file naming/order, one
   generation id per run, distinct ids across runs, PNG text chunks carrying
   the prompt and extra PNG info, exact [0,1] -> [0,255] pixel scaling.
2. Empty batches: ``None`` and zero-length batches return an empty ``ui``
   payload and create no files.
3. Grayscale/RGB/RGBA and non-finite values: image modes per channel count,
   NaN/Inf/out-of-range sanitization, thumbnail bounded to 256 px.
4. Disabled metadata and invalid channel counts: ``--disable-metadata`` writes
   no text chunks; bad ndim, channel counts and non-positive dimensions raise
   ValueError.
5. Delete endpoint: valid/missing/rejected filenames (including traversal and
   case attempts), malformed JSON bodies, empty file lists, OS-error 500s.
6. Registration and schema: class/display mappings, WEB_DIRECTORY, INPUT_TYPES
   structure, OUTPUT_NODE/FUNCTION/CATEGORY.

Not covered here: the frontend (``web/magik_image_preview.js``). DOM rendering
and the ComfyUI widget lifecycle need a real browser + ComfyUI frontend and
are not unit-tested.
"""

import importlib.util
import inspect
import json
import sys
import tempfile
import types
import unittest
import uuid
from pathlib import Path
from typing import cast

import numpy as np
from PIL import Image
from PIL.PngImagePlugin import PngImageFile

TESTS_DIR = Path(__file__).resolve().parent
PACK_DIR = TESTS_DIR.parent


# ---------------------------------------------------------------------------
# Stubs for the ComfyUI core modules the pack imports at load time
# ---------------------------------------------------------------------------

class _FolderPathsStub:
    """Mutable stand-in for ComfyUI's ``folder_paths`` (temp directory only)."""

    def __init__(self):
        self.temp_dir = None

    def get_temp_directory(self):
        return self.temp_dir

    def set_temp_directory(self, path):
        self.temp_dir = path


folder_paths = _FolderPathsStub()
sys.modules["folder_paths"] = folder_paths


class _ArgsStub:
    """Stand-in for ``comfy.cli_args.args``; ``disable_metadata`` is toggled
    per test to mirror ComfyUI's ``--disable-metadata`` flag."""

    disable_metadata = False


args_stub = types.ModuleType("comfy.cli_args")
args_stub.args = _ArgsStub()
comfy_stub = types.ModuleType("comfy")
sys.modules["comfy"] = comfy_stub
sys.modules["comfy.cli_args"] = args_stub


# The pack registers its delete route at import time via
# ``@PromptServer.instance.routes.post(...)``; capture the handler instead of
# building a real PromptServer (whose __init__ needs a live event loop and
# asset manager).
ROUTES = {}


class _RoutesStub:
    def post(self, path):
        def decorator(func):
            ROUTES[path] = func
            return func
        return decorator


class PromptServer:
    instance = types.SimpleNamespace(routes=_RoutesStub())


server_stub = types.ModuleType("server")
server_stub.PromptServer = PromptServer
sys.modules["server"] = server_stub


# ---------------------------------------------------------------------------
# Pack loading (hyphenated directory name requires importlib; the package is
# loaded under an alias so relative imports in __init__.py work)
# ---------------------------------------------------------------------------

def _load_pack():
    spec = importlib.util.spec_from_file_location(
        "magik_image_preview_pack",
        PACK_DIR / "__init__.py",
        submodule_search_locations=[str(PACK_DIR)],
    )
    module = importlib.util.module_from_spec(spec)
    sys.modules["magik_image_preview_pack"] = module
    spec.loader.exec_module(module)
    return module


pack = _load_pack()
impl = sys.modules["magik_image_preview_pack.magik_image_preview"]
Node = pack.MagikImagePreview
DELETE = ROUTES["/magik_image_preview/delete"]


# ---------------------------------------------------------------------------
# Tensor adapter: the torch API subset the node actually uses
# ---------------------------------------------------------------------------

class TensorAdapter:
    """Numpy-backed stand-in for a torch tensor.

    Supports the chained ``detach().cpu().float().numpy()`` conversion plus
    ``ndim``, ``shape``, ``len()``, iteration and indexing, which is exactly
    what ``MagikImagePreview.preview`` exercises.
    """

    def __init__(self, array):
        self._array = np.asarray(array, dtype=np.float32)

    def detach(self):
        return self

    def cpu(self):
        return self

    def float(self):
        return self

    def numpy(self):
        return self._array

    @property
    def ndim(self):
        return self._array.ndim

    @property
    def shape(self):
        return self._array.shape

    def __len__(self):
        return len(self._array)

    def __getitem__(self, index):
        return TensorAdapter(self._array[index])


def batch(n, h, w, c=3, value=0.5):
    """Deterministic [n, H, W, C] batch filled with a constant value."""
    return TensorAdapter(np.full((n, h, w, c), float(value), dtype=np.float32))


# ---------------------------------------------------------------------------
# Base with per-test isolation
# ---------------------------------------------------------------------------

class PreviewTestBase(unittest.TestCase):
    """Fresh temp dir as the ComfyUI temp directory + metadata flag reset."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="magik_imgprev_test_")
        self.addCleanup(self._tmp.cleanup)
        folder_paths.set_temp_directory(self._tmp.name)
        self.preview_dir = Path(self._tmp.name) / impl.PREVIEW_SUBFOLDER
        _ArgsStub.disable_metadata = False

    def tearDown(self):
        _ArgsStub.disable_metadata = False
        super().tearDown()

    def run_preview(self, images, prompt=None, extra_pnginfo=None):
        return Node().preview(images, prompt=prompt, extra_pnginfo=extra_pnginfo)

    def previewed(self, result):
        return result["ui"]["magik_preview"]

    def pixels(self, filename):
        with Image.open(self.preview_dir / filename) as img:
            return np.asarray(img)

    def png_text(self, filename):
        with Image.open(self.preview_dir / filename) as img:
            # Image.open returns a PngImageFile for PNGs, which carries .text.
            return dict(cast(PngImageFile, img).text)

    def png_mode(self, filename):
        with Image.open(self.preview_dir / filename) as img:
            return img.mode


# ---------------------------------------------------------------------------
# 1. Ordered batches and metadata
# ---------------------------------------------------------------------------

class OrderedBatchAndMetadataTests(PreviewTestBase):
    def test_ui_payload_contract_and_file_order(self):
        result = self.run_preview(batch(3, 8, 12, 3))
        items = self.previewed(result)
        self.assertEqual(len(items), 3)

        generations = {item["generation"] for item in items}
        self.assertEqual(len(generations), 1, "one run must share one generation id")
        gen = generations.pop()
        self.assertRegex(gen, r"^[0-9a-f]{32}$")

        self.assertEqual([item["batch_index"] for item in items], [0, 1, 2])
        for index, item in enumerate(items):
            self.assertEqual(item["filename"], f"{gen}_{index:05}.png")
            self.assertEqual(item["thumbnail"], f"{gen}_{index:05}_thumb.webp")
            self.assertEqual(item["subfolder"], "magik_image_preview")
            self.assertEqual(item["type"], "temp")
            self.assertEqual((item["width"], item["height"]), (12, 8))
            self.assertTrue((self.preview_dir / item["filename"]).is_file())
            self.assertTrue((self.preview_dir / item["thumbnail"]).is_file())

    def test_separate_runs_get_distinct_generation_ids(self):
        first = self.previewed(self.run_preview(batch(1, 8, 12, 3)))[0]["generation"]
        second = self.previewed(self.run_preview(batch(1, 8, 12, 3)))[0]["generation"]
        self.assertNotEqual(first, second)
        # Both runs' files coexist (history retains multiple generations).
        self.assertEqual(len(list(self.preview_dir.glob("*.png"))), 2)

    def test_png_metadata_contains_prompt_and_extra_info(self):
        prompt = {"7": {"class_type": "KSampler", "inputs": {"seed": 42}}}
        extra = {"workflow": {"nodes": [], "links": []}, "node_versions": {"x": "1"}}
        item = self.previewed(
            self.run_preview(batch(2, 4, 4, 3), prompt=prompt, extra_pnginfo=extra)
        )[0]
        text = self.png_text(item["filename"])
        self.assertEqual(text["prompt"], json.dumps(prompt))
        self.assertEqual(text["workflow"], json.dumps(extra["workflow"]))
        self.assertEqual(text["node_versions"], json.dumps(extra["node_versions"]))

    def test_pixel_values_scaled_to_unit_range(self):
        array = np.zeros((3, 4, 4, 3), dtype=np.float32)
        array[0] = 0.0
        array[1] = 0.5
        array[2] = 1.0
        items = self.previewed(self.run_preview(TensorAdapter(array)))
        # (value * 255) truncated to uint8: 0.5 -> 127
        expected = [np.zeros((4, 4, 3), np.uint8),
                    np.full((4, 4, 3), 127, np.uint8),
                    np.full((4, 4, 3), 255, np.uint8)]
        for item, want in zip(items, expected):
            np.testing.assert_array_equal(self.pixels(item["filename"]), want)


# ---------------------------------------------------------------------------
# 2. Empty batches
# ---------------------------------------------------------------------------

class EmptyBatchTests(PreviewTestBase):
    def test_none_input_returns_empty_payload_and_writes_nothing(self):
        result = self.run_preview(None)
        self.assertEqual(result, {"ui": {"magik_preview": []}})
        self.assertFalse(self.preview_dir.exists())

    def test_zero_length_batch_returns_empty_payload_and_writes_nothing(self):
        result = self.run_preview(TensorAdapter(np.zeros((0, 4, 4, 3), np.float32)))
        self.assertEqual(result, {"ui": {"magik_preview": []}})
        self.assertFalse(self.preview_dir.exists())


# ---------------------------------------------------------------------------
# 3. Grayscale/RGB/RGBA and non-finite values
# ---------------------------------------------------------------------------

class ChannelAndNonFiniteTests(PreviewTestBase):
    def test_grayscale_saved_as_L_mode(self):
        item = self.previewed(self.run_preview(batch(1, 6, 6, 1, 0.5)))[0]
        self.assertEqual(self.png_mode(item["filename"]), "L")
        np.testing.assert_array_equal(
            self.pixels(item["filename"]), np.full((6, 6), 127, np.uint8))

    def test_rgb_and_rgba_modes(self):
        rgb = self.previewed(self.run_preview(batch(1, 5, 5, 3, 0.5)))[0]
        rgba = self.previewed(self.run_preview(batch(1, 5, 5, 4, 0.5)))[0]
        self.assertEqual(self.png_mode(rgb["filename"]), "RGB")
        self.assertEqual(self.png_mode(rgba["filename"]), "RGBA")
        np.testing.assert_array_equal(
            self.pixels(rgba["filename"]),
            np.full((5, 5, 4), 127, np.uint8))

    def test_non_finite_and_out_of_range_values_are_sanitized(self):
        # nan -> 0, +inf -> 255, -inf -> 0, -0.5 clipped -> 0
        array = np.array([[[[np.nan], [np.inf]],
                           [[-np.inf], [-0.5]]]], dtype=np.float32)
        item = self.previewed(self.run_preview(TensorAdapter(array)))[0]
        np.testing.assert_array_equal(
            self.pixels(item["filename"]),
            np.array([[0, 255], [0, 0]], np.uint8))

        # 1.5 clipped -> 255
        item = self.previewed(self.run_preview(batch(1, 2, 2, 1, 1.5)))[0]
        np.testing.assert_array_equal(
            self.pixels(item["filename"]), np.full((2, 2), 255, np.uint8))

    def test_thumbnail_bounded_to_256_with_aspect_preserved(self):
        item = self.previewed(self.run_preview(batch(1, 256, 512, 3)))[0]
        with Image.open(self.preview_dir / item["thumbnail"]) as thumb:
            self.assertEqual(thumb.size, (256, 128))
        # The full-resolution PNG is untouched by the thumbnail step.
        with Image.open(self.preview_dir / item["filename"]) as full:
            self.assertEqual(full.size, (512, 256))


# ---------------------------------------------------------------------------
# 4. Disabled metadata and invalid channel counts
# ---------------------------------------------------------------------------

class DisabledMetadataAndInvalidInputTests(PreviewTestBase):
    def test_metadata_disabled_writes_no_text_chunks(self):
        _ArgsStub.disable_metadata = True
        item = self.previewed(self.run_preview(
            batch(1, 4, 4, 3),
            prompt={"1": {"class_type": "KSampler"}},
            extra_pnginfo={"workflow": {"nodes": []}},
        ))[0]
        self.assertEqual(self.png_text(item["filename"]), {})

    def test_invalid_ndim_raises(self):
        for shape in ((4, 4, 3), (2, 2), (1, 2, 2, 4, 3)):
            with self.subTest(shape=shape), self.assertRaisesRegex(ValueError, "batch"):
                self.run_preview(TensorAdapter(np.zeros(shape, np.float32)))

    def test_invalid_channel_count_raises(self):
        for channels in (0, 2, 5):
            with self.subTest(channels=channels), self.assertRaisesRegex(ValueError, "channels"):
                self.run_preview(batch(1, 4, 4, channels))

    def test_non_positive_dimensions_raise(self):
        for shape in ((1, 0, 4, 3), (1, 4, 0, 3)):
            with self.subTest(shape=shape), self.assertRaisesRegex(ValueError, "positive"):
                self.run_preview(TensorAdapter(np.zeros(shape, np.float32)))


# ---------------------------------------------------------------------------
# 5. Delete endpoint
# ---------------------------------------------------------------------------

class FakeRequest:
    def __init__(self, payload=None, json_error=False):
        self._payload = payload
        self._json_error = json_error

    async def json(self):
        if self._json_error:
            raise ValueError("invalid JSON")
        return self._payload


async def response_json(response):
    text = response.text
    if callable(text):
        text = text()
        if inspect.isawaitable(text):
            text = await text
    return json.loads(text)


class DeleteEndpointTests(PreviewTestBase, unittest.IsolatedAsyncioTestCase):
    def write_preview_file(self, name, data=b"0" * 16):
        self.preview_dir.mkdir(parents=True, exist_ok=True)
        path = self.preview_dir / name
        path.write_bytes(data)
        return path

    async def call_delete(self, payload=None, json_error=False):
        response = await DELETE(FakeRequest(payload=payload, json_error=json_error))
        return response.status, await response_json(response)

    async def test_deletes_existing_reports_missing_and_rejects_invalid(self):
        gen = uuid.uuid4().hex
        existing_png = self.write_preview_file(f"{gen}_00001.png")
        existing_thumb = self.write_preview_file(f"{gen}_00002_thumb.webp")
        missing = f"{gen}_00003.png"
        # Rejected: traversal, absolute path, wrong case, wrong extension,
        # index too long, empty string.
        evil = self.write_preview_file("keep-me.png")
        bad_names = ["../keep-me.png", str(evil), f"{gen.upper()}_00004.png",
                     f"{gen}_00004.jpg", f"{gen}_000004.png", ""]
        status, body = await self.call_delete({"files": [
            f"{gen}_00001.png", existing_thumb.name, missing, *bad_names]})
        self.assertEqual(status, 200)
        self.assertEqual(body["deleted"], [f"{gen}_00001.png", f"{gen}_00002_thumb.webp"])
        self.assertEqual(body["missing"], [missing])
        self.assertEqual(body["rejected"], bad_names)
        self.assertFalse(existing_png.exists())
        self.assertFalse((self.preview_dir / existing_thumb.name).exists())
        self.assertTrue(evil.exists(), "rejected names must never be deleted")

    async def test_empty_file_list_is_accepted(self):
        status, body = await self.call_delete({"files": []})
        self.assertEqual(status, 200)
        self.assertEqual(body, {"deleted": [], "missing": [], "rejected": []})

    async def test_malformed_bodies_are_400(self):
        for payload, json_error in (
            (None, True),                      # unparseable JSON
            ([1, 2, 3], False),                # not an object
            ("text", False),                   # not an object
            ({"files": "x.png"}, False),       # files not a list
            ({"files": [1]}, False),           # non-string entries
            ({}, False),                       # missing files key
        ):
            with self.subTest(payload=payload, json_error=json_error):
                status, body = await self.call_delete(payload, json_error=json_error)
                self.assertEqual(status, 400)
                self.assertIn("error", body)

    async def test_os_error_returns_500(self):
        # A directory whose name matches the allowlist makes os.remove raise
        # IsADirectoryError (an OSError), exercising the 500 branch.
        gen = uuid.uuid4().hex
        blocked = self.preview_dir / f"{gen}_00001.png"
        blocked.mkdir(parents=True)
        status, body = await self.call_delete({"files": [f"{gen}_00001.png"]})
        self.assertEqual(status, 500)
        self.assertIn("error", body)
        self.assertTrue(blocked.is_dir())


# ---------------------------------------------------------------------------
# 6. Registration and schema
# ---------------------------------------------------------------------------

class RegistrationTests(unittest.TestCase):
    def test_module_mappings_and_web_directory(self):
        self.assertEqual(pack.NODE_CLASS_MAPPINGS, {"MagikImagePreview": Node})
        self.assertEqual(
            pack.NODE_DISPLAY_NAME_MAPPINGS,
            {"MagikImagePreview": "Magik Image Preview"})
        self.assertEqual(pack.WEB_DIRECTORY, "./web")
        self.assertTrue((PACK_DIR / "web").is_dir())
        self.assertTrue((PACK_DIR / "web" / "magik_image_preview.js").is_file())

    def test_node_schema(self):
        self.assertEqual(Node.RETURN_TYPES, ())
        self.assertEqual(Node.FUNCTION, "preview")
        self.assertTrue(Node.OUTPUT_NODE)
        self.assertEqual(Node.CATEGORY, "Magik/Image")
        inputs = Node.INPUT_TYPES()
        self.assertEqual(inputs["required"]["images"], ("IMAGE",))
        self.assertEqual(inputs["hidden"]["prompt"], "PROMPT")
        self.assertEqual(inputs["hidden"]["extra_pnginfo"], "EXTRA_PNGINFO")


if __name__ == "__main__":
    unittest.main(verbosity=2)