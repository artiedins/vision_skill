#!/usr/bin/env python3
import argparse
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

from PIL import Image

import vision
from vlib import client, config, images, ledger, runs


class JsonExtraction(unittest.TestCase):
    def test_plain_object_and_array(self):
        self.assertEqual(runs.extract_json('{"a": 1}'), {"a": 1})
        self.assertEqual(runs.extract_json("[1, 2]"), [1, 2])

    def test_fenced_block(self):
        self.assertEqual(runs.extract_json('```json\n{"a": 2}\n```'), {"a": 2})

    def test_fenced_block_beats_bracketed_lead_in_prose(self):
        text = 'Reference [1] has [illegible] text:\n```json\n{"ok": true, "n": 7}\n```'
        self.assertEqual(runs.extract_json(text), {"ok": True, "n": 7})

    def test_lead_in_prose(self):
        self.assertEqual(runs.extract_json('Here is the JSON:\n{"a": 3}\nAnything else?'), {"a": 3})

    def test_scalar_and_garbage(self):
        self.assertIsNone(runs.extract_json("42"))
        self.assertIsNone(runs.extract_json("no json at all"))
        self.assertIsNone(runs.extract_json('{"a": NaN}'))


class Money(unittest.TestCase):
    def test_scale_resolution(self):
        self.assertEqual(ledger.money(None), "unknown")
        self.assertEqual(ledger.money(0.000214), "$0.000214")
        self.assertEqual(ledger.money(0.0123), "$0.0123")
        self.assertEqual(ledger.money(0.6123), "$0.6123")
        self.assertEqual(ledger.money(983.3218), "$983.32")


class TokenBudget(unittest.TestCase):
    def test_defaults_follow_effort(self):
        self.assertEqual(vision.resolve_tokens("high", 0), 6000)
        self.assertEqual(vision.resolve_tokens("medium", 0), 6000)
        self.assertEqual(vision.resolve_tokens("low", 0), 2000)
        self.assertEqual(vision.resolve_tokens("high", 1200), 1200)

    def test_small_explicit_cap_warns_only_at_medium_or_high_effort(self):
        buf = io.StringIO()
        req = vision.Request(model="openai/gpt-6.1-terra", prompt="Hi", effort="medium", max_tokens=1600)
        with mock.patch.object(sys, "stderr", buf):
            vision.make_payload(req, preloaded=[])
        self.assertIn("WARNING", buf.getvalue())
        self.assertIn("finish_reason=length", buf.getvalue())
        for effort, cap in (("low", 1200), ("high", 0), ("medium", 4000)):
            buf = io.StringIO()
            req = vision.Request(model="openai/gpt-6.1-terra", prompt="Hi", effort=effort, max_tokens=cap)
            with mock.patch.object(sys, "stderr", buf):
                vision.make_payload(req, preloaded=[])
            self.assertEqual(buf.getvalue(), "")


class ConfigAndModels(unittest.TestCase):
    def test_allow_list_pins_and_short_names(self):
        self.assertTrue(all(not m.slug.startswith("anthropic/") for m in config.ALLOWED))
        defaults = [m.slug for m in config.ALLOWED if m.default_look]
        self.assertEqual(defaults, ["openai/gpt-6.1-terra"])
        self.assertEqual(config.BY_SLUG[config.resolve_model("gemini-4-carbon")].endpoint, "google-ai-studio/flex")
        self.assertEqual(config.BY_SLUG[config.resolve_model("gemini-helium")].endpoint, "google-ai-studio/flex")
        self.assertEqual(config.BY_SLUG[config.resolve_model("gemini-4-argon")].endpoint, "google-vertex/global")
        self.assertEqual(config.BY_SLUG[config.resolve_model("gpt-6.3-astra")].endpoint, "amazon-bedrock/global")
        self.assertEqual(config.BY_SLUG[config.resolve_model("gpt-6.2-sol")].endpoint, "amazon-bedrock/global")
        self.assertEqual(config.BY_SLUG[config.resolve_model("muse-ember-1.1")].endpoint, "google-vertex/global")

    def test_env_merges_when_first_file_lacks_key(self):
        tmp = Path(tempfile.mkdtemp(prefix="vision_test_"))
        first = tmp / "first.env"
        second = tmp / "second.env"
        first.write_text("UNRELATED=1\n", encoding="utf-8")
        second.write_text("OR_API_KEY=sk-from-second\nOR_MGMNT_KEY=sk-mgmnt\n", encoding="utf-8")
        with mock.patch.object(config, "_env_candidates", return_value=[first, second]):
            with mock.patch.dict("os.environ", {}, clear=True):
                cfg = config.load_config(state_dir=str(tmp / "state"))
        self.assertEqual(cfg.api_key, "sk-from-second")
        self.assertEqual(cfg.mgmt_key, "sk-mgmnt")
        self.assertEqual(cfg.env_file, second)


