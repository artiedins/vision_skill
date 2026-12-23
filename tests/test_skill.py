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


class BatchAccounting(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
