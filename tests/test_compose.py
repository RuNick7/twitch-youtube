"""Сборка превью: настоящий вырез стримера поверх фона."""
import io
import json
import tempfile
import unittest
from pathlib import Path

from app.ai import compose

try:
    from PIL import Image
except ImportError:  # без Pillow из requirements.txt эти тесты идут в тестовом образе
    raise unittest.SkipTest("нужен Pillow")

FACE = (200, 60, 200, 200)  # рамка лица внутри выреза
RED, GREY = (220, 30, 30, 255), (90, 90, 90)


def background(size=(1376, 768)) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", size, GREY).save(out, "JPEG", quality=95)
    return out.getvalue()


class Case(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.folder = Path(self.tmp.name)

    def cutout(self, name="smile", size=(600, 700), body=(100, 0, 500, 700)):
        picture = Image.new("RGBA", size, (0, 0, 0, 0))
        picture.paste(RED, body)
        picture.save(self.folder / f"{name}.png")
        return self.folder / f"{name}.png"


class FacesTest(Case):
    def test_only_complete_entries_are_used(self):
        self.cutout("smile")
        self.cutout("angry")
        boxes = {"smile": list(FACE), "laugh": list(FACE), "angry": [1, 2, 0, 4]}
        (self.folder / "faces.json").write_text(json.dumps(boxes))
        faces = compose.load_faces(self.folder)
        self.assertEqual(faces, {"smile": (self.folder / "smile.png", FACE)})

    def test_no_photos(self):
        self.assertEqual(compose.load_faces(self.folder), {})
        for text in ("не json", "[]", '{"smile": "x"}'):
            (self.folder / "faces.json").write_text(text)
            self.assertEqual(compose.load_faces(self.folder), {}, text)

    def test_missing_emotion_falls_back(self):
        faces = {"smile": 1, "serious": 2}
        self.assertEqual(compose.pick(faces, "serious"), "serious")
        self.assertEqual(compose.pick(faces, "angry"), "smile")
        self.assertEqual(compose.pick({"upset": 1, "serious": 2}, "angry"), "serious")


class PlaceTest(unittest.TestCase):
    def test_face_goes_to_the_right_and_body_reaches_the_bottom(self):
        scale, left, top = compose.place((1280, 720), (900, 900), (300, 150, 280, 280), upper=250)
        self.assertAlmostEqual(scale * 280, compose.FACE_WIDTH * 1280, delta=1)
        self.assertAlmostEqual(left + (300 + 140) * scale, compose.FACE_X * 1280, delta=2)
        self.assertGreaterEqual(top + round(900 * scale), 720)

    def test_wide_pose_stays_clear_of_the_caption(self):
        scale, left, _ = compose.place((1280, 720), (1334, 931), (579, 186, 260, 260), upper=300)
        self.assertGreaterEqual(left, compose.LEFT_MOST * 1280 - 1)
        self.assertGreaterEqual(left + 300 * scale, compose.CAPTION_EDGE * 1280 - 1)
        self.assertLess(scale * 260, compose.FACE_WIDTH * 1280)

    def test_raised_arms_are_kept_off_the_caption(self):
        scale, left, _ = compose.place((1280, 720), (950, 900), (330, 250, 250, 250), upper=0)
        self.assertGreaterEqual(left, compose.CAPTION_EDGE * 1280 - 1)

    def test_slightly_wide_pose_moves_the_face_only_as_much_as_needed(self):
        scale, left, _ = compose.place((1280, 720), (1000, 900), (277, 171, 229, 229), upper=250)
        self.assertAlmostEqual(scale * 229, compose.FACE_WIDTH * 1280, delta=1)
        center = left + (277 + 114.5) * scale
        self.assertTrue(compose.FACE_X * 1280 < center < compose.FACE_X_WIDE * 1280, center)


class ComposeTest(Case):
    def build(self, outline, source=None):
        face = self.cutout()
        data = compose.compose(source or background(), face, FACE, outline=outline)
        self.assertLessEqual(len(data), compose.MAX_BYTES)
        picture = Image.open(io.BytesIO(data))
        self.assertEqual((picture.format, picture.size), ("JPEG", (compose.WIDTH, compose.HEIGHT)))
        return picture.convert("RGB")

    def close(self, color, expected, delta=14):
        self.assertTrue(all(abs(a - b) <= delta for a, b in zip(color, expected[:3])), (color, expected))

    def test_photo_is_pasted_unchanged_and_the_left_side_stays(self):
        picture = self.build(outline=False)
        scale, left, top = compose.place((1280, 720), (600, 700), FACE, upper=100)
        center = (round(left + 300 * scale), round(top + 160 * scale))
        self.close(picture.getpixel(center), RED)
        self.close(picture.getpixel((100, 100)), GREY)
        self.close(picture.getpixel((300, 650)), GREY)

    def test_upper_edge_looks_only_above_the_chin(self):
        picture = Image.new("RGBA", (600, 700), (0, 0, 0, 0))
        picture.paste(RED, (150, 100, 500, 700))
        picture.paste(RED, (0, 500, 150, 700))  # локоть ниже подбородка
        self.assertEqual(compose.upper_edge(picture.getchannel("A"), FACE), 150)

    def test_shadow_for_talk_and_light_rim_for_games(self):
        scale, left, top = compose.place((1280, 720), (600, 700), FACE, upper=100)
        beside = (round(left + 100 * scale) - 3, 600)  # у левого края тела
        self.assertLess(sum(self.build(outline=False).getpixel(beside)), sum(GREY))
        self.assertGreater(sum(self.build(outline=True).getpixel(beside)), 600)

    def test_other_background_shapes_are_cropped_not_stretched(self):
        self.build(outline=False, source=background((1024, 1024)))

    def test_broken_pictures(self):
        face = self.cutout()
        with self.assertRaises(compose.ComposeError):
            compose.compose(b"not a picture", face, FACE, outline=False)
        with self.assertRaises(compose.ComposeError):
            compose.compose(background(), self.folder / "missing.png", FACE, outline=False)


if __name__ == "__main__":
    unittest.main()