class PrepAndImages(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="vision_test_"))

    def test_auto_format_follows_source(self):
        png = self.tmp / "shot.png"
        Image.new("RGB", (40, 30), (10, 120, 200)).save(png)
        jpg = self.tmp / "photo.jpg"
        Image.new("RGB", (40, 30), (10, 120, 200)).save(jpg, "JPEG")
        out = self.tmp / "out"
        manifest = self.tmp / "manifest.json"
        variants = images.variant_list("full", long_edge=20, name="small")
        results = images.prepare(png, out, variants, manifest=manifest)
        self.assertTrue(results[0]["path"].endswith(".png"))
        self.assertTrue(Path(results[0]["path"]).is_file())
        written = json.loads(manifest.read_text())
        self.assertEqual(list(written), ["variants"])
        self.assertEqual(written["variants"][0]["path"], results[0]["path"])
        jpeg_results = images.prepare(jpg, self.tmp / "out2", variants)
        self.assertTrue(jpeg_results[0]["path"].endswith(".jpg"))

    def test_forcing_png_for_a_photo(self):
        jpg = self.tmp / "photo.jpg"
        Image.new("RGB", (20, 20), (1, 2, 3)).save(jpg, "JPEG")
        results = images.prepare(jpg, self.tmp / "out", images.variant_list("full", long_edge=10), format="png")
        with Image.open(results[0]["path"]) as check:
            self.assertEqual(check.format, "PNG")

    def test_16bit_png_scales_without_clipping_to_white(self):
        src = self.tmp / "depth16.png"
        img16 = Image.new("I;16", (16, 16), 32768)
        img16.save(src)
        mime, raw = images.upload_bytes(src)
        self.assertEqual(mime, "image/png")
        with Image.open(io.BytesIO(raw)) as out:
            pixel = out.getpixel((8, 8))
        self.assertEqual(pixel, (128, 128, 128))
        # Float images in [0, 1] should also scale to 8-bit grayscale instead of clipping.
        fimg = images._scale_16bit(Image.new("F", (4, 4), 0.5))
        self.assertEqual(fimg.mode, "L")
        self.assertEqual(fimg.getpixel((0, 0)), 127)

    def test_corrupt_icc_profile_falls_back_cleanly(self):
        src = self.tmp / "bad_icc.png"
        Image.new("RGB", (16, 16), (40, 90, 140)).save(src, icc_profile=b"corrupt-profile-bytes")
        mime, raw = images.upload_bytes(src)
        self.assertEqual(mime, "image/png")
        with Image.open(io.BytesIO(raw)) as out:
            self.assertEqual(out.getpixel((4, 4)), (40, 90, 140))

    def test_norm_webp_is_not_sent_as_jpeg(self):
        src = self.tmp / "shot.norm.webp"
        Image.new("RGB", (20, 20), (10, 20, 30)).save(src, "WEBP")
        mime, raw = images.upload_bytes(src)
        self.assertEqual(mime, "image/png")
        self.assertTrue(raw.startswith(b"\x89PNG\r\n\x1a\n"))

    def test_rotate_and_grid_prep(self):
        src = self.tmp / "rect.png"
        Image.new("RGB", (160, 80), (240, 240, 240)).save(src)
        variants = images.variant_list("full", rotate=90, grid=10, name="rg")
        results = images.prepare(src, self.tmp / "out", variants)
        self.assertEqual(results[0]["width"], 80)
        self.assertEqual(results[0]["height"], 160)
        self.assertEqual(results[0]["source_size"], [80, 160])
        self.assertEqual(results[0]["transform"]["rotate"], 90)
        self.assertEqual(results[0]["transform"]["grid"], 10)
        with Image.open(results[0]["path"]) as out:
            # Grid lines at 0.5*width (x=40) should alter the uniform background.
            self.assertNotEqual(out.getpixel((40, 80)), (240, 240, 240))

    def _pattern_image(self, width, height):
        img = Image.new("RGB", (width, height))
        px = img.load()
        for y in range(height):
            for x in range(width):
                px[x, y] = ((x * 7) % 256, (y * 11) % 256, ((x + y) * 5) % 256)
        return img

    def test_isolate_preserves_exact_interior_pixels_and_outward_frame(self):
        src = self.tmp / "pattern.png"
        original = self._pattern_image(100, 80)
        original.save(src)
        box = "0.2,0.25,0.7,0.75"
        pad = 28
        variants = images.variant_list("provider", box=box, isolate=True, pad=pad)
        results = images.prepare(src, self.tmp / "iso_out", variants)
        self.assertEqual(len(results), 1)
        entry = results[0]
        self.assertEqual(entry["format"], "png")
        self.assertEqual(entry["pad"], pad)
        self.assertEqual(entry["box_pixels"], [20, 20, 70, 60])
        self.assertEqual(entry["width"], 50 + 2 * pad)
        self.assertEqual(entry["height"], 40 + 2 * pad)
        with Image.open(entry["path"]) as out:
            self.assertEqual(out.format, "PNG")
            # Every interior pixel must match the source pixel identically.
            for y in range(40):
                for x in range(50):
                    self.assertEqual(out.getpixel((pad + x, pad + y)), original.getpixel((20 + x, 20 + y)))
            # Frame sits strictly outside the interior pixels.
            self.assertEqual(out.getpixel((pad - 1, pad)), images.ISOLATE_FRAME_COLOR)
            self.assertEqual(out.getpixel((pad - 2, pad)), images.ISOLATE_FRAME_COLOR)
            self.assertEqual(out.getpixel((pad + 50, pad)), images.ISOLATE_FRAME_COLOR)
            self.assertEqual(out.getpixel((pad, pad - 1)), images.ISOLATE_FRAME_COLOR)
            self.assertEqual(out.getpixel((pad, pad + 40)), images.ISOLATE_FRAME_COLOR)
            # Outer padding outside the 2 px frame is neutral gray with no neighbor bleed.
            self.assertEqual(out.getpixel((pad - 3, pad)), images.ISOLATE_BG)
            self.assertEqual(out.getpixel((0, 0)), images.ISOLATE_BG)

    def test_isolate_auto_format_writes_png_even_for_jpeg_source(self):
        src = self.tmp / "scan.jpg"
        Image.new("RGB", (80, 60), (210, 200, 180)).save(src, "JPEG", quality=95)
        variants = images.variant_list("provider", box="0.1,0.1,0.9,0.9", isolate=True, pad=16)
        results = images.prepare(src, self.tmp / "iso_jpg", variants)
        self.assertTrue(results[0]["path"].endswith(".png"))
        with Image.open(results[0]["path"]) as out:
            self.assertEqual(out.format, "PNG")

    def test_isolate_page_edge_box_and_rotation(self):
        src = self.tmp / "edge.png"
        original = self._pattern_image(60, 40)
        original.save(src)
        rotated = original.transpose(Image.Transpose.ROTATE_270)
        variants = images.variant_list("provider", box="0.0,0.0,0.5,1.0", rotate=90, isolate=True, pad=10)
        results = images.prepare(src, self.tmp / "edge_out", variants)
        entry = results[0]
        self.assertEqual(entry["source_size"], [40, 60])
        self.assertEqual(entry["box_pixels"], [0, 0, 20, 60])
        self.assertEqual(entry["width"], 40)
        self.assertEqual(entry["height"], 80)
        with Image.open(entry["path"]) as out:
            self.assertEqual(out.getpixel((10, 10)), rotated.getpixel((0, 0)))
            self.assertEqual(out.getpixel((29, 69)), rotated.getpixel((19, 59)))
            self.assertEqual(out.getpixel((9, 10)), images.ISOLATE_FRAME_COLOR)
            self.assertEqual(out.getpixel((7, 10)), images.ISOLATE_BG)

    def test_draw_box_overlay_and_preset_verify_share_one_rounding_rule(self):
        src = self.tmp / "doc.jpg"
        Image.new("RGB", (300, 200), (245, 245, 245)).save(src, "JPEG", quality=95)
        box = "0.13,0.27,0.77,0.83"
        variants = images.variant_list("verify", box=box, name="row1", pad=20)
        out_dir = self.tmp / "verify_out"
        manifest = self.tmp / "verify.json"
        results = images.prepare(src, out_dir, variants, manifest=manifest)
        self.assertEqual([r["variant"] for r in results], ["row1_overlay", "row1_isolated"])
        overlay, isolated = results
        self.assertEqual(overlay["format"], "jpg")
        self.assertEqual(isolated["format"], "png")
        self.assertEqual(overlay["draw_boxes"][0]["box_pixels"], isolated["box_pixels"])
        self.assertEqual(isolated["box_pixels"], [int(0.13 * 300), int(0.27 * 200), int(0.77 * 300), int(0.83 * 200)])
        self.assertEqual(isolated["pad"], 20)
        written = json.loads(manifest.read_text(encoding="utf-8"))
        self.assertEqual(len(written["variants"]), 2)
        # Re-running to the same directory must refuse to overwrite.
        with self.assertRaises(ValueError):
            images.prepare(src, out_dir, variants)
        # Multiple labeled draw-boxes on one view keep distinct colors and record exact pixel bounds.
        multi = images.variant_list(
            "provider",
            grid=10,
            draw_boxes=["0.1,0.1,0.4,0.4:model_a", "0.5,0.5,1.0,1.0:model_b"],
        )
        mres = images.prepare(src, self.tmp / "multi_out", multi)
        self.assertEqual(len(mres[0]["draw_boxes"]), 2)
        self.assertEqual(mres[0]["draw_boxes"][0]["label"], "model_a")
        self.assertEqual(mres[0]["draw_boxes"][1]["box_pixels"], [150, 100, 300, 200])

    def test_grid_labels_all_four_edges(self):
        src = self.tmp / "wide.png"
        Image.new("RGB", (400, 300), (240, 240, 240)).save(src)
        variants = images.variant_list("provider", grid=4, name="g4")
        results = images.prepare(src, self.tmp / "grid4", variants)
        with Image.open(results[0]["path"]) as out:
            # Near top, bottom, left and right edges around the 0.5 grid line should contain label backdrop/ink.
            top_patch = out.crop((201, 2, 232, 22)).getcolors()
            bottom_patch = out.crop((201, 275, 232, 298)).getcolors()
            left_patch = out.crop((2, 151, 32, 174)).getcolors()
            right_patch = out.crop((368, 151, 398, 174)).getcolors()
            for patch in (top_patch, bottom_patch, left_patch, right_patch):
                colors = {rgb for _, rgb in patch}
                self.assertTrue(any(max(rgb) < 100 for rgb in colors))

    def test_prep_guards_against_filename_out_and_invalid_combos(self):
        src = self.tmp / "sample.png"
        Image.new("RGB", (40, 40), (100, 100, 100)).save(src)
        with self.assertRaises(ValueError) as ctx:
            images.prepare(src, self.tmp / "output.jpg", images.variant_list("provider"))
        self.assertIn("directory", str(ctx.exception))
        with self.assertRaises(ValueError):
            images.variant_list("provider", isolate=True)
        with self.assertRaises(ValueError):
            images.variant_list("provider", box="0.1,0.1,0.5,0.5", draw_boxes=["0.1,0.1,0.5,0.5"])
        with self.assertRaises(ValueError):
            images.variant_list("verify")

    def test_isolate_and_verify_reject_pixel_altering_flags(self):
        src = self.tmp / "native.png"
        Image.new("RGB", (200, 120), (200, 200, 200)).save(src)
        box = "0.1,0.1,0.6,0.8"
        for kwargs in (
            {"grid": 10},
            {"long_edge": 50},
            {"scale": 2.0},
            {"contrast": 1.2},
            {"sharpen": 2.0},
        ):
            with self.assertRaises(ValueError):
                images.variant_list("provider", box=box, isolate=True, **kwargs)
        for kwargs in (
            {"isolate": True},
            {"scale": 2.0},
            {"contrast": 1.2},
            {"sharpen": 2.0},
        ):
            with self.assertRaises(ValueError):
                images.variant_list("verify", box=box, **kwargs)
        variants = images.variant_list("verify", box=box, name="v", grid=5, long_edge=160)
        self.assertEqual([v.name for v in variants], ["v_overlay", "v_isolated"])
        self.assertEqual((variants[0].grid, variants[0].long_edge), (5, 160))
        self.assertEqual((variants[1].grid, variants[1].long_edge), (0, 0))
        out = self.tmp / "native_out"
        with self.assertRaises(ValueError):
            images.prepare(src, out, variants, max_long_edge=50)
        self.assertFalse(out.exists())
        forged = [images.Variant("forged", box=(0.1, 0.1, 0.6, 0.8), isolate=True, grid=4)]
        with self.assertRaises(ValueError):
            images.prepare(src, self.tmp / "forged_out", forged)
        self.assertFalse((self.tmp / "forged_out").exists())


