import asyncio
import logging
import re
from html import escape
from pathlib import Path

from aiogram import Bot, Dispatcher, F, Router
from aiogram.enums import ChatMemberStatus, ChatType
from aiogram.exceptions import TelegramAPIError, TelegramBadRequest, TelegramMigrateToChat
from aiogram.filters import Command, CommandStart
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import SimpleEventIsolation
from aiogram.methods import GetChat, GetChatMember
from aiogram.types import BufferedInputFile, KeyboardButton, Message, ReplyKeyboardMarkup
from dotenv import dotenv_values

from storage import DIARY_CHECK_ID, SANTA_ID, Storage


ROOT = Path(__file__).resolve().parent
MAX_TEXT = 3000
APPLICATIONS = {"join": "Новая заявка", "edit": "Пожелания обновлены", "cancel": "Участие отменено"}
ADMIN_ACTIONS = {"publish", "rewrite", "delete"}


class Draft(StatesGroup):
    consent = State()
    text = State()
    confirm = State()


EVENTS_BUTTON = "🎄 Мероприятия"
NEWS_BUTTON = "📢 Объявления"
SUGGEST_BUTTON = "💬 Предложка"
REFRESH_BUTTON = "🔄 Обновить объявления"
HOME_BUTTON = "🏠 Главное меню"


BACK_EVENT = "← К мероприятию"
BACK_NEWS = "← К объявлениям"
BACK_SUGGEST = "← К предложке"
OLDER, NEWER = "← Старее", "Новее →"
AGREE = "Согласен / согласна"
SURPRISE = "На ваш вкус"
WISHES_SPAM_NOTICE = "<b>За спам в пожеланиях исключают из мероприятия.</b>"
RETRY = "Повторить отправку"
CHECK_JOIN_BUTTON = "Участвовать в проверке"
EVENT_ACTIONS = {"Принять участие": "join", CHECK_JOIN_BUTTON: "join",
                 "✏️ Изменить пожелания": "edit", "Отменить участие": "cancel"}
NEWS_ACTIONS = {"Опубликовать объявление": "publish", "Редактировать": "rewrite", "Удалить": "delete"}
SUGGEST_MODES = {"Анонимно": "suggest_anonymous", "С подписью": "suggest_signed"}
CONFIRM_ACTIONS = {
    "join": "Отправить анкету", "edit": "Отправить изменения", "cancel": "Да, отменить участие",
    "publish": "Опубликовать", "rewrite": "Сохранить", "delete": "Да, удалить",
    "suggest_anonymous": "Отправить анонимно", "suggest_signed": "Отправить с подписью",
}


def panel(*rows):
    return ReplyKeyboardMarkup(
        keyboard=[[KeyboardButton(text=label) for label in row] for row in rows],
        resize_keyboard=True, is_persistent=True,
    )


async def screen(message, text, *rows):
    await message.answer(text, reply_markup=panel(*rows), parse_mode="HTML")


WELCOME = (
    "👋 <b>Привет! Это бот команды «Единый 9-Г».</b>\n\n"
    "Здесь можно узнать о мероприятиях класса и записаться на них. "
    "Если уже есть заявка, открой мероприятие, чтобы посмотреть её, "
    "изменить пожелания или отменить участие. В предложке можно поделиться идеей с командой."
)
NEWS_INTRO = (
    "📢 <b>Управление объявлениями</b>\n\n"
    "В главном меню класс видит последнее объявление. Здесь можно опубликовать новое или "
    "найти нужное кнопками «Старее» и «Новее», чтобы отредактировать или удалить его."
)


def format_announcement(body):
    return re.sub(r"\*\*([^*\n]+)\*\*", r"<b>\1</b>", escape(body))


