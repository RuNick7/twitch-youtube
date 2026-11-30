import asyncio
import unittest

from app.ai import claude, titles
from app.ai.timeline import Moment


class ProfanityTest(unittest.TestCase):
    def test_finds_profanity(self):
        for text in ("Блять, ну и стрим", "ебанутая сборка", "Ёбаный майнкрафт", "это пиздец", "какая сука", "полный хуйня", "вот это хуя себе"):
            self.assertTrue(titles.has_profanity(text), text)

    def test_ordinary_words_pass(self):
        for text in ("употребляя кофе", "Хлеб и зрелища", "потребление ресурсов", "себя не жалеем", "лебедь на пруду",
                     "хуже некуда", "хутор в Minecraft", "сукно и шерсть", "жар и небо", "Строим базу и обсуждаем планы"):
            self.assertFalse(titles.has_profanity(text), text)


class KindTest(unittest.TestCase):
    def test_talk_categories_and_games(self):
        self.assertTrue(titles.is_talk(" just  chatting "))
        self.assertTrue(titles.is_talk("IRL"))
        self.assertFalse(titles.is_talk("Minecraft"))


class PickPartsTest(unittest.TestCase):
    def test_talk_keeps_up_to_three_clean_topics(self):
        raw = [" Почему сорвался отпуск. ", "ссора, соседи и ремонт", "ссора соседи и ремонт", "Новый  кот", "лишняя тема"]
        self.assertEqual(titles.pick_parts(raw, "Just Chatting"),
                         ["Почему сорвался отпуск", "ссора соседи и ремонт", "Новый кот"])

    def test_talk_drops_long_profane_empty_and_the_category(self):
        raw = ["", None, 7, "Just Chatting", "заквиель", "а" * 46, "Блять, опять лаги", "годная тема"]
        self.assertEqual(titles.pick_parts(raw, "Just Chatting", "Заквиель"), ["годная тема"])
        self.assertEqual(titles.pick_parts(None, "Just Chatting"), [])

    def test_topics_sent_as_one_line_are_split(self):
        raw = ["Взлом умных колонок, реклама в Android, захват территорий на карте"]
        self.assertEqual(titles.pick_parts(raw, "Just Chatting"),
                         ["Взлом умных колонок", "реклама в Android", "захват территорий на карте"])
        self.assertEqual(titles.pick_parts(raw, "Minecraft"), raw)

    def test_game_takes_one_headline_and_keeps_its_punctuation(self):
        raw = ["Босс | разнёс отряд, пока мы смеялись!", "вторая"]
        self.assertEqual(titles.pick_parts(raw, "Minecraft"), ["Босс разнёс отряд, пока мы смеялись!"])
        self.assertEqual(titles.pick_parts(["Ну и пиздец", "Урожай сгорел?"], "Minecraft"), ["Урожай сгорел?"])
        long = "Очень " * 20
        self.assertEqual(titles.pick_parts([long], "Minecraft"), [long.strip()])  # обрежется в названии

    def test_separators_and_brackets_cannot_break_the_title(self):
        [part] = titles.pick_parts(["Бой | <b>босс</b>"], "Minecraft")
        for symbol in "|<>":
            self.assertNotIn(symbol, part)


class ComposeTest(unittest.TestCase):
    def test_talk_topics_are_joined_with_commas(self):
        self.assertEqual(
            titles.compose(["почему сорвался отпуск", "ссора с соседями"], "Стрим", "Just Chatting", "Заквиель"),
            "Почему сорвался отпуск, ссора с соседями | Just Chatting | Заквиель")

    def test_talk_topic_that_does_not_fit_is_skipped_whole(self):
        raw = ["почему сорвался долгожданный отпуск", "ссора с соседями из-за ремонта", "кот"]
        head = titles.compose(raw, "Стрим", "Just Chatting", "Заквиель").split(" | ")[0]
        self.assertEqual(head, "Почему сорвался долгожданный отпуск, ссора с соседями из-за ремонта")
        head = titles.compose([raw[0], "ссора с соседями из-за большого ремонта", "кот"], "Стрим", "Just Chatting",
                              "Заквиель").split(" | ")[0]
        self.assertEqual(head, "Почему сорвался долгожданный отпуск, кот")

    def test_game_headline_with_part_number(self):
        self.assertEqual(titles.compose(["весь урожай сгорел!"], "Стрим", "Dota 2", "Заквиель", 12),
                         "Весь урожай сгорел! | Dota 2 #12 | Заквиель")

    def test_long_game_headline_is_cut_by_words(self):
        title = titles.compose(["Этот босс разнёс весь наш отряд за считаные секунды и даже не заметил сопротивления"],
                               "Стрим", "Minecraft", "Заквиель")
        head = title.split(" | ")[0]
        self.assertLessEqual(len(head), titles.HEADLINE_MAX_CHARS)
        self.assertTrue(head.startswith("Этот босс разнёс весь наш отряд за считаные секунды"))
        self.assertFalse(head.endswith((" и", " ")))

    def test_long_category_and_part_leave_less_room(self):
        title = titles.compose(["Этот босс разнёс весь наш отряд за секунды"], "Стрим", "К" * 60, "Заквиель", 105)
        self.assertLessEqual(len(title), 100)
        self.assertTrue(title.endswith(f"| {'К' * 60} #105 | Заквиель"))
        self.assertEqual(titles.room_for_headline("К" * 60, "Заквиель", 105), 100 - 60 - 5 - 3 - 8 - 3)
        self.assertEqual(titles.room_for_headline("Minecraft", "Заквиель"), titles.HEADLINE_MAX_CHARS)

    def test_stream_title_when_the_model_gave_nothing(self):
        self.assertEqual(titles.compose([], "Большой  стрим", "Minecraft", "Заквиель"), "Большой стрим | Minecraft | Заквиель")
        self.assertEqual(titles.compose(["Minecraft"], "Большой стрим", "Minecraft", "Заквиель"),
                         "Большой стрим | Minecraft | Заквиель")
        self.assertEqual(titles.compose([], "", "", "Заквиель"), "Стрим | Заквиель")
        title = titles.compose([], "очень длинное название " * 20, "The Witcher 3: Wild Hunt", "Заквиель")
        self.assertLessEqual(len(title), 100)
        self.assertTrue(title.endswith(" | The Witcher 3: Wild Hunt | Заквиель"), title)

    def test_huge_category_leaves_no_room_for_a_headline(self):
        title = titles.compose(["замок"], "Стрим", "К" * 95, "Заквиель")
        self.assertEqual((len(title), title[:3]), (100, "ККК"))

    def test_cut_never_splits_a_word_or_leaves_a_dangling_preposition(self):
        self.assertEqual(titles.cut_words("Сюжетные миссии GTA V: перестрелка, похищение и разборки с бандой", 60),
                         "Сюжетные миссии GTA V: перестрелка, похищение и разборки")
        self.assertEqual(titles.cut_words("а" * 80, 60), "а" * 60)  # одно длинное слово режется как есть