class ClientCache(unittest.TestCase):
    def test_endpoints_cache_refreshes_when_new_slug_missing(self):
        tmp = Path(tempfile.mkdtemp(prefix="vision_test_"))
        cfg = config.Config(api_key="test", state_dir=tmp)
        ledger.write_json(tmp / "endpoints.json", {"fetched_at": 10**12, "by_model": {"openai/gpt-6.1-terra": {}}})
        fetched = []

        def fake_request(url, key="", **kwargs):
            fetched.append(url)
            return {"data": {"architecture": {"input_modalities": ["image", "text"]}, "endpoints": []}}

        with mock.patch.object(client, "request_json", side_effect=fake_request):
            by_model, failures = client.endpoints(cfg)
        self.assertEqual(len(fetched), len(config.ALLOWED))
        self.assertEqual(failures, [])
        self.assertEqual(set(by_model), set(config.BY_SLUG))


class ThreadSnapshots(unittest.TestCase):
    def test_snapshots_are_sent_verbatim(self):
        tmp = Path(tempfile.mkdtemp(prefix="vision_test_"))
        cfg = config.Config(api_key="test", state_dir=tmp)
        photo = tmp / "photo.jpg"
        Image.new("RGB", (64, 48), (200, 40, 40)).save(photo, "JPEG", quality=95)
        first = runs.snapshot_turn_images(cfg, "t", 1, [photo])
        first_path = runs.resolve_saved_path(first[0], cfg)
        first_bytes = first_path.read_bytes()
        self.assertEqual(images.upload_bytes(str(first_path))[1], first_bytes)
        # A later turn that reuses the snapshot must not add another JPEG generation.
        second = runs.snapshot_turn_images(cfg, "t", 2, [str(first_path)])
        self.assertEqual(runs.resolve_saved_path(second[0], cfg).read_bytes(), first_bytes)

    def test_plain_jpeg_is_renormalized(self):
        tmp = Path(tempfile.mkdtemp(prefix="vision_test_"))
        photo = tmp / "photo.jpg"
        Image.new("RGB", (64, 48), (200, 40, 40)).save(photo, "JPEG", quality=100)
        self.assertNotEqual(images.upload_bytes(photo)[1], photo.read_bytes())


