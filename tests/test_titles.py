import asyncio
import unittest

from app.ai import claude, titles
from app.ai.timeline import Moment, is_unclear
from app.ai.transcript import Phrase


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
    def test_one_headline_cleaned_and_capitalized(self):
        raw = [" почему сорвался отпуск: ссора, соседи и ремонт. ", "вторая"]
        self.assertEqual(titles.pick_parts(raw, "Just Chatting"), ["Почему сорвался отпуск: ссора, соседи и ремонт"])
        self.assertEqual(titles.pick_parts(["Босс | разнёс отряд!"], "Minecraft"), ["Босс разнёс отряд!"])

    def test_streamer_at_the_start_is_removed(self):
        self.assertEqual(titles.pick_parts(["Стример решил всё бросить"], "Just Chatting"), ["Решил всё бросить"])

    def test_unusable_headlines_are_skipped(self):
        raw = ["", None, 7, "Just Chatting", "заквиель", "Блять, опять лаги", "Неразборчивая речь", "Замок пал"]
        self.assertEqual(titles.pick_parts(raw, "Just Chatting", "Заквиель"), ["Замок пал"])
        self.assertEqual(titles.pick_parts(None, "Just Chatting"), [])

    def test_separators_and_brackets_cannot_break_the_title(self):
        [part] = titles.pick_parts(["Бой | <b>босс</b>"], "Minecraft")
        for symbol in "|<>":
            self.assertNotIn(symbol, part)


class ComposeTest(unittest.TestCase):
    def test_headline_with_part_number(self):
        self.assertEqual(titles.compose(["весь урожай сгорел!"], "Стрим", "Dota 2", "Заквиель", 12),
                         "Весь урожай сгорел! | Dota 2 #12 | Заквиель")

    def test_long_headline_is_cut_by_words(self):
        title = titles.compose(["Этот босс разнёс весь наш отряд за считаные секунды и даже не заметил сопротивления"],
                               "Стрим", "Just Chatting", "Заквиель")
        head = title.split(" | ")[0]
        self.assertLessEqual(len(title), 100)
        self.assertTrue(head.startswith("Этот босс разнёс весь наш отряд за считаные секунды"))
        self.assertFalse(head.endswith((" и", " ")))

    def test_a_finished_phrase_is_not_cut_while_the_title_fits(self):
        phrase = "Первый вечер на большой вилле у моря: долгая схватка с жуком в бассейне"
        self.assertGreater(len(phrase), titles.HEADLINE_MAX_CHARS)
        self.assertEqual(titles.compose([phrase], "Стрим", "IRL", "T2x2"), f"{phrase} | IRL | T2x2")

    def test_too_long_phrase_keeps_the_whole_first_half(self):
        phrase = "Слили костюм на большую премию: " + "бросить всё и уехать " * 4
        self.assertEqual(titles.compose([phrase.strip()], "Стрим", "Just Chatting", "Заквиель"),
                         "Слили костюм на большую премию | Just Chatting | Заквиель")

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


class ComplaintTest(unittest.TestCase):
    def test_good_headlines(self):
        for text in ("Первый вечер в Таиланде: война с жуком в бассейне",
                     "Слили костюм на премию: бросить всё и уехать?", "Берём банк с заложниками и уходим от погони",
                     "Что будет, если взорвать банк"):
            self.assertIsNone(titles.complaint(text, 70, "Заквиель"), text)

    def test_what_gets_asked_again(self):
        for text in ("", "а" * 71, "Стример решил уехать", "Планы на стрим и донаты", "Заквиель строит дом",
                     "Обсуждение боссов в игре", "Разговор о машинах", "жуки, вилла, аэропорт", "Ну и пиздец",
                     "СЛИЛИ КОСТЮМ НА ПРЕМИЮ", "Автор переехал на виллу", "Жук в бассейне: что дальше?",
                     "Захват банка: чем всё закончится?", "Слили костюм: что же будет?"):
            self.assertIsNotNone(titles.complaint(text, 70, "Заквиель"), text)

    def test_unreadable_speech_words(self):
        for text in ("Неразборчивая речь без смысла", "Бессвязные повторы, занятие не определить",
                     "Невнятный шум", "Расшифровка не распознана"):
            self.assertTrue(is_unclear(text), text)
        self.assertFalse(is_unclear("Жук в бассейне и разговор с чатом"))


