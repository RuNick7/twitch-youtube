"""Превью: надпись и сцена от модели, подсказка для фона и запрос картинки в OpenRouter."""
import asyncio
import base64
import json
import unittest
from unittest import mock

try:
    import httpx

    from app.ai import claude, images, thumbnail
    from app.ai.timeline import Moment
except ImportError:  # без зависимостей из requirements.txt: эти тесты идут в тестовом образе
    raise unittest.SkipTest("нужен httpx")

GOOD = {"caption": "пропали сундуки", "emotion": "upset", "scene": "An empty cleared spot where a base stood."}
MOMENTS = [Moment(0, 60, "game", "откат мира и пропажа сундуков", "high"), Moment(60, 600, "game", "стройка базы", "high")]


class SpecTest(unittest.TestCase):
    def test_good_answer(self):
        spec = thumbnail.parse(GOOD)
        self.assertEqual((spec.caption, spec.emotion, spec.scene),
                         ("ПРОПАЛИ СУНДУКИ", "upset", "An empty cleared spot where a base stood."))
        self.assertEqual(thumbnail.load(thumbnail.dump(spec)), spec)

    def test_quotes_and_unknown_emotion(self):
        spec = thumbnail.parse({**GOOD, "caption": "«Взлом колонок».", "emotion": "dance"})
        self.assertEqual((spec.caption, spec.emotion), ("ВЗЛОМ КОЛОНОК", "smile"))

    def test_unusable_answers(self):
        for change in ({"caption": ""}, {"caption": "раз два три четыре пять"}, {"caption": "а" * 25},
                       {"caption": "полный пиздец"}, {"caption": 'бой с "боссом" тут'}, {"scene": "  "}):
            self.assertIsNone(thumbnail.parse({**GOOD, **change}), change)
        for broken in (None, [], "x", {}):
            self.assertIsNone(thumbnail.parse(broken))
        for text in (None, "", "не json", "[1]"):
            self.assertIsNone(thumbnail.load(text))

    def test_request_describes_the_video(self):
        talk = thumbnail.build_user_prompt("Just Chatting", "Взлом колонок", MOMENTS)
        game = thumbnail.build_user_prompt("Minecraft", "Откат мира", MOMENTS)
        self.assertIn("разговорный ролик", talk)
        self.assertIn("игровой ролик", game)
        for words in ("Название ролика: Откат мира", "откат мира и пропажа сундуков", "стройка базы"):
            self.assertIn(words, game)

    def test_second_try_after_a_bad_answer_then_gives_up(self):
        answers = [{**GOOD, "caption": ""}, GOOD]

        async def ask(**request):
            self.assertEqual(request["schema"], thumbnail.SCHEMA)
            return answers.pop(0), claude.Usage(1, 10, 5, 0.001)

        spec, usage = asyncio.run(thumbnail.suggest(ask, category="Minecraft", title="т", moments=MOMENTS))
        self.assertEqual((spec.caption, usage.requests), ("ПРОПАЛИ СУНДУКИ", 2))
        answers[:] = [{}, {}, GOOD]
        spec, usage = asyncio.run(thumbnail.suggest(ask, category="Minecraft", title="т", moments=MOMENTS))
        self.assertEqual((spec, usage.requests, len(answers)), (None, 2, 1))
        spec, usage = asyncio.run(thumbnail.suggest(ask, category="Minecraft", title="т", moments=[]))
        self.assertEqual((spec, usage.requests), (None, 0))

    def test_background_prompts(self):
        spec = thumbnail.parse(GOOD)
        talk = thumbnail.background_prompt("Just Chatting", spec)
        game = thumbnail.background_prompt('Crystal of "Atlan"', spec)
        for text in (talk, game):
            for words in ('"ПРОПАЛИ СУНДУКИ"', "Oswald", spec.scene, "right 45%", "No real people", "No logos"):
                self.assertIn(words, text)
            self.assertNotIn("duration", text)  # с этим словом модель рисует значок длительности
        self.assertIn("No neon", talk)
        self.assertNotIn("Game name", talk)
        self.assertIn('Game name: write "CRYSTAL OF ATLAN"', game)


class ImagesTest(unittest.TestCase):
    OK = {"data": [{"b64_json": base64.b64encode(b"PICTURE").decode()}], "usage": {"cost": 0.047}}

    def setUp(self):
        sleep = mock.patch("app.ai.images.asyncio.sleep", new=mock.AsyncMock())
        self.sleep = sleep.start()
        self.addCleanup(sleep.stop)

    def generate(self, *responses):
        self.requests = []
        queue = list(responses)

        def handler(request):
            self.requests.append(request)
            response = queue.pop(0)
            if isinstance(response, Exception):
                raise response
            return response

        async def go():
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
                return await images.generate(http, "sk-or-secret", "подсказка")

        return asyncio.run(go())

    def test_request_and_price(self):
        self.assertEqual(self.generate(httpx.Response(200, json=self.OK)), (b"PICTURE", 0.047))
        [request] = self.requests
        self.assertEqual((str(request.url), request.headers["authorization"]), (images.URL, "Bearer sk-or-secret"))
        self.assertEqual(json.loads(request.read()),
                         {"model": images.MODEL, "prompt": "подсказка", "aspect_ratio": "16:9", "resolution": "1K"})

    def test_price_is_estimated_when_not_told(self):
        answer = {"data": self.OK["data"]}
        self.assertEqual(self.generate(httpx.Response(200, json=answer))[1], images.ESTIMATE_USD)

    def test_temporary_trouble_is_retried(self):
        busy = httpx.Response(402, json={"error": {"message": "in_flight_budget_exhausted"}},
                              headers={"Retry-After": "7"})
        result = self.generate(httpx.ConnectError("нет сети"), busy, httpx.Response(200, json=self.OK))
        self.assertEqual(result[0], b"PICTURE")
        self.assertEqual([call.args[0] for call in self.sleep.await_args_list], [images.RETRY_SEC, 7.0])

    def test_gives_up_after_a_few_attempts(self):
        with self.assertRaises(images.ImageError) as error:
            self.generate(*[httpx.Response(503, text="later")] * images.ATTEMPTS)
        self.assertEqual((error.exception.account, error.exception.later), (False, False))
        self.assertEqual(len(self.requests), images.ATTEMPTS)

    def test_busy_service_is_told_apart_from_a_failure(self):
        busy = {"error": {"message": "wait", "metadata": {"reason": "in_flight_budget_exhausted"}}}
        for status, body in ((402, busy), (429, {"error": {"message": "slow down"}})):
            with self.assertRaises(images.ImageError) as error:
                self.generate(*[httpx.Response(status, json=body)] * images.ATTEMPTS)
            self.assertEqual((error.exception.later, error.exception.account), (True, False), status)

    def test_account_and_rejection_are_not_retried(self):
        for status, account in ((401, True), (402, True), (400, False)):
            with self.assertRaises(images.ImageError) as error:
                self.generate(httpx.Response(status, json={"error": {"message": "нет"}}))
            self.assertEqual((error.exception.account, len(self.requests)), (account, 1), status)
            self.assertNotIn("sk-or-secret", str(error.exception))

    def test_answer_without_picture(self):
        for body in ({}, {"data": []}, {"data": [{"b64_json": "!!"}]}, {"data": [{"b64_json": ""}]}):
            with self.assertRaises(images.ImageError):
                self.generate(httpx.Response(200, json=body))


if __name__ == "__main__":
    unittest.main()
