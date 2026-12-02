import asyncio
import unittest

from app.ai import chapters, claude, pipeline
from app.ai.chapters import VideoChapter
from app.ai.timeline import Moment

HOUR = 3600


def moment(start, end, topic="тема", kind="talk"):
    return Moment(start, end, kind, topic, "high")


def answer(*pairs):
    return {"chapters": [{"chapter": number, "title": title} for number, title in pairs]}


def chapter(at, title, source=None):
    return VideoChapter(at, at if source is None else source, title)


class ReadableTest(unittest.TestCase):
    def test_unreadable_chapters_are_dropped_and_the_first_starts_the_video(self):
        found = [chapter(0, "Неразборчивая речь"), chapter(120, "Жук в бассейне"), chapter(300, "Бессвязные повторы"),
                 chapter(500, "Аэропорт")]
        self.assertEqual([(c.at, c.source, c.title) for c in pipeline.readable(found)],
                         [(0, 120, "Жук в бассейне"), (500, 500, "Аэропорт")])
        self.assertEqual(pipeline.readable([chapter(0, "Неразборчивая речь")]), [])

    def test_share_of_unreadable_moments(self):
        moments = [moment(0, 300, "неразборчивая речь"), moment(300, 1000, "строят замок")]
        self.assertAlmostEqual(pipeline.unclear_share(moments), 0.3)
        self.assertEqual(pipeline.unclear_share([]), 0.0)


class PositionTest(unittest.TestCase):
    def test_second_of_a_joined_video(self):
        spans = [(100, 400), (1000, 1600)]
        self.assertEqual([chapters.video_position(spans, t) for t in (100, 250, 400, 1000, 1030, 1600, 50)],
                         [0, 150, 300, 300, 330, 900, 0])

    def test_youtube_time_format(self):
        self.assertEqual([chapters.clock(t) for t in (0, 311.9, 3599, 3600, 3750)], ["00:00", "05:11", "59:59", "1:00:00", "1:02:30"])

    def test_lines_for_description(self):
        self.assertEqual(chapters.render([chapter(0, "Начало"), chapter(3750, "Конец")]), "00:00 Начало\n1:02:30 Конец")


class GroupTest(unittest.TestCase):
    def topics(self, rows, **kwargs):
        moments, at = [], 0
        for topic, seconds in rows:
            moments.append(moment(at, at + seconds, topic))
            at += seconds
        return [[m.topic for m in members] for members in chapters.group(moments, **kwargs)]

    def test_every_moment_of_a_minute_starts_its_own_chapter(self):
        self.assertEqual(self.topics([("а", 300), ("б", 60), ("в", 65)]), [["а"], ["б"], ["в"]])

    def test_short_moments_join_the_previous_chapter_and_at_the_start_the_next(self):
        self.assertEqual(self.topics([("а", 20), ("б", 300), ("в", 30), ("г", 90)]), [["а", "б", "в"], ["г"]])

    def test_short_moments_that_add_up_to_a_minute_are_a_chapter(self):
        self.assertEqual(self.topics([("а", 300), ("б", 35), ("в", 35), ("г", 90)]), [["а"], ["б", "в"], ["г"]])

    def test_only_short_moments(self):
        self.assertEqual(self.topics([("а", 20), ("б", 20)]), [["а", "б"]])
        self.assertEqual(chapters.group([]), [])

    def test_too_many_chapters_merge_the_shortest_ones_first(self):
        rows = [("а", 600), ("б", 70), ("в", 90), ("г", 600), ("д", 80)]
        self.assertEqual(self.topics(rows, max_count=3), [["а"], ["б", "в"], ["г", "д"]])
        many = [moment(i * 60, i * 60 + 60, f"тема {i}") for i in range(200)]
        grouped = chapters.group(many)
        self.assertEqual(len(grouped), chapters.MAX_CHAPTERS)
        self.assertEqual(sum(len(members) for members in grouped), 200)  # ни один момент не потерян