class AnsweredHeadlineTest(unittest.TestCase):
    def answer(self, arrival="", incident="", scene="", decision="", common=()):
        data = {"events": [], "arrival": arrival, "incident": incident, "scene": scene, "decision": decision}
        return titles.answered_headline(data, frozenset(common))

    def test_arrival_leads_and_the_scene_follows(self):
        self.assertEqual(self.answer("Первый вечер в Таиланде", "Жук упал", "война с жуком в бассейне", "уехать ли домой"),
                         "Первый вечер в Таиланде: война с жуком в бассейне")

    def test_incident_leads_and_the_choice_follows_as_a_question(self):
        self.assertEqual(self.answer(incident="Слили костюм", scene="спор в чате", decision="Бросить всё и уехать"),
                         "Слили костюм: бросить всё и уехать?")
        self.assertEqual(self.answer(incident="Слили костюм", scene="спор в чате"), "Слили костюм: спор в чате")

    def test_capital_after_the_colon_only_for_names(self):
        self.assertEqual(self.answer(incident="Сорвали отпуск", scene="Паника в порту", common={"паника"}),
                         "Сорвали отпуск: паника в порту")
        self.assertEqual(self.answer(incident="Сорвали отпуск", scene="Таиланд отменяется", common={"паника"}),
                         "Сорвали отпуск: Таиланд отменяется")
        self.assertEqual(titles.lowercase_words([Moment(0, 60, "talk", "паника в порту", "high")],
                                                [Phrase(1, 2, "Летим в Таиланд")]), {"паника", "порту"})

    def test_repeated_ending_is_dropped(self):
        self.assertEqual(self.answer("Первый вечер на вилле", scene="схватка с жуком в бассейне на вилле"),
                         "Первый вечер на вилле: схватка с жуком в бассейне")

    def test_one_part_or_nothing(self):
        self.assertEqual(self.answer(scene="война с жуком"), "Война с жуком")
        self.assertEqual(self.answer(incident="Слили костюм"), "Слили костюм")
        self.assertEqual(self.answer(), "")
        self.assertEqual(titles.answered_headline({"headline": " «Берём банк». "}), "Берём банк")


class PromptTest(unittest.TestCase):
    def test_talk_and_game_have_their_own_order_and_shape(self):
        talk, game = titles.system_prompt("Just Chatting"), titles.system_prompt("Minecraft")
        for words in ("с самим автором что-то случилось", "необычная или смешная сцена", "встанет двоеточие",
                      "arrival", "incident", "scene", "decision"):
            self.assertIn(words, talk)
        for words in ("самое крупное действие в игре", "в поле headline", "по именам не называй"):
            self.assertIn(words, game)
        for text in (talk, game):
            for words in ("Не события: приветствие", "без слов «стример» и «стрим»", "ничего не выдумывай"):
                self.assertIn(words, text)
        self.assertEqual(titles.TALK_SCHEMA["required"], ["events", *titles.TALK_FIELDS])
        self.assertEqual(titles.GAME_SCHEMA["required"], ["events", "headline"])

    def test_longest_moments_in_time_order_with_the_room_and_speech(self):
        moments = [Moment(i * 600, i * 600 + 400 + i, "talk", f"тема {i}", "high") for i in range(titles.MAX_MOMENTS + 20)]
        prompt = titles.build_user_prompt("Just Chatting", moments, 64, [Phrase(65, 70, "привет"), Phrase(75, 80, "жук")])
        lines = [line for line in prompt.splitlines() if " talk: тема " in line]
        self.assertEqual(len(lines), titles.MAX_MOMENTS)
        self.assertNotIn("тема 0\n", prompt + "\n")
        numbers = [int(line.rsplit("тема ", 1)[1]) for line in lines]
        self.assertEqual(numbers, sorted(numbers))
        for words in ("разговорная часть", "arrival и incident — до 25 символов", "scene и decision — до 37",
                      "[0:01] привет жук"):
            self.assertIn(words, prompt)
        game = titles.build_user_prompt("Minecraft", [Moment(0, 60, "game", "Стример строит замок", "high")], 64)
        self.assertIn("игровая часть", game)
        self.assertIn("headline — не больше 64 символов", game)
        self.assertIn("game: строит замок", game)

    def test_long_speech_is_thinned_evenly(self):
        phrases = [Phrase(i * 60, i * 60 + 5, "слово " * 100) for i in range(100)]
        text = titles.digest(phrases, limit=20_000)
        self.assertLessEqual(len(text), 21_000)
        self.assertEqual(len(text.splitlines()), 100)  # ни одна минута не пропала