class PromptTest(unittest.TestCase):
    def test_talk_asks_for_two_or_three_telling_topics(self):
        self.assertIn("2–3 самые интересные", titles.TALK_SYSTEM)
        self.assertIn("не одно слово", titles.TALK_SYSTEM)
        self.assertIn("только то, что действительно было", titles.TALK_SYSTEM)

    def test_game_asks_for_one_catchy_but_honest_headline(self):
        self.assertIn("одно главное событие", titles.GAME_SYSTEM)
        self.assertIn("кликбейт, который не обманывает", titles.GAME_SYSTEM)
        self.assertIn("Не добавляй ошибок, потерь, побед и исходов, которых там нет", titles.GAME_SYSTEM)
        self.assertNotIn("урожай", titles.GAME_SYSTEM)  # слова из примеров модель переносит в названия
        self.assertIn("без капса", titles.GAME_SYSTEM)
        self.assertIn("без слова «стример»", titles.GAME_SYSTEM)

    def test_longest_moments_in_time_order_with_the_room(self):
        moments = [Moment(i * 600, i * 600 + 400 + i, "talk", f"тема {i}", "high") for i in range(titles.MAX_MOMENTS + 20)]
        prompt = titles.build_user_prompt("Just Chatting", moments, 64)
        lines = [line for line in prompt.splitlines() if " talk: тема " in line]
        self.assertEqual(len(lines), titles.MAX_MOMENTS)
        self.assertNotIn("тема 0\n", prompt + "\n")
        numbers = [int(line.rsplit("тема ", 1)[1]) for line in lines]
        self.assertEqual(numbers, sorted(numbers))
        self.assertIn("не длиннее 64 символов", prompt)


class SuggestTest(unittest.TestCase):
    def run_suggest(self, category, moments, part=None):
        calls = []

        async def ask(**kw):
            calls.append(kw)
            return {"parts": ["замок"]}, claude.Usage(1, 500, 50, 0.0001)

        result = asyncio.run(titles.suggest(ask, category=category, name="Заквиель", moments=moments, part=part))
        return result, calls

    def test_prompt_depends_on_the_category(self):
        moments = [Moment(0, 600, "game", "строят замок", "high")]
        (parts, usage), calls = self.run_suggest("Minecraft", moments, part=7)
        self.assertEqual((parts, usage.requests, calls[0]["system"], calls[0]["effort"]), (["замок"], 1, titles.GAME_SYSTEM, "medium"))
        self.assertEqual((calls[0]["schema"], calls[0]["max_tokens"]), (titles.SCHEMA, titles.MAX_TOKENS))
        _, calls = self.run_suggest("Just Chatting", moments)
        self.assertEqual([c["system"] for c in calls], [titles.TALK_SYSTEM] * 2)  # одна тема — мало

    def test_one_talk_topic_is_asked_again_and_the_fuller_answer_wins(self):
        moments = [Moment(0, 600, "talk", "болтают", "high")]

        def run(category, *answers):
            queue = [{"parts": parts} for parts in answers]

            async def ask(**kw):
                return queue.pop(0), claude.Usage(1, 500, 50, 0.0001)

            parts, usage = asyncio.run(titles.suggest(ask, category=category, name="Заквиель", moments=moments))
            return parts, usage.requests

        self.assertEqual(run("Just Chatting", ["одна"], ["первая", "вторая"]), (["первая", "вторая"], 2))
        self.assertEqual(run("Just Chatting", ["одна"], []), (["одна"], 2))
        self.assertEqual(run("Just Chatting", ["первая", "вторая"]), (["первая", "вторая"], 1))
        self.assertEqual(run("Minecraft", ["замок"]), (["замок"], 1))
        self.assertEqual(run("Minecraft", [], ["замок"]), (["замок"], 2))

    def test_no_moments_no_request(self):
        (parts, usage), calls = self.run_suggest("Minecraft", [])
        self.assertEqual((parts, usage.requests, calls), ([], 0, []))


if __name__ == "__main__":
    unittest.main()