class AssembleTest(unittest.TestCase):
    spans = [(6914, 8500)]
    groups = [[moment(7000, 7300, "прокачка")], [moment(7300, 7360, "шутка"), moment(7360, 7900, "бой с боссом")],
              [moment(7900, 8200, "финал")]]

    def test_answers_are_cleaned(self):
        data = {"chapters": [
            "строка", {"chapter": "1", "title": "а"}, {"chapter": True, "title": "б"}, {"chapter": 9, "title": "в"},
            {"chapter": -1, "title": "г"}, {"chapter": 0, "title": " Приветствие. "}, {"chapter": 0, "title": "Повтор"},
            {"chapter": 1, "title": "Блять, опять лаги"},
            {"chapter": 2, "title": "Очень длинное <b>название</b> главы, которое никак не помещается в одну строку описания"},
        ]}
        found = chapters.parse_titles(data, 3)
        self.assertEqual((found[0], sorted(found)), ("Приветствие", [0, 2]))
        self.assertLessEqual(len(found[2]), chapters.TITLE_MAX_CHARS)
        self.assertNotIn("<", found[2])
        self.assertEqual(chapters.parse_titles({}, 3), {})
        self.assertEqual(chapters.parse_titles({"chapters": None}, 3), {})

    def test_time_comes_from_the_moments_and_the_first_chapter_starts_the_video(self):
        result = chapters.assemble(self.groups, {0: "Прокачка", 1: "Босс", 2: "Финал"}, self.spans)
        self.assertEqual(result, [VideoChapter(0, 6914, "Прокачка"), VideoChapter(7300 - 6914, 7300, "Босс"),
                                  VideoChapter(7900 - 6914, 7900, "Финал")])

    def test_unnamed_chapter_takes_the_topic_of_its_longest_moment(self):
        result = chapters.assemble(self.groups, {0: "Прокачка"}, self.spans)
        self.assertEqual([c.title for c in result], ["Прокачка", "бой с боссом", "финал"])
        rude = [[moment(7000, 7300, "блять")]]
        self.assertEqual(chapters.assemble(rude, {}, self.spans)[0].title, "Продолжение стрима")

    def test_same_names_in_a_row_are_one_chapter(self):
        result = chapters.assemble(self.groups, {0: "Бой", 1: "бой", 2: "Финал"}, self.spans)
        self.assertEqual([(c.at, c.title) for c in result], [(0, "Бой"), (986, "Финал")])

    def test_chapters_inside_a_cut_out_part_do_not_repeat_a_time(self):
        groups = [[moment(0, 300)], [moment(600, 900)], [moment(2000, 2300)]]
        result = chapters.assemble(groups, {0: "а", 1: "б", 2: "в"}, [(0, 600), (2000, 2300)])
        self.assertEqual([(c.at, c.title) for c in result], [(0, "а"), (600, "б")])


class FitTest(unittest.TestCase):
    def fit(self, rows, duration=1000, **kwargs):
        return [(c.at, c.title) for c in chapters.fit([chapter(at, title) for at, title in rows], duration, **kwargs)]

    def test_short_chapter_joins_the_shorter_neighbor_and_both_topics_stay_named(self):
        # «б» длится 40 с; слева 300 с, справа 160 с
        self.assertEqual(self.fit([(0, "а"), (300, "б"), (340, "в"), (500, "г")]), [(0, "а"), (300, "б · в"), (500, "г")])
        # а теперь короче сосед слева
        self.assertEqual(self.fit([(0, "а"), (100, "б"), (460, "в"), (500, "г")]), [(0, "а"), (100, "б · в"), (500, "г")])
        self.assertEqual(self.fit([(0, "а"), (100, "б"), (560, "в"), (600, "г")], 800), [(0, "а"), (100, "б"), (560, "в · г")])

    def test_names_that_do_not_fit_together_leave_the_longer_chapter_name(self):
        long, other = "д" * 40, "е" * 30
        self.assertEqual(self.fit([(0, "а"), (300, long), (340, other), (500, "г")]), [(0, "а"), (300, other), (500, "г")])

    def test_short_first_and_last_chapters(self):
        self.assertEqual(self.fit([(0, "а"), (30, "б"), (300, "в"), (600, "г")]), [(0, "а · б"), (300, "в"), (600, "г")])
        self.assertEqual(self.fit([(0, "а"), (300, "б"), (600, "в"), (980, "г")]), [(0, "а"), (300, "б"), (600, "в · г")])

    def test_topic_longer_than_a_minute_keeps_its_chapter(self):
        rows = [(0, "значки"), (200, "воскрешение и заточка"), (278, "ежедневные задания"), (377, "экзамен")]
        self.assertEqual(self.fit(rows, 600), rows)

    def test_chain_of_short_chapters_leaves_none_short(self):
        result = chapters.fit([chapter(i * 40, f"тема {i}") for i in range(20)], 800)
        self.assertTrue(all(length >= chapters.MIN_CHAPTER_SEC for length in chapters.lengths(result, 800)), result)
        self.assertEqual(result[0].at, 0)
        self.assertTrue(all(len(c.title) <= chapters.TITLE_MAX_CHARS for c in result))

    def test_fewer_than_three_chapters_are_not_shown(self):
        self.assertEqual(self.fit([(0, "а"), (500, "б")]), [])
        self.assertEqual(self.fit([(0, "а"), (500, "б"), (550, "в")]), [])
        self.assertEqual(self.fit([]), [])

    def test_list_fits_into_the_description(self):
        many = [chapter(i * 120, "Длинное название главы про баланс игры") for i in range(200)]
        result = chapters.fit(many, 200 * 120)
        self.assertLessEqual(len(chapters.render(result).encode()), chapters.MAX_BYTES)
        self.assertGreater(len(result), 40)
        self.assertTrue(all("·" not in c.title for c in result))  # при нехватке места названия не склеиваются
        short = chapters.fit([chapter(i * 100, f"тема {i}") for i in range(10)], 1000, max_bytes=100)
        self.assertLessEqual(len(chapters.render(short).encode()), 100)
        self.assertGreaterEqual(len(short), chapters.MIN_CHAPTERS)
        self.assertTrue(all("·" not in c.title for c in short), short)