class SuggestTest(unittest.TestCase):
    def run_suggest(self, *answers, category="Minecraft", moments=None, part=None):
        calls, queue = [], list(answers)

        async def ask(**kw):
            calls.append(kw)
            answer = queue.pop(0)
            data = answer if isinstance(answer, dict) else {"headline": answer}
            return {"events": [], **data}, claude.Usage(1, 500, 50, 0.0001)

        moments = [Moment(0, 600, "game", "строят замок", "high")] if moments is None else moments
        result = asyncio.run(titles.suggest(
            ask, category=category, name="Заквиель", moments=moments, phrases=[Phrase(1, 2, "камни")], part=part))
        return result, calls

    def test_good_answer_is_taken_at_once(self):
        (parts, usage), [call] = self.run_suggest("«Замок рухнул: кто виноват?»", part=7)
        self.assertEqual((parts, usage.requests), (["Замок рухнул: кто виноват?"], 1))
        self.assertEqual((call["system"], call["schema"], call["effort"], call["max_tokens"]),
                         (titles.system_prompt("Minecraft"), titles.GAME_SCHEMA, "medium", titles.MAX_TOKENS))
        self.assertIn("камни", call["user"])

    def test_bad_answer_is_asked_again_with_the_reason(self):
        (parts, usage), calls = self.run_suggest("Стример строит замок", "Замок рухнул на глазах")
        self.assertEqual((parts, usage.requests), (["Замок рухнул на глазах"], 2))
        self.assertIn("«Стример строит замок» не годится: в нём слово", calls[1]["user"])

    def test_after_three_tries_the_least_bad_one_is_kept_without_profanity(self):
        (parts, usage), _ = self.run_suggest("Стример строит огромный замок из камней", "пиздец", "Стример строит замок")
        self.assertEqual((parts, usage.requests), (["Стример строит замок"], 3))
        self.assertEqual(titles.compose(parts, "Стрим", "Minecraft", "Заквиель"), "Строит замок | Minecraft | Заквиель")
        (parts, usage), _ = self.run_suggest("пиздец", "", "бля")
        self.assertEqual((parts, usage.requests), ([], 3))

    def test_talk_is_asked_in_parts(self):
        answer = {"arrival": "", "incident": "Слили костюм", "scene": "спор", "decision": "уехать или остаться"}
        (parts, _), [call] = self.run_suggest(answer, category="Just Chatting")
        self.assertEqual(parts, ["Слили костюм: уехать или остаться?"])
        self.assertEqual((call["system"], call["schema"]), (titles.system_prompt("Just Chatting"), titles.TALK_SCHEMA))

    def test_no_moments_no_request(self):
        (parts, usage), calls = self.run_suggest(moments=[])
        self.assertEqual((parts, usage.requests, calls), ([], 0, []))


if __name__ == "__main__":
    unittest.main()
