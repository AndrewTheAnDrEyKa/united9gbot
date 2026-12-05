import itertools
import sqlite3
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramMigrateToChat
from aiogram.methods import EditMessageReplyMarkup, GetChatMember, GetMe, SendDocument, SendMessage
from aiogram.types import ReplyKeyboardMarkup, Update, User

from bot import build_dispatcher
from storage import DIARY_CHECK_ID, SANTA_ID, Storage

MEMBERSHIP_CHAT_ID = -10045678


class BotTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.storage = Storage(Path(directory.name) / "test.sqlite3")
        self.dispatcher = build_dispatcher(self.storage, -10012345, {42}, MEMBERSHIP_CHAT_ID)
        self.bot = Bot("123:mock-token")
        self.addAsyncCleanup(self.bot.session.close)
        self.counter = itertools.count(1)
        self.sent = []
        self.fail_delivery = False
        self.migrated_chat = None
        self.delivery_attempts = []
        self.profile_lookups = []
        self.membership_status = "member"

        async def mock_api(bot, method, **kwargs):
            if isinstance(method, GetMe):
                profile = {"id": 123, "is_bot": True, "first_name": "Бот",
                           "username": "team_test_bot", "can_join_groups": True,
                           "can_read_all_group_messages": False, "supports_inline_queries": False}
                return GetMe.__returning__.model_construct(**profile, active_usernames=None)
            if isinstance(method, GetChatMember):
                if method.chat_id == MEMBERSHIP_CHAT_ID:
                    if self.membership_status is None:
                        raise TelegramBadRequest(method=method, message="chat not found")
                    return SimpleNamespace(status=self.membership_status)
                self.profile_lookups.append(method.user_id)
                return SimpleNamespace(user=User(
                    id=method.user_id, is_bot=False, first_name="Александр", username="alex_test",
                ))
            if isinstance(method, SendDocument):
                self.sent.append(method)
            if isinstance(method, SendMessage):
                if method.chat_id < 0:
                    self.delivery_attempts.append(method.chat_id)
                if method.chat_id == -10012345 and self.migrated_chat is not None:
                    raise TelegramMigrateToChat(
                        method=method, message="group upgraded", migrate_to_chat_id=self.migrated_chat,
                    )
                if method.chat_id == -10012345 and self.fail_delivery:
                    raise TelegramBadRequest(method=method, message="chat not found")
                self.assertTrue(method.reply_markup is None or isinstance(method.reply_markup, ReplyKeyboardMarkup))
                self.sent.append(method)
            if isinstance(method, EditMessageReplyMarkup):
                self.assertIsNone(method.reply_markup)
            return True

        api = patch.object(Bot, "__call__", mock_api)
        api.start()
        self.addCleanup(api.stop)

    async def update(self, *, text=None, button=None, user_id=17, group=None):
        number = next(self.counter)
        user = {"id": user_id, "first_name": "Саша", "is_bot": False}
        message = {
            "message_id": number,
            "date": 1,
            "chat": {"id": user_id if group is None else group,
                     "type": "private" if group is None else "supergroup"},
            "from": user,
        }
        if button is None:
            message["text"] = text
            payload = {"message": message}
        else:
            message["from"] = {"id": 123, "first_name": "Бот", "is_bot": True}
            payload = {"callback_query": {
                "id": str(number), "from": user, "chat_instance": "test", "data": button,
                "message": message,
            }}
        await self.dispatcher.feed_update(self.bot, Update.model_validate({"update_id": number, **payload}))

    def button(self, label):
        return next(button.text for row in self.sent[-1].reply_markup.keyboard
                    for button in row if button.text == label)

    async def test_participation_and_duplicate(self):
        await self.update(text="/start")
        self.assertIsInstance(self.sent[-1].reply_markup, ReplyKeyboardMarkup)
        self.assertTrue(self.sent[-1].reply_markup.is_persistent)
        await self.update(text="🎄 Мероприятия")
        self.assertEqual([button.text for button in self.sent[-1].reply_markup.keyboard[0]],
                         ["🎁 Тайный Санта 2026"])
        await self.update(text="🎁 Тайный Санта 2026")
        await self.update(text=self.button("Принять участие"))
        self.assertIsInstance(self.sent[-1].reply_markup, ReplyKeyboardMarkup)
        await self.update(text=self.button("Согласен / согласна"))
        await self.update(text="Книга <для друга>")
        self.assertIn("Книга &lt;для друга&gt;", self.sent[-1].text)
        confirmation = self.button("Отправить анкету")
        self.fail_delivery = True
        await self.update(text=confirmation)
        self.assertIsNone(self.storage.participant(17))
        self.fail_delivery = False
        await self.update(text=self.button("Повторить отправку"))
        await self.update(text=confirmation)
        await self.update(text="Принять участие")
        self.assertEqual(self.storage.participant(17)["wishes"], "Книга <для друга>")
        reports = [message for message in self.sent if message.chat_id == -10012345]
        self.assertEqual(len(reports), 1)
        self.assertIn('<a href="tg://user?id=17">Саша</a>\nTelegram ID: 17', reports[0].text)
        self.assertIn("Книга", reports[0].text)
        self.assertIsNone(reports[0].reply_markup)
        await self.update(text=self.button("✏️ Изменить пожелания"))
        await self.update(text="Шарф")
        await self.update(text=self.button("Отправить изменения"))
        self.assertEqual(self.storage.participant(17)["wishes"], "Шарф")
        await self.update(text=self.button("Отменить участие"))
        await self.update(text=self.button("Да, отменить участие"))
        self.assertIsNone(self.storage.participant(17))
        reports = [message.text for message in self.sent if message.chat_id == -10012345]
        self.assertEqual(len(reports), 3)
        self.assertIn("Шарф", reports[1])
        self.assertIn("Участие отменено", reports[2])

    async def test_group_migration_retries_delivery_and_updates_target(self):
        self.migrated_chat = -10098765
        await self.update(text="Принять участие")
        await self.update(text=self.button("Согласен / согласна"))
        await self.update(text=self.button("На ваш вкус"))
        self.assertIsInstance(self.sent[-1].reply_markup, ReplyKeyboardMarkup)
        await self.update(text=self.button("Отправить анкету"))
        self.assertEqual(self.storage.participant(17)["wishes"], "На ваш вкус")
        await self.update(text=self.button("Отменить участие"))
        await self.update(text=self.button("Да, отменить участие"))
        self.assertIsNone(self.storage.participant(17))
        self.assertEqual(self.delivery_attempts, [-10012345, -10098765, -10098765])

    async def test_announcements_and_permissions(self):
        await self.update(text="Опубликовать объявление")
        self.assertIsNone(await self.dispatcher.fsm.get_context(
            bot=self.bot, chat_id=17, user_id=17,
        ).get_state())
        await self.update(text="📢 Объявления", user_id=42)
        await self.update(text=self.button("Опубликовать объявление"), user_id=42)
        await self.update(text="Встреча в пятницу", user_id=42)
        await self.update(text=self.button("Опубликовать"), user_id=42)
        await self.update(text="/start")
        self.assertIn("Встреча в пятницу", self.sent[-1].text)
        self.assertEqual([button.text for button in self.sent[-1].reply_markup.keyboard[0]],
                         ["🎄 Мероприятия", "💬 Предложка"])
        await self.update(text="📢 Объявления")
        self.assertNotIn("Встреча в пятницу", self.sent[-1].text)
        before = len(self.sent)
        await self.update(button="news:1")
        self.assertEqual(len(self.sent), before)
        await self.update(text="📢 Объявления", user_id=42)
        self.assertEqual([button.text for button in self.sent[-1].reply_markup.keyboard[-1]],
                         ["🔄 Обновить объявления", "🏠 Главное меню"])
        self.assertIn("Встреча в пятницу", self.sent[-1].text)
        await self.update(text="🔄 Обновить объявления", user_id=42)
        self.assertIn("Встреча в пятницу", self.sent[-1].text)
        await self.update(text="🏠 Главное меню", user_id=42)
        self.assertEqual([button.text for button in self.sent[-1].reply_markup.keyboard[0]],
                         ["🎄 Мероприятия", "💬 Предложка"])
        self.assertEqual(self.button("📢 Объявления"), "📢 Объявления")
        await self.update(text="Удалить")
        self.assertIsNotNone(self.storage.announcement(1))
        await self.update(text="📢 Объявления", user_id=42)
        await self.update(text=self.button("Редактировать"), user_id=42)
        await self.update(text="Встреча в субботу", user_id=42)
        await self.update(text=self.button("Сохранить"), user_id=42)
        self.assertEqual(self.storage.announcement(1)["body"], "Встреча в субботу")
        await self.update(text=self.button("Удалить"), user_id=42)
        await self.update(text=self.button("Да, удалить"), user_id=42)
        self.assertIsNone(self.storage.announcement())


    async def test_setup_mode(self):
        self.dispatcher = build_dispatcher(self.storage, None, set(), None)
        await self.update(text="/id")
        self.assertIn("17", self.sent[-1].text)
        await self.update(text="/id@team_test_bot", group=-10012345)
        self.assertIn("-10012345", self.sent[-1].text)
        await self.update(text="Принять участие")
        self.assertIsNone(self.storage.participant(17))

    async def test_group_participant_report_and_existing_database(self):
        path = self.storage.path.with_name("old.sqlite3")
        with sqlite3.connect(path) as connection:
            connection.execute("CREATE TABLE participants (user_id INTEGER PRIMARY KEY, wishes TEXT NOT NULL)")
            connection.execute("INSERT INTO participants VALUES (17, 'Книга'), (18, 'Шарф')")
        connection.close()
        self.storage = Storage(path)
        self.dispatcher = build_dispatcher(self.storage, -10012345, {42}, MEMBERSHIP_CHAT_ID)
        await self.update(text="Отменить участие", user_id=18)
        await self.update(text=self.button("Да, отменить участие"), user_id=18)
        before = len(self.sent)
        await self.update(text="/participants")
        await self.update(text="/participants", group=-10099999)
        self.assertEqual(len(self.sent), before)
        await self.update(text="/participants", group=-10099999, user_id=42)
        self.assertIn("TARGET_CHAT_ID=-10099999", self.sent[-1].text)
        self.assertNotIn("Книга", self.sent[-1].text)
        before = len(self.sent)
        await self.update(text="/participants@team_test_bot", group=-10012345)
        self.assertEqual(len(self.sent), before + 1)
        report = self.sent[-1].text
        self.assertIn("Участвуют · 1\n\n1. Александр · @alex_test · ID 17\n   Пожелания:\n   Книга", report)
        self.assertIn("Отменили участие · 1\n\n1. Саша · ID 18\n   Пожелания:\n   Шарф", report)

        await self.update(text="Принять участие", user_id=18)
        await self.update(text=self.button("Согласен / согласна"), user_id=18)
        await self.update(text=self.button("На ваш вкус"), user_id=18)
        await self.update(text=self.button("Отправить анкету"), user_id=18)
        await self.update(text="/participants", group=-10012345)
        self.assertIn("Участвуют · 2", self.sent[-1].text)
        self.assertIn("Отменили участие · 0", self.sent[-1].text)
        self.assertEqual(self.profile_lookups, [17])

    async def test_large_participant_report_is_one_document(self):
        self.storage.apply_participation("join", 17, "К" * 2500, "Саша", None)
        self.storage.apply_participation("join", 18, "Ш" * 2500, "Женя", None)
        self.storage.apply_participation("cancel", 18, None, "Женя", None)
        await self.update(text="/participants", group=-10012345)
        self.assertEqual(len(self.sent), 1)
        self.assertIsInstance(self.sent[0], SendDocument)
        text = self.sent[0].document.data.decode("utf-8-sig")
        self.assertIn("Саша · ID 17\n   Пожелания:\n   " + "К" * 2500, text)
        self.assertIn("Женя · ID 18\n   Пожелания:\n   " + "Ш" * 2500, text)

    async def test_event_display_and_independent_applications(self):
        self.storage.query("UPDATE events SET title = ? WHERE id = ?", "Зимняя встреча", SANTA_ID)
        self.storage.query("INSERT INTO events VALUES (?, ?, ?)", "second", "Второе событие", "Описание")
        self.storage.apply_participation("join", 17, "Для второго события", "Саша", None, "second")
        self.assertIsNone(self.storage.participant(17))
        self.assertEqual(self.storage.participant(17, "second")["wishes"], "Для второго события")
        self.dispatcher = build_dispatcher(self.storage, -10012345, {42}, MEMBERSHIP_CHAT_ID)
        await self.update(text="🎄 Мероприятия")
        await self.update(text=self.button("🎁 Зимняя встреча"))
        self.assertIn("Зимняя встреча", self.sent[-1].text)

    async def test_suggestion_anonymity_signature_and_retry(self):
        await self.update(text="/start")
        await self.update(text=self.button("💬 Предложка"))
        await self.update(text=self.button("Анонимно"))
        await self.update(text="Идея <для класса>")
        self.fail_delivery = True
        await self.update(text=self.button("Отправить анонимно"))
        self.fail_delivery = False
        retry = self.button("Повторить отправку")
        await self.update(text=retry)
        await self.update(text=retry)
        await self.update(text="💬 Предложка")
        await self.update(text=self.button("С подписью"))
        await self.update(text="Вторая идея")
        await self.update(text=self.button("Отправить с подписью"))
        anonymous, signed = [message.text for message in self.sent if message.chat_id == -10012345]
        self.assertIn("Анонимно\n\nИдея &lt;для класса&gt;", anonymous)
        self.assertNotIn("Саша", anonymous)
        self.assertNotIn("Telegram ID", anonymous)
        self.assertNotIn("tg://user", anonymous)
        self.assertIn('href="tg://user?id=17">Саша</a>', signed)
        self.assertEqual(self.storage.participants(), [])

    async def test_diary_checker_sign_up_is_separate_from_santa(self):
        self.storage.apply_participation("join", 17, "Книга", "Саша", None)
        await self.update(text="🎄 Мероприятия")
        await self.update(text=self.button("📚 Проверка дневников"))
        await self.update(text=self.button("Участвовать в проверке"))
        await self.update(text=self.button("Согласен / согласна"))
        await self.update(text=self.button("Отправить анкету"))
        self.assertIsNotNone(self.storage.participant(17, DIARY_CHECK_ID))
        self.assertEqual(self.storage.participant(17)["wishes"], "Книга")
        report = next(message.text for message in self.sent if message.chat_id == -10012345)
        self.assertIn("Проверка дневников · Заявка в проверяющие", report)
        self.assertIn("Саша", report)
        self.assertNotIn("Пожелания", report)
        await self.update(text=self.button("Отменить участие"))
        await self.update(text=self.button("Да, отменить участие"))
        self.assertIsNone(self.storage.participant(17, DIARY_CHECK_ID))
        self.assertIsNotNone(self.storage.participant(17))

    async def test_registration_requires_current_group_membership(self):
        self.membership_status = "left"
        await self.update(text="Принять участие")
        self.assertIn("Вступи в группу", self.sent[-1].text)
        self.membership_status = None
        await self.update(text="Принять участие")
        self.assertIn("не получается проверить", self.sent[-1].text)

        self.membership_status = "member"
        await self.update(text="Принять участие")
        await self.update(text=self.button("Согласен / согласна"))
        await self.update(text=self.button("На ваш вкус"))
        confirm = self.button("Отправить анкету")
        self.membership_status = "kicked"
        await self.update(text=confirm)
        self.assertIsNone(self.storage.participant(17))
        self.assertEqual(self.delivery_attempts, [])

        self.membership_status = "member"
        await self.update(text=confirm)
        self.assertIsNotNone(self.storage.participant(17))
        self.assertEqual(self.delivery_attempts, [-10012345])
        await self.update(text="📢 Объявления", user_id=42)
        self.assertEqual(self.button("Опубликовать объявление"), "Опубликовать объявление")