async def check_registration_membership(message, bot, membership_chat):
    if membership_chat is None:
        await message.answer("Запись пока недоступна. Загляни сюда чуть позже.")
        return False
    try:
        member = await bot(
            GetChatMember(chat_id=membership_chat, user_id=message.from_user.id),
            request_timeout=8,
        )
    except TelegramAPIError as error:
        logging.warning("Не удалось проверить членство в группе %s (%s)",
                        membership_chat, type(error).__name__)
        await message.answer("Сейчас не получается проверить членство в группе класса. Попробуй чуть позже.")
        return False
    if member.status in {ChatMemberStatus.CREATOR, ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.MEMBER}:
        return True
    if member.status == ChatMemberStatus.RESTRICTED and member.is_member:
        return True
    await message.answer("Запись доступна участникам группы класса. Вступи в группу и попробуй снова.")
    return False


def build_dispatcher(storage, target_chat, admins, membership_chat):
    events = {event_id: storage.event(event_id) for event_id in (SANTA_ID, DIARY_CHECK_ID)}
    event_title = events[SANTA_ID]["title"]
    event_buttons = {f"🎁 {event_title}": SANTA_ID, f"📚 {events[DIARY_CHECK_ID]['title']}": DIARY_CHECK_ID}
    dispatcher = Dispatcher(events_isolation=SimpleEventIsolation())
    public = Router()
    private = Router()
    private.message.filter(F.chat.type == ChatType.PRIVATE)
    private.callback_query.filter(F.message.chat.type == ChatType.PRIVATE)
    dispatcher.include_routers(public, private)

    async def deliver_to_team(bot, text):
        nonlocal target_chat
        try:
            await bot.send_message(target_chat, text, parse_mode="HTML", disable_web_page_preview=True)
        except TelegramMigrateToChat as error:
            target_chat = error.migrate_to_chat_id
            logging.warning("Группа стала супергруппой. Укажите TARGET_CHAT_ID=%s в .env", target_chat)
            await bot.send_message(target_chat, text, parse_mode="HTML", disable_web_page_preview=True)

    @public.message(Command("id"))
    async def show_id(message):
        if message.chat.type == ChatType.PRIVATE:
            await message.answer(f"Твой Telegram ID: {message.from_user.id}")
        elif message.chat.type in {ChatType.GROUP, ChatType.SUPERGROUP}:
            await message.answer(f"ID этой группы: {message.chat.id}")

    profile_requests = asyncio.Semaphore(4)

    async def participant_author(entry, bot, chat_id):
        user_id = entry["user_id"]
        name, username = entry["name"], entry["username"]
        if not name:
            async with profile_requests:
                try:
                    result = await bot(GetChatMember(chat_id=chat_id, user_id=user_id), request_timeout=5)
                    name, username = result.user.full_name, result.user.username
                except TelegramAPIError:
                    try:
                        chat = await bot(GetChat(chat_id=user_id), request_timeout=5)
                        name = " ".join(part for part in (chat.first_name, chat.last_name) if part)
                        username = chat.username
                    except TelegramAPIError:
                        pass
            if name:
                storage.remember_profile(user_id, name, username)
        author = name or "Имя пока недоступно"
        if username:
            author += f" · @{username}"
        return f"{author} · ID {user_id}"

    @public.message(Command("participants"))
    async def show_participants(message, bot: Bot):
        if message.chat.type not in {ChatType.GROUP, ChatType.SUPERGROUP}:
            return
        if message.chat.id != target_chat:
            if message.from_user and message.from_user.id in admins:
                await message.answer(
                    f"Эта группа не настроена для отчётов. Если это группа организаторов, "
                    f"укажите TARGET_CHAT_ID={message.chat.id} в .env и перезапустите бота."
                )
            return
        entries = storage.participants()
        authors = await asyncio.gather(*(participant_author(entry, bot, message.chat.id) for entry in entries))
        groups = {True: [], False: []}
        for entry, author in zip(entries, authors, strict=True):
            groups[bool(entry["active"])].append((author, entry["wishes"]))
        sections = [f"🎄 {event_title}"]
        for active, label in ((True, "✅ Участвуют"), (False, "🚫 Отменили участие")):
            group = groups[active]
            records = [
                f"{number}. {author}\n   Пожелания:\n"
                + "\n".join(f"   {line}" for line in wishes.splitlines())
                for number, (author, wishes) in enumerate(group, start=1)
            ]
            sections.append(f"{label} · {len(group)}\n\n" + ("\n\n".join(records) or "Пока пусто."))
        report = "\n\n".join(sections)
        if len(report.encode("utf-16-le")) // 2 <= 4096:
            await message.answer(report)
        else:
            document = BufferedInputFile(report.encode("utf-8-sig"), filename="Участники Тайного Санты.txt")
            await message.answer_document(
                document, caption=f"🎄 {event_title}\nУчаствуют: {len(groups[True])} · Отменили: {len(groups[False])}",
            )

    async def show_home(message):
        entry = storage.announcement()
        notice = (
            f"📢 <b>Последнее объявление</b>\n\n{format_announcement(entry['body'])}"
            if entry else "📢 Пока объявлений нет."
        )
        rows = [(EVENTS_BUTTON, SUGGEST_BUTTON)]
        if message.from_user.id in admins:
            rows.append((NEWS_BUTTON,))
        await screen(message, f"{WELCOME}\n\n{notice}", *rows)

    @private.message(CommandStart())
    async def start(message, state: FSMContext):
        await state.clear()
        user = message.from_user
        storage.remember_profile(user.id, user.full_name, user.username)
        await show_home(message)

    async def show_event(message, state, event_id, notice=""):
        await state.set_data({"event_id": event_id})
        participant = storage.participant(message.from_user.id, event_id)
        event = events[event_id]
        is_santa = event_id == SANTA_ID
        if participant:
            details = "✅ <b>Заявка принята</b>"
            actions = ("Отменить участие",)
            if is_santa:
                details += f"\n\n<b>Твои пожелания</b>\n{escape(participant['wishes'])}"
                actions = ("✏️ Изменить пожелания", *actions)
        elif not is_santa:
            details = escape(event["description"])
            actions = (CHECK_JOIN_BUTTON,)
        else:
            details = (
                f"{escape(event['description'])}\n\n"
                "Чтобы записаться, нажми «Принять участие». Анкету можно проверить перед отправкой, "
                "а пожелания потом можно изменить."
            )
            actions = ("Принять участие",)
        icon = "🎄" if is_santa else "📚"
        await screen(message, f"{icon} <b>{escape(event['title'])}</b>\n\n{escape(notice)}{details}",
                     actions, (EVENTS_BUTTON, HOME_BUTTON))

    async def show_news(message, state, announcement_id=None, notice="", *, intro=False):
        entry = storage.announcement(announcement_id)
        if entry is None and announcement_id is not None:
            entry = storage.announcement()
            notice = "Объявление уже удалено.\n\n"
        entry_id = entry["id"] if entry else None
        await state.set_data({"viewed_news_id": entry_id})
        rows = []
        if entry:
            navigation = tuple(label for older, label in ((True, OLDER), (False, NEWER))
                               if storage.adjacent(entry_id, older))
            if navigation:
                rows.append(navigation)
            rows.append(("Редактировать", "Удалить"))
        rows.extend([("Опубликовать объявление",), (REFRESH_BUTTON, HOME_BUTTON)])
        title = NEWS_INTRO if intro else "📢 <b>Объявления</b>"
        body = format_announcement(entry["body"]) if entry else "Пока нет объявлений."
        await screen(message, f"{title}\n\n{escape(notice)}{body}", *rows)

    @private.message(F.text.in_({
        EVENTS_BUTTON, NEWS_BUTTON, *event_buttons, REFRESH_BUTTON, HOME_BUTTON, BACK_EVENT, BACK_NEWS,
        SUGGEST_BUTTON, BACK_SUGGEST,
    }))
    async def open_section(message, state: FSMContext):
        choice = message.text
        if choice in {NEWS_BUTTON, REFRESH_BUTTON, BACK_NEWS} and message.from_user.id not in admins:
            return await message.answer("Последнее объявление доступно в главном меню.")
        data = await state.get_data()
        await state.clear()
        if choice == HOME_BUTTON:
            await show_home(message)
        elif choice == EVENTS_BUTTON:
            await screen(message, "📅 <b>Мероприятия</b>\n\nВыбери событие, чтобы узнать подробнее или записаться.",
                         *((label,) for label in event_buttons), (HOME_BUTTON,))
        elif choice in event_buttons or choice == BACK_EVENT:
            await show_event(message, state, event_buttons.get(choice, data.get("event_id", SANTA_ID)))
        elif choice in {SUGGEST_BUTTON, BACK_SUGGEST}:
            await screen(message, "💬 <b>Предложка команды</b>\n\n"
                         "Поделись идеей для класса или расскажи, что можно улучшить. "
                         "Сообщение увидит только команда. Выбери, подписывать ли его.",
                         tuple(SUGGEST_MODES), (HOME_BUTTON,))
        else:
            await show_news(message, state, data.get("entry_id") if choice == BACK_NEWS else None,
                            intro=choice == NEWS_BUTTON)

    async def begin(state, stage, action, **data):
        await state.set_data({"action": action, **data})
        await state.set_state(stage)

    @private.message(F.text.in_(SUGGEST_MODES))
    async def start_suggestion(message, state: FSMContext):
        if target_chat is None:
            return await message.answer("Предложка пока недоступна. Попробуй позже.")
        action = SUGGEST_MODES[message.text]
        await begin(state, Draft.text, action)
        privacy = ("Команда увидит только текст. Если хочешь остаться анонимным, не указывай в нём личные данные."
                   if action == "suggest_anonymous" else "Команда увидит текст и ссылку на твой профиль.")
        await screen(message, f"<b>Напиши предложение одним сообщением</b>\n\n{privacy}", (BACK_SUGGEST,))

    @private.message(F.text.in_(EVENT_ACTIONS))
    async def participation(message, state: FSMContext, bot: Bot):
        action = EVENT_ACTIONS[message.text]
        data = await state.get_data()
        event_id = (DIARY_CHECK_ID if message.text == CHECK_JOIN_BUTTON
                    else SANTA_ID if action in {"join", "edit"} else data.get("event_id", SANTA_ID))
        participant = storage.participant(message.from_user.id, event_id)
        if target_chat is None:
            return await message.answer("Запись пока недоступна. Загляни сюда чуть позже.")
        if bool(participant) == (action == "join"):
            await state.clear()
            return await show_event(message, state, event_id)
        if action == "join":
            if not await check_registration_membership(message, bot, membership_chat):
                return
            await begin(state, Draft.consent, action, event_id=event_id)
            if event_id == DIARY_CHECK_ID:
                return await screen(message, "<b>Заявка в проверяющие</b>\n\n"
                                    "Можно передать команде твоё имя из Telegram, @username (если он есть), "
                                    "Telegram ID и ссылку на профиль?",
                                    (AGREE,), (BACK_EVENT,))
            await screen(
                message, "🎁 <b>1 из 3 · Согласие</b>\n\n"
                "Можно передать организаторам твоё имя из Telegram, @username (если он есть), "
                "Telegram ID, ссылку на профиль и пожелания к подарку?",
                (AGREE,), (BACK_EVENT,),
            )
        elif action == "edit":
            await begin(state, Draft.text, action, event_id=event_id)
            await screen(message, "<b>Изменение пожеланий</b>\n\n"
                         f"Напиши новые пожелания одним сообщением.\n\n{WISHES_SPAM_NOTICE}", (BACK_EVENT,))
        else:
            await begin(state, Draft.confirm, action, event_id=event_id)
            await screen(message, "<b>Отменить участие?</b>\n\nОрганизаторы получат уведомление.",
                         (CONFIRM_ACTIONS[action],), (BACK_EVENT,))

    @private.message(Draft.consent, F.text == AGREE)
    async def consent(message, state: FSMContext):
        if (await state.get_data())["event_id"] == DIARY_CHECK_ID:
            await state.update_data(body="")
            await state.set_state(Draft.confirm)
            return await screen(message, "Подтверди, что хочешь стать проверяющим дневников.",
                                (CONFIRM_ACTIONS["join"],), (BACK_EVENT,))
        await state.set_state(Draft.text)
        await screen(
            message, "🎁 <b>2 из 3 · Пожелания</b>\n\nНапиши, какой подарок тебя порадует. "
            f"Если хочется сюрприза, выбери «На ваш вкус».\n\n{WISHES_SPAM_NOTICE}", (SURPRISE,), (BACK_EVENT,),
        )

    @private.message(F.text.in_({*NEWS_ACTIONS, OLDER, NEWER}))
    async def manage_news(message, state: FSMContext):
        if message.from_user.id not in admins:
            return await message.answer("Это действие доступно администраторам.")
        data = await state.get_data()
        entry_id = data.get("viewed_news_id")
        choice = message.text
        if choice in {OLDER, NEWER}:
            neighbor = storage.adjacent(entry_id, choice == OLDER) if entry_id is not None else None
            await state.clear()
            return await show_news(message, state, neighbor["id"] if neighbor else entry_id)
        action = NEWS_ACTIONS[choice]
        if action == "publish":
            entry_id = None
        current = storage.announcement(entry_id) if entry_id is not None else None
        if action != "publish" and current is None:
            await state.clear()
            return await show_news(message, state, entry_id)
        original = current["body"] if current else None
        if action == "delete":
            await begin(state, Draft.confirm, action, entry_id=entry_id, original=original)
            await screen(message, f"<b>Удалить объявление?</b>\n\n{format_announcement(original)}",
                         (CONFIRM_ACTIONS[action],), (BACK_NEWS,))
        else:
            await begin(state, Draft.text, action, entry_id=entry_id, original=original)
            prompt = "Напиши текст объявления." if current is None else "Напиши новый текст объявления."
            await screen(message, prompt, (BACK_NEWS,))

    @private.message(Draft.text, ~F.text.in_({*CONFIRM_ACTIONS.values(), RETRY, AGREE}))
    async def receive_text(message, state: FSMContext):
        body = (message.text or "").strip()
        if not body or len(body.encode("utf-16-le")) // 2 > MAX_TEXT:
            return await message.answer(f"Напиши текст одним сообщением. Максимум {MAX_TEXT} символов.")
        action = (await state.get_data())["action"]
        await state.update_data(body=body)
        await state.set_state(Draft.confirm)
        title = "🎁 <b>3 из 3 · Проверь анкету</b>" if action == "join" else "<b>Проверь текст</b>"
        is_admin_action = action in ADMIN_ACTIONS
        rendered = format_announcement(body) if is_admin_action else escape(body)
        back = BACK_NEWS if is_admin_action else BACK_SUGGEST if action in SUGGEST_MODES.values() else BACK_EVENT
        await screen(message, f"{title}\n\n{rendered}", (CONFIRM_ACTIONS[action],), (back,))

    @private.message(F.text.in_({*CONFIRM_ACTIONS.values(), RETRY}))
    async def confirm(message, state: FSMContext, bot: Bot):
        data = await state.get_data()
        action = data.get("action")
        expected = RETRY if data.get("retry") else CONFIRM_ACTIONS.get(action)
        if await state.get_state() != Draft.confirm.state or message.text != expected:
            return await message.answer("Сейчас подтверждать нечего. Выбери действие на панели внизу.")
        user = message.from_user
        body = data.get("body")
        if action in ADMIN_ACTIONS:
            if user.id not in admins:
                return await message.answer("Это действие доступно администраторам.")
            await state.clear()
            entry_id = data["entry_id"]
            if entry_id is not None:
                current = storage.announcement(entry_id)
                if current is None or current["body"] != data["original"]:
                    return await show_news(message, state, entry_id,
                                           notice="Объявление уже изменилось. Открой его заново.\n\n")
            storage.apply_announcement(action, entry_id, body)
            notice = {"publish": "Объявление опубликовано.", "rewrite": "Изменения сохранены.",
                      "delete": "Объявление удалено."}[action]
            return await show_news(message, state, entry_id if action == "rewrite" else None,
                                   notice=f"{notice}\n\n")
        if target_chat is None:
            return await message.answer("Отправка пока недоступна. Попробуй позже.")
        suggestion = action in SUGGEST_MODES.values()
        event_id = data.get("event_id", SANTA_ID)
        if not suggestion and bool(storage.participant(user.id, event_id)) == (action == "join"):
            await state.clear()
            return await show_event(message, state, event_id)
        if action == "join" and not await check_registration_membership(message, bot, membership_chat):
            return

        profile_url = f"https://t.me/{user.username}" if user.username else f"tg://user?id={user.id}"
        profile = f'<a href="{escape(profile_url)}">{escape(user.full_name)}</a>\nTelegram ID: {user.id}'
        if user.username:
            profile += f"\n@{escape(user.username)}"
        if suggestion:
            author = "Анонимно" if action == "suggest_anonymous" else f"С подписью\n{profile}"
            report = f"💬 <b>Предложение для команды</b>\n\n{author}\n\n{escape(body)}"
        else:
            label = "Заявка в проверяющие" if event_id == DIARY_CHECK_ID and action == "join" else APPLICATIONS[action]
            heading = f"{escape(events[event_id]['title'])} · {label}"
            report = f"{heading}\n\n{profile}" + (f"\n\nПожелания:\n{escape(body)}" if body else "")
        try:
            await deliver_to_team(bot, report)
        except TelegramAPIError as error:
            logging.warning("Ошибка отправки в группу организаторов (%s)", type(error).__name__)
            await state.update_data(retry=True)
            return await screen(message, "<b>Telegram не подтвердил отправку</b>\n\nПопробуй ещё раз.",
                                (RETRY,), (BACK_SUGGEST if suggestion else BACK_EVENT,))
        if suggestion:
            await state.clear()
            return await screen(message, "Предложение у команды. Спасибо!", (SUGGEST_BUTTON, HOME_BUTTON))
        storage.apply_participation(action, user.id, body, user.full_name, user.username, event_id)
        await state.clear()
        notice = {"join": "Анкета у организаторов. Спасибо! 🎁", "edit": "Организаторы получили новые пожелания.",
                  "cancel": "Участие отменено."}[action]
        await show_event(message, state, event_id, notice=f"{notice}\n\n")

    @private.callback_query()
    async def legacy_button(callback):
        await callback.answer("Кнопки теперь внизу. Чтобы открыть меню, отправь /start.", show_alert=True)
        if isinstance(callback.message, Message):
            try:
                await callback.message.edit_reply_markup(reply_markup=None)
            except TelegramBadRequest:
                pass

    @private.message()
    async def fallback(message):
        await message.answer("Выбери действие на панели внизу. Чтобы открыть главное меню, отправь /start.")

    return dispatcher