class Completion(unittest.TestCase):
    def cfg(self):
        return config.Config(api_key="test", state_dir=Path(tempfile.mkdtemp(prefix="vision_test_")))

    def image(self, cfg):
        path = cfg.state_dir / "card.png"
        Image.new("RGB", (32, 24), (5, 5, 5)).save(path)
        return str(path)

    def body(self, content, finish):
        return {
            "id": "gen-test",
            "model": "google/gemini-4-neon",
            "provider": "Google AI Studio",
            "choices": [{"message": {"content": content}, "finish_reason": finish}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 4, "cost": 0.0002},
        }

    def call(self, cfg, body, request):
        with mock.patch.object(vision.client, "chat", return_value=body):
            return vision.do_call(cfg, request, quiet=True)

    def request(self, cfg, json_mode=False, thread=None):
        return vision.Request(
            model="google/gemini-4-neon",
            prompt="What number?",
            image_paths=[self.image(cfg)],
            effort="low",
            max_tokens=500,
            tag="unit",
            json_mode=json_mode,
            thread=thread,
        )

    def test_missing_finish_reason_with_an_answer_succeeds(self):
        cfg = self.cfg()
        result = self.call(cfg, self.body("42", None), self.request(cfg))
        self.assertTrue(result["meta"]["success"])
        self.assertFalse(result["skipped"])

    def test_length_finish_fails_even_with_content(self):
        cfg = self.cfg()
        with self.assertRaises(ValueError):
            self.call(cfg, self.body("42", "length"), self.request(cfg))

    def test_structured_answer_needs_parseable_json(self):
        cfg = self.cfg()
        with self.assertRaises(ValueError):
            self.call(cfg, self.body("not json", "stop"), self.request(cfg, json_mode=True))
        cfg = self.cfg()
        result = self.call(cfg, self.body('Sure:\n{"n": 42}', "stop"), self.request(cfg, json_mode=True))
        self.assertEqual(result["parsed"], {"n": 42})

    def test_in_body_api_error_surfaces_in_failure(self):
        cfg = self.cfg()
        body = {"error": {"message": "provider throttled", "code": 503}, "usage": {"cost": 0.0}}
        with self.assertRaises(ValueError) as ctx:
            self.call(cfg, body, self.request(cfg))
        self.assertIn("provider throttled", str(ctx.exception))

    def test_thread_snapshot_survives_source_deletion_during_call(self):
        cfg = self.cfg()
        img_path = Path(self.image(cfg))
        _, expected_bytes = images.upload_bytes(img_path)
        args = argparse.Namespace(
            model="google/gemini-4-neon",
            prompt="What number?",
            prompt_file=None,
            system=None,
            image=[str(img_path)],
            effort="low",
            max_tokens=500,
            temperature=0.0,
            json=False,
            schema=None,
            tag="unit",
            thread="race",
            continue_last=False,
            reset_thread=False,
            resume=False,
            redo=False,
            out=None,
            quiet=True,
        )

        def chat_and_delete(cfg_arg, payload):
            img_path.unlink()
            return self.body("42", "stop")

        with mock.patch.object(vision.client, "chat", side_effect=chat_and_delete):
            vision.cmd_ask(cfg, args)
        thread = runs.load_thread(cfg, "race")
        snap = runs.resolve_saved_path(thread["turns"][0]["snapshot_images"][0], cfg)
        self.assertEqual(snap.read_bytes(), expected_bytes)