class PromptTest(unittest.TestCase):
    def test_model_only_names_chapters_and_names_both_topics(self):
        self.assertIn("Границы глав уже определены", chapters.SYSTEM)
        self.assertIn("если внутри две разные темы, назови обе", chapters.SYSTEM)
        self.assertIn("назови все главы", chapters.SYSTEM)
        self.assertEqual(chapters.SCHEMA["properties"]["chapters"]["items"]["required"], ["chapter", "title"])

    def test_every_chapter_is_listed_with_its_topics(self):
        text = chapters.build_user_prompt("Minecraft", [[moment(0, 90, "строят базу", "game"), moment(90, 120, "шутят")],
                                                        [moment(120, 400, "бой", "game")]])
        self.assertIn("Категория Twitch: Minecraft", text)
        self.assertIn("Глава 0:\n  - 1.5 мин, game: строят базу\n  - 0.5 мин, talk: шутят\nГлава 1:\n  - 4.7 мин, game: бой", text)


class SuggestTest(unittest.TestCase):
    moments = [moment(i * 300, (i + 1) * 300, f"тема {i}") for i in range(5)]
    spans = [(0, 1500)]

    def run_suggest(self, *answers, moments=None):
        queue, calls = list(answers), []

        async def ask(**kw):
            calls.append(kw)
            return queue.pop(0), claude.Usage(1, 100, 10, 0.001)

        found, usage = asyncio.run(chapters.suggest(
            ask, category="Just Chatting", moments=self.moments if moments is None else moments, spans=self.spans,
            effort="medium"))
        return found, usage, calls

    def test_one_chapter_for_every_topic(self):
        found, usage, calls = self.run_suggest(answer(*[(i, f"глава {i}") for i in range(5)]))
        self.assertEqual([(c.at, c.title) for c in found], [(i * 300, f"глава {i}") for i in range(5)])
        self.assertEqual(usage.requests, 1)
        self.assertEqual((calls[0]["schema"], calls[0]["system"], calls[0]["effort"]), (chapters.SCHEMA, chapters.SYSTEM, "medium"))

    def test_partial_answer_is_requested_again_and_gaps_are_filled(self):
        found, usage, _ = self.run_suggest(answer((0, "а"), (1, "б")), answer((1, "другое"), (2, "в"), (3, "г"), (4, "д")))
        self.assertEqual(([c.title for c in found], usage.requests), (["а", "б", "в", "г", "д"], 2))
        found, usage, _ = self.run_suggest(answer(), answer())
        self.assertEqual(([c.title for c in found], usage.requests), ([f"тема {i}" for i in range(5)], 2))
        found, usage, _ = self.run_suggest(answer((0, "а"), (1, "б"), (2, "в"), (3, "г")))
        self.assertEqual((found[4].title, usage.requests), ("тема 4", 1))  # названы почти все: повтор не нужен

    def test_fewer_than_three_chapters_no_request(self):
        for moments in ([], self.moments[:2]):
            found, usage, calls = self.run_suggest(moments=moments)
            self.assertEqual((found, usage.requests, calls), ([], 0, []))


if __name__ == "__main__":
    unittest.main()