async def main():
    config = dotenv_values(ROOT / ".env", interpolate=False)
    token = (config.get("BOT_TOKEN") or "").strip()
    if not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise SystemExit("Укажите действительный BOT_TOKEN в файле .env.")
    try:
        target = (config.get("TARGET_CHAT_ID") or "").strip()
        target_chat = int(target) if target else None
        membership = (config.get("MEMBERSHIP_CHAT_ID") or "").strip()
        membership_chat = int(membership) if membership else None
        admins = {int(value) for value in (config.get("ADMIN_IDS") or "").split(",") if value.strip()}
        if any(chat is not None and chat >= 0 for chat in (target_chat, membership_chat)) or any(
            admin <= 0 for admin in admins
        ):
            raise ValueError
    except ValueError:
        raise SystemExit("В TARGET_CHAT_ID и MEMBERSHIP_CHAT_ID укажите отрицательные ID групп. "
                         "В ADMIN_IDS перечислите личные ID администраторов через запятую.") from None
    if not target_chat or not admins:
        logging.info("Режим настройки: TARGET_CHAT_ID и/или ADMIN_IDS не заданы. Команда /id доступна.")
    storage = Storage(ROOT / "bot.sqlite3")
    dispatcher = build_dispatcher(storage, target_chat, admins, membership_chat)
    async with Bot(token=token) as bot:
        await bot.delete_webhook()
        await dispatcher.start_polling(bot, tasks_concurrency_limit=16, close_bot_session=False,
                                       allowed_updates=dispatcher.resolve_used_update_types())


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        asyncio.run(main())
    except TelegramAPIError as error:
        raise SystemExit(f"Ошибка подключения к Telegram ({type(error).__name__}). "
                         "Проверьте токен и доступ к Telegram.") from None