class ProbeAndLedger(unittest.TestCase):
    def test_probe_exits_nonzero_on_failure(self):
        cfg = config.Config(api_key="test", state_dir=Path(tempfile.mkdtemp(prefix="vision_test_")))
        args = argparse.Namespace(models="openai/gpt-6.1-terra", effort="low", max_tokens=200, workers=1, json=False)
        with mock.patch.object(vision, "do_call", side_effect=ValueError("bad pin")):
            with self.assertRaises(ValueError) as ctx:
                vision.cmd_probe(cfg, args)
        self.assertIn("1 of 1 probe calls failed", str(ctx.exception))

    def test_pending_ignores_vanished_file(self):
        cfg = config.Config(api_key="test", state_dir=Path(tempfile.mkdtemp(prefix="vision_test_")))
        p1 = ledger.pending_path(cfg, "req-1")
        p2 = ledger.pending_path(cfg, "req-2")
        ledger.write_json(p1, {"id": "req-1"})
        ledger.write_json(p2, {"id": "req-2"})
        real_read_text = Path.read_text

        def flaky_read(self_path, *args, **kwargs):
            if self_path.name == "req-1.json":
                raise FileNotFoundError(self_path)
            return real_read_text(self_path, *args, **kwargs)

        with mock.patch.object(Path, "read_text", flaky_read):
            items = ledger.pending(cfg)
        self.assertEqual(items, [{"id": "req-2"}])

    def test_cost_warning_reports_pending_count_and_ids(self):
        cfg = config.Config(api_key="test", state_dir=Path(tempfile.mkdtemp(prefix="vision_test_")))
        ledger.write_json(ledger.pending_path(cfg, "req-pending-1"), {"request_id": "req-pending-1"})
        buf = io.StringIO()
        with mock.patch.object(sys, "stdout", buf):
            vision.cmd_cost(cfg, argparse.Namespace(json=False))
        out = buf.getvalue()
        self.assertIn("(1 pending request(s), 0 unknown cost(s)): req-pending-1", out)
        self.assertNotIn("{'request_id'", out)


