import json
import shutil
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from app.tiktok_media import LANDSCAPE, PORTRAIT, render_tiktok
from app.tools import run


@unittest.skipUnless(shutil.which("ffprobe"), "нужен ffprobe")
class TikTokMediaTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        try:
            from imageio_ffmpeg import get_ffmpeg_exe
        except ImportError:
            self.skipTest("нужен imageio-ffmpeg")
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)
        self.ffmpeg = get_ffmpeg_exe()

    async def source(self, size, audio=True):
        path = self.directory / "source.mp4"
        audio_input = ["-f", "lavfi", "-i", "sine=frequency=880:duration=3", "-c:a", "aac"] if audio else []
        code, _, err = await run(
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi",
            "-i", f"testsrc2=size={size}:rate=30:duration=3", *audio_input,
            "-c:v", "libx264", "-threads", "2", "-preset", "ultrafast", str(path),
        )
        self.assertEqual(code, 0, err)
        return path

    async def check_streams(self, output, size, aspect):
        code, stdout, err = await run("ffprobe", "-v", "error", "-show_streams", "-of", "json", str(output))
        self.assertEqual(code, 0, err)
        video, audio = json.loads(stdout)["streams"]
        self.assertEqual((video["width"], video["height"]), size)
        self.assertEqual(video["display_aspect_ratio"], aspect)
        self.assertEqual(video["codec_name"], "h264")
        self.assertEqual(audio["codec_name"], "aac")
        self.assertNotIn("rotate", video.get("tags", {}))
        self.assertFalse(any("rotation" in data for data in video.get("side_data_list", [])))

    async def test_preserves_720p_landscape_and_crops_portrait(self):
        source = await self.source("1280x720")
        for layout, size, aspect in ((LANDSCAPE, (1280, 720), "16:9"), (PORTRAIT, (396, 704), "9:16")):
            with self.subTest(layout=layout):
                output = self.directory / f"{layout}.mp4"
                await render_tiktok(source, output, layout)
                await self.check_streams(output, size, aspect)

    async def test_caps_landscape_to_1080p_and_removes_rotation_with_silent_aac(self):
        source = await self.source("2304x1296", audio=False)
        rotated = self.directory / "tagged.mp4"
        code, _, err = await run(
            self.ffmpeg, "-hide_banner", "-loglevel", "error", "-display_rotation:v:0", "90",
            "-i", str(source), "-c", "copy", str(rotated),
        )
        self.assertEqual(code, 0, err)
        output = self.directory / "landscape.mp4"
        await render_tiktok(rotated, output, LANDSCAPE)
        await self.check_streams(output, (1920, 1080), "16:9")