class BatchAccounting(unittest.TestCase):
    def _cfg(self):
        return config.Config(api_key="test", state_dir=Path(tempfile.mkdtemp(prefix="vision_test_")))

    def _image(self, folder, name="card.png"):
        path = Path(folder) / name
        Image.new("RGB", (32, 24), (10, 20, 30)).save(path)
        return path

    def _body(self, content, finish="stop", cost=0.0005):
        usage = {"prompt_tokens": 12, "completion_tokens": 4}
        if cost is not None:
            usage["cost"] = cost
        return {
            "id": "gen-test",
            "model": "google/gemini-4-neon",
            "provider": "Google AI Studio",
            "choices": [{"message": {"content": content}, "finish_reason": finish}],
            "usage": usage,
        }

    def test_resumed_rows_are_not_reported_as_new_calls(self):
        rows = [
            {"tag": "a", "cost": 0.01, "skipped": False},
            {"tag": "b", "cost": 0.02, "skipped": True},
            {"tag": "c", "error": "boom", "cost": None, "skipped": False},
        ]
        summary = vision.batch_summary(rows, 4)
        self.assertEqual(summary["completed"], 2)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["resumed"], 1)
        self.assertEqual(summary["new_calls"], 1)
        self.assertAlmostEqual(summary["new_cost"], 0.01)
        self.assertAlmostEqual(vision.budget_spent(rows), 0.01)

    def test_billed_truncation_counts_toward_budget_and_stops_batch(self):
        cfg = self._cfg()
        img = self._image(cfg.state_dir)
        tasks_path = cfg.state_dir / "tasks.json"
        out_path = cfg.state_dir / "results.json"
        tasks = [
            {"tag": "t1", "model": "google/gemini-4-neon", "images": [img.name], "prompt": "One", "effort": "low"},
            {"tag": "t2", "model": "google/gemini-4-neon", "images": [img.name], "prompt": "Two", "effort": "low"},
        ]
        tasks_path.write_text(json.dumps(tasks), encoding="utf-8")
        args = argparse.Namespace(
            tasks=str(tasks_path),
            out=str(out_path),
            limit=None,
            redo=False,
            quiet=True,
            json=False,
            effort="low",
            max_tokens=500,
            workers=1,
            max_spend=0.0004,
        )
        chat_mock = mock.Mock(return_value=self._body("partial", finish="length", cost=0.0005))
        with mock.patch.object(vision.client, "chat", chat_mock):
            with self.assertRaises(ValueError):
                vision.cmd_batch(cfg, args)
        # Task 1's billed truncation hit the cap so task 2 must never be sent.
        self.assertEqual(chat_mock.call_count, 1)
        rows = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertAlmostEqual(rows[0]["cost"], 0.0005)
        self.assertFalse(rows[0]["unknown_cost"])
        self.assertTrue(rows[1]["not_attempted"])
        self.assertAlmostEqual(vision.budget_spent(rows), 0.0005)
        summary = vision.batch_summary(rows, 2)
        self.assertEqual(summary["completed"], 0)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["not_attempted"], 1)
        self.assertEqual(summary["new_calls"], 1)
        self.assertAlmostEqual(summary["new_cost"], 0.0005)
        self.assertAlmostEqual(ledger.totals(cfg)["cost_total"], 0.0005)

    def test_mixed_batch_accounting_cached_rejection_unknown_and_billed_failure(self):
        cfg = self._cfg()
        img = self._image(cfg.state_dir)
        # Pre-seed one identical successful call so row 1 resumes from cache.
        req_cached = vision.Request(
            model="google/gemini-4-neon",
            prompt="Cached",
            image_paths=[str(img)],
            effort="low",
            max_tokens=500,
            tag="cached",
        )
        with mock.patch.object(vision.client, "chat", return_value=self._body("ok", cost=0.01)):
            vision.do_call(cfg, req_cached, quiet=True)
        tasks_path = cfg.state_dir / "tasks.json"
        out_path = cfg.state_dir / "results.json"
        tasks = [
            {"tag": "cached", "model": "google/gemini-4-neon", "images": [img.name], "prompt": "Cached", "effort": "low", "max_tokens": 500},
            {"tag": "rejected", "model": "google/gemini-4-neon", "images": [img.name], "prompt": "Bad", "effort": "low", "max_tokens": 500},
            {"tag": "unknown", "model": "google/gemini-4-neon", "images": [img.name], "prompt": "Timeout", "effort": "low", "max_tokens": 500},
            {"tag": "truncated", "model": "google/gemini-4-neon", "images": [img.name], "prompt": "Long", "effort": "low", "max_tokens": 500},
            {"tag": "stopped", "model": "google/gemini-4-neon", "images": [img.name], "prompt": "Later", "effort": "low", "max_tokens": 500},
        ]
        tasks_path.write_text(json.dumps(tasks), encoding="utf-8")
        args = argparse.Namespace(
            tasks=str(tasks_path),
            out=str(out_path),
            limit=None,
            redo=False,
            quiet=True,
            json=False,
            effort="low",
            max_tokens=500,
            workers=1,
            max_spend=0.001,
        )
        side_effects = [
            client.ApiError("bad request", status=400),
            client.ApiError("gateway timeout", status=504),
            self._body("cut", finish="length", cost=0.002),
        ]
        chat_mock = mock.Mock(side_effect=side_effects)
        with mock.patch.object(vision.client, "chat", chat_mock):
            with self.assertRaises(ValueError):
                vision.cmd_batch(cfg, args)
        self.assertEqual(chat_mock.call_count, 3)
        rows = json.loads(out_path.read_text(encoding="utf-8"))
        summary = vision.batch_summary(rows, 5)
        self.assertEqual(summary["completed"], 1)
        self.assertEqual(summary["resumed"], 1)
        self.assertEqual(summary["failed"], 3)
        self.assertEqual(summary["not_attempted"], 1)
        self.assertEqual(summary["unknown_costs"], 1)
        self.assertEqual(summary["new_calls"], 2)
        self.assertAlmostEqual(summary["new_cost"], 0.002)
        self.assertFalse(rows[1]["unknown_cost"])
        self.assertTrue(rows[2]["unknown_cost"])
        self.assertAlmostEqual(rows[3]["cost"], 0.002)
        self.assertTrue(rows[4]["not_attempted"])

    def test_batch_preflight_blocks_before_any_paid_call(self):
        cfg = self._cfg()
        img = self._image(cfg.state_dir)
        tasks_path = cfg.state_dir / "tasks.json"
        tasks = [
            {"tag": "ok", "model": "google/gemini-4-neon", "images": [img.name], "prompt": "One", "effort": "low"},
            {"tag": "missing", "model": "google/gemini-4-neon", "images": ["nope.png"], "prompt": "Two", "effort": "low"},
        ]
        tasks_path.write_text(json.dumps(tasks), encoding="utf-8")
        args = argparse.Namespace(
            tasks=str(tasks_path),
            out=None,
            limit=None,
            redo=False,
            quiet=True,
            json=False,
            effort="low",
            max_tokens=500,
            workers=1,
            max_spend=None,
        )
        chat_mock = mock.Mock()
        with mock.patch.object(vision.client, "chat", chat_mock):
            with self.assertRaises(ValueError) as ctx:
                vision.cmd_batch(cfg, args)
        self.assertIn("preflight", str(ctx.exception))
        self.assertEqual(chat_mock.call_count, 0)

    def test_batch_workers_runs_concurrently_and_preserves_order(self):
        cfg = self._cfg()
        img = self._image(cfg.state_dir)
        tasks_path = cfg.state_dir / "tasks.json"
        out_path = cfg.state_dir / "results.json"
        tasks = [{"tag": f"t{i}", "model": "google/gemini-4-neon", "images": [img.name], "prompt": f"Prompt {i}", "effort": "low"} for i in range(4)]
        tasks_path.write_text(json.dumps(tasks), encoding="utf-8")
        args = argparse.Namespace(
            tasks=str(tasks_path),
            out=str(out_path),
            limit=None,
            redo=False,
            quiet=True,
            json=False,
            effort="low",
            max_tokens=500,
            workers=2,
            max_spend=None,
        )

        def fake_chat(cfg_arg, payload):
            text = vision.prompt_text_of(payload)
            return self._body(f"ans:{text}", cost=0.001)

        with mock.patch.object(vision.client, "chat", side_effect=fake_chat):
            vision.cmd_batch(cfg, args)
        rows = json.loads(out_path.read_text(encoding="utf-8"))
        self.assertEqual([r["tag"] for r in rows], ["t0", "t1", "t2", "t3"])
        self.assertEqual([r["answer"] for r in rows], ["ans:Prompt 0", "ans:Prompt 1", "ans:Prompt 2", "ans:Prompt 3"])
        self.assertAlmostEqual(vision.budget_spent(rows), 0.004)

    def test_panel_billed_failure_trips_max_spend(self):
        cfg = self._cfg()
        img = self._image(cfg.state_dir)
        args = argparse.Namespace(
            models="google/gemini-4-neon,openai/gpt-6.1-terra",
            out_dir=str(cfg.state_dir / "panels"),
            prompt="Check",
            prompt_file=None,
            image=[str(img)],
            system=None,
            effort="low",
            max_tokens=500,
            workers=1,
            max_spend=0.0004,
            json=False,
            schema=None,
            tag="p1",
            quiet=True,
        )
        chat_mock = mock.Mock(return_value=self._body("cut", finish="length", cost=0.0005))
        with mock.patch.object(vision.client, "chat", chat_mock):
            with self.assertRaises(ValueError):
                vision.cmd_panel(cfg, args)
        self.assertEqual(chat_mock.call_count, 1)


if __name__ == "__main__":
    unittest.main()
