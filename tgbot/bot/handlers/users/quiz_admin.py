"""Quiz admin: create, list, edit, delete, launch Vizov."""
import json

from aiogram import types
from aiogram.dispatcher import FSMContext
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from asgiref.sync import sync_to_async

from tgbot.bot.loader import dp, bot
from tgbot.bot.utils import aget_user, bot_username
from tgbot.bot.states.main import QuizCreateState, QuizEditState, QuizBattleState
from tgbot.models import Quiz, QuizQuestion, QuizOption, QuizSession, QuizParticipant, TelegramProfile

def _member_note() -> str:
    """Hamyon reklamasi — so'mli hamyon yashirin bo'lsa (wallet.HIDDEN) bo'sh."""
    from tgbot.services import wallet as _w
    return "" if _w.hidden_now() else "💎 Hamyonini bir martada 15 000 so'm va undan ko'p to'ldirganlar har kuni bepul tuzadi."



# ─── helpers ──────────────────────────────────────────────────────────────────

def _is_admin(user) -> bool:
    return bool(user and getattr(user, "is_admin", False))


@sync_to_async
def _is_active_premium(user) -> bool:
    """Active Premium subscription right now."""
    from django.utils import timezone as _tz
    from tgbot.models import Payment
    if not user:
        return False
    from tgbot.services.premium import is_premium
    return is_premium(user)


async def _can_manage_quizzes(user) -> bool:
    """Either an admin or an active Premium subscriber. Each quiz handler
    additionally filters by creator=user, so a Premium user can only see
    and edit their own quizzes."""
    if _is_admin(user):
        return True
    return await _is_active_premium(user)


async def _has_ai_quiz_access(user) -> bool:
    """Admin, or anyone whose next AI quiz is free (Premium / trial window /
    unused lifetime try) or who can pay for it per question (so'm or Kitobcha) — see
    services/ai_quiz_billing.py. Distinct from _can_manage_quizzes: this
    only gates the AI-quiz feature, not manual quiz creation/management.

    It used to stop at Premium/trial/free-try, so a reader with plenty of
    Kitobcha was turned away at the button the paid path was built for."""
    from tgbot.services import ai_quiz_billing
    if _is_admin(user):
        return True
    return await sync_to_async(ai_quiz_billing.can_start)(user)


def _visible_quizzes(user):
    """Quizzes shown in 'Mening quizlarim': everyone — admins included —
    sees only the ones they personally created. (Admins can still edit/
    manage any quiz via _can_edit_quiz; this only affects the list view.)"""
    return Quiz.objects.filter(creator=user)


# Every router action that carries a target id in its callback data, grouped
# by what that id refers to. Ownership is resolved from the id back up to the
# owning quiz — several of these actions used to trust the id outright, which
# only looked safe while the router's blanket Premium gate stood in front of
# them: any Premium user could edit or delete another's quiz by crafting
# callback data. Now that quiz owners (including AI-trial users editing the
# quiz they just generated) legitimately reach the router, the check has to
# be real.
_QUIZ_ID_ACTIONS = {"v", "e", "et", "ed", "em", "eqs", "sh", "del", "dc", "viz"}
_QUESTION_ID_ACTIONS = {"qv", "qt", "qh", "qdel"}
_OPTION_ID_ACTIONS = {"optt", "optc"}
_ID_ACTIONS = _QUIZ_ID_ACTIONS | _QUESTION_ID_ACTIONS | _OPTION_ID_ACTIONS


@sync_to_async
def _owns_target(user, action: str, raw_id: str) -> bool:
    """True if `user` may act on the object `raw_id` names. Admins may act on
    anything; everyone else only on quizzes they created."""
    if _is_admin(user):
        return True
    if not user:
        return False
    try:
        oid = int(raw_id)
    except (TypeError, ValueError):
        return False
    if action in _QUIZ_ID_ACTIONS:
        return Quiz.objects.filter(id=oid, creator=user).exists()
    if action in _QUESTION_ID_ACTIONS:
        return QuizQuestion.objects.filter(id=oid, quiz__creator=user).exists()
    if action in _OPTION_ID_ACTIONS:
        return QuizOption.objects.filter(id=oid, question__quiz__creator=user).exists()
    return True


async def offer_ai_quiz_start(target_message, user, state: FSMContext):
    """Shared entry point for AI quiz creation — used by the '🤖 AI yordamida
    Quiz yaratish' button (quiz_admin callback) and the /start aiquiz deep
    link (start.py). Access: active Premium, an active trial window (see
    tasks.grant_daily_ai_quiz_trial), or — once ever — every non-Premium
    user's free lifetime try (TelegramProfile.free_ai_quiz_used)."""
    from tgbot.bot.states.main import AIQuizCreateState
    from tgbot.services import ai_quiz_billing as billing

    if billing.paused():
        await state.finish()
        await target_message.answer(billing.PAUSED_TEXT, parse_mode="HTML")
        return

    how = await sync_to_async(billing.plan)(user)
    if how == billing.PAID and not billing.can_start(user):
        await target_message.answer(
            "⭐ <b>Mablag' yetarli emas</b>\n\n"
            f"AI quiz narxi — {billing.price_text()}; eng kichik quiz ({billing.MIN_QUESTIONS} savol) — "
            f"<b>{billing.price_text(billing.price_for(billing.MIN_QUESTIONS))}</b>.\n"
            + _member_note(),
            parse_mode="HTML",
        )
        return

    await state.finish()

    kb = InlineKeyboardMarkup(row_width=5)
    kb.add(
        InlineKeyboardButton("5", callback_data="aiqz_q:5"),
        InlineKeyboardButton("10", callback_data="aiqz_q:10"),
        InlineKeyboardButton("15", callback_data="aiqz_q:15"),
        InlineKeyboardButton("20", callback_data="aiqz_q:20"),
        InlineKeyboardButton("25", callback_data="aiqz_q:25"),
    )
    intro = "🤖 <b>AI yordamida Quiz yaratish</b>\n\n"
    if how == billing.FREE_TRY:
        intro += (
            "🎁 Bu — Sizning <b>bepul sinovingiz</b>! Keyingilari — "
            f"<b>{billing.price_text()}</b>.\n\n"
        )
    elif how == billing.PAID:
        intro += (
            f"💳 Narx: <b>{billing.price_text()}</b> — o'zingiz tanlaysiz. AI ishga tushishidan "
            "oldin yechiladi, xatolik bo'lsa qaytariladi.\n\n"
        )
    intro += "Nechta savol bo'lishini xohlaysiz? Quyidagi tugmalardan birini tanlang:"
    await target_message.answer(intro, parse_mode="HTML", reply_markup=kb)
    await AIQuizCreateState.question_count.set()


@dp.callback_query_handler(lambda c: c.data == "aiquiz_start", state="*")
async def aiquiz_start_button(call: types.CallbackQuery, state: FSMContext):
    """DM-only entry point for the AI-quiz-upgrade broadcast's inline button
    (private chat, so callback_data works — the group copy of that broadcast
    uses a url deep link to /start aiquiz instead)."""
    await call.answer()
    user = await aget_user(call.from_user.id)
    if not user:
        await call.message.answer("Avval /start bosing.")
        return
    await offer_ai_quiz_start(call.message, user, state)


def _can_edit_quiz(quiz, user) -> bool:
    """Admins can manage any quiz; others only their own."""
    return bool(quiz) and (_is_admin(user) or quiz.creator_id == user.id)


def _quiz_link(code: str) -> str:
    return f"https://t.me/{bot_username()}?start=quiz_{code}"


def _quiz_list_kb(quizzes) -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=1)
    for q in quizzes:
        kb.add(InlineKeyboardButton(
            text=f"📝 {q.title} ({q.questions.count()} savol)",
            callback_data=f"qz:v:{q.id}",
        ))
    kb.add(InlineKeyboardButton(text="➕ Yangi quiz", callback_data="qz:new"))
    kb.add(InlineKeyboardButton(text="🤖 AI yordamida yaratish", callback_data="qz:ai"))
    return kb


def _quiz_view_kb(quiz, back: str = "ls") -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=2)
    shuffle_label = "🔀 Shuffle: ✅" if quiz.shuffle else "🔀 Shuffle: ❌"
    kb.row(
        InlineKeyboardButton(text="✏️ Tahrirlash", callback_data=f"qz:e:{quiz.id}"),
        InlineKeyboardButton(text=shuffle_label, callback_data=f"qz:sh:{quiz.id}"),
    )
    kb.row(InlineKeyboardButton(text="🏆 Vizov yaratish", callback_data=f"qz:viz:{quiz.id}"))
    # Share to a group: Telegram's ?startgroup flow lets the user pick a group
    # to add the bot to (or reuse an existing membership); the bot then receives
    # /start quiz_<code> from that group and spins up a group session.
    kb.row(InlineKeyboardButton(
        text="📤 Guruhga ulashish",
        url=f"https://t.me/{bot_username()}?startgroup=quiz_{quiz.link_code}",
    ))
    kb.row(InlineKeyboardButton(text="🗑 O'chirish", callback_data=f"qz:del:{quiz.id}"))
    kb.row(InlineKeyboardButton(text="« Orqaga", callback_data=f"qz:{back}"))
    return kb


def _all_quizzes_kb(quizzes, page: int, has_more: bool) -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=1)
    for q in quizzes:
        creator_label = q.creator.full_name or q.creator.username or str(q.creator.telegram_id)
        kb.add(InlineKeyboardButton(
            text=f"📝 {q.title} — {creator_label} ({q.q_count} savol, {q.solved_count} marta yechilgan)",
            callback_data=f"qz:v:{q.id}:all",
        ))
    nav_row = []
    if page > 0:
        nav_row.append(InlineKeyboardButton(text="« Oldingi", callback_data=f"qz:allp:{page - 1}"))
    if has_more:
        nav_row.append(InlineKeyboardButton(text="Keyingi »", callback_data=f"qz:allp:{page + 1}"))
    if nav_row:
        kb.row(*nav_row)
    return kb


def _quiz_edit_kb(quiz_id: int) -> InlineKeyboardMarkup:
    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        InlineKeyboardButton(text="✏️ Nomini o'zgartirish", callback_data=f"qz:et:{quiz_id}"),
        InlineKeyboardButton(text="📝 Tavsifini o'zgartirish", callback_data=f"qz:ed:{quiz_id}"),
        InlineKeyboardButton(text="⏱ Vaqtini o'zgartirish", callback_data=f"qz:em:{quiz_id}"),
        InlineKeyboardButton(text="❓ Savollarni tahrirlash", callback_data=f"qz:eqs:{quiz_id}"),
        InlineKeyboardButton(text="« Orqaga", callback_data=f"qz:v:{quiz_id}"),
    )
    return kb


async def _quiz_view_text(quiz, show_admin_info: bool = False) -> str:
    q_count = await sync_to_async(quiz.questions.count)()
    link = _quiz_link(quiz.link_code)
    text = (
        f"📝 <b>{quiz.title}</b>\n\n"
        f"📖 {quiz.description or '—'}\n\n"
        f"❓ Savollar: <b>{q_count}</b>\n"
        f"⏱ Har savol: <b>{quiz.time_per_question} soniya</b>\n"
        f"🔀 Shuffle: {'✅' if quiz.shuffle else '❌'}\n\n"
        f"🔗 Link:\n<code>{link}</code>"
    )
    if show_admin_info:
        @sync_to_async
        def _stats():
            creator = quiz.creator
            creator_label = creator.full_name or creator.username or str(creator.telegram_id)
            solved = QuizSession.objects.filter(quiz=quiz, status="finished").count()
            participants = QuizParticipant.objects.filter(
                session__quiz=quiz
            ).values("user_id").distinct().count()
            return creator_label, solved, participants

        creator_label, solved, participants = await _stats()
        text += (
            f"\n\n👤 Muallif: <b>{creator_label}</b>\n"
            f"📅 Yaratilgan: <b>{quiz.created_at.strftime('%Y-%m-%d %H:%M')}</b>\n"
            f"✅ Necha marta yechilgan: <b>{solved}</b>\n"
            f"👥 Qatnashganlar: <b>{participants}</b>"
        )
    return text


async def _safe_edit_or_send(call, text, reply_markup=None):
    """edit_text the current message, falling back to a fresh message if
    Telegram rejects the edit (too old, identical content, has media, etc).
    Prevents 'nothing happens' silent failures in the edit flow."""
    try:
        await call.message.edit_text(text, parse_mode="HTML", reply_markup=reply_markup)
    except Exception:
        try:
            await call.message.answer(text, parse_mode="HTML", reply_markup=reply_markup)
        except Exception as e:
            print(f"_safe_edit_or_send failed: {e}")


async def _render_question_view(call, q_id: int):
    """Question detail card with full edit controls: per-option text edit,
    correct-answer radio, question-text edit, hint edit, delete."""
    @sync_to_async
    def _load(qid):
        q = QuizQuestion.objects.select_related("quiz").get(id=qid)
        return q, list(q.options.all().order_by("order"))

    q, opts = await _load(q_id)
    await _safe_edit_or_send(
        call, _question_view_body(q, opts), _question_view_markup(q, opts),
    )


# ─── entry point: "📝 Quizlar" from admin panel ───────────────────────────────

async def show_quiz_list(message: types.Message, user):
    quizzes = await sync_to_async(list)(
        _visible_quizzes(user).prefetch_related("questions")
    )
    if not quizzes:
        kb = InlineKeyboardMarkup()
        kb.add(InlineKeyboardButton(text="➕ Yangi quiz yaratish", callback_data="qz:new"))
        kb.add(InlineKeyboardButton(text="🤖 AI yordamida yaratish", callback_data="qz:ai"))
        await message.answer(
            "📭 Hali quiz yo'q. Birinchisini yarating!",
            reply_markup=kb,
        )
        return
    await message.answer(
        f"📋 Sizning quizlaringiz ({len(quizzes)} ta):",
        reply_markup=_quiz_list_kb(quizzes),
    )


# ─── inline router ─────────────────────────────────────────────────────────────

@dp.callback_query_handler(lambda c: c.data and c.data.startswith("qz:"), state="*")
async def quiz_admin_router(call: types.CallbackQuery, state: FSMContext):
    user = await aget_user(call.from_user.id)
    parts = call.data.split(":")
    action = parts[1]

    # "ai" has its own, more permissive gate (trial/free-try users included —
    # see offer_ai_quiz_start) so it's checked separately, not against the
    # manual-quiz-management Premium wall below.
    if action == "ai":
        if not await _has_ai_quiz_access(user):
            from tgbot.services.ai_quiz_billing import price_text
            from tgbot.services import wallet as _wallet
            await call.answer(
                (f"🤖 AI quiz narxi — {price_text()}. Kitobchangiz yetarli emas."
                 if _wallet.hidden_for(user) else
                 f"🤖 AI quiz narxi — {price_text()}. Hamyoningizda ham, Kitobchada ham "
                 "yetarli mablag' yo'q."),
                show_alert=True,
            )
            return
        await call.answer()
        await offer_ai_quiz_start(call.message, user, state)
        return

    # Creating a brand-new MANUAL quiz from scratch stays a Premium/admin
    # perk. Everything else below is authorized either by ownership of the
    # target (see _owns_target) or by its own admin check — so a trial user
    # who just generated an AI quiz can still edit, share and delete that
    # quiz, which the post-creation message explicitly invites them to do.
    if action == "new":
        if not await _can_manage_quizzes(user):
            if int(user.ball or 0) < 1500:
                await call.answer(
                    "📝 Quiz yaratish narxi: 1500 Kitobcha (yoki 💎 Premium).\nHisobingizda yetarli emas.",
                    show_alert=True,
                )
                return
        await call.answer()
        await state.finish()
        await call.message.answer(
            "📖 <b>Quiz qaysi asardan? Asar va muallif nomini kiriting:</b>\n\n"
            "<i>Misol:</i> <code>Abdulla Qodiriy: O'tkan kunlar</code> yoki <code>Tog'ay Murod: Otamdan qolgan dalalar</code>\n\n"
            "💡 <i>Mavhum nomlar qo'ymang — aniq kitob nomi qatnashchilarga qiziqroq bo'ladi.</i>",
            parse_mode="HTML",
        )
        await QuizCreateState.title.set()
        return

    if action in _ID_ACTIONS and len(parts) > 2:
        if not await _owns_target(user, action, parts[2]):
            await call.answer("Topilmadi", show_alert=True)
            return

    # Vizov (live broadcast to every registered user) stays admin-only — it's
    # a high-volume action that non-admin Premium users shouldn't trigger.
    if action == "viz" and not _is_admin(user):
        await call.answer("Vizov yuborish faqat adminlar uchun.", show_alert=True)
        return

    # List
    if action == "ls":
        await call.answer()
        quizzes = await sync_to_async(list)(
            _visible_quizzes(user).prefetch_related("questions")
        )
        if not quizzes:
            kb = InlineKeyboardMarkup()
            kb.add(InlineKeyboardButton(text="➕ Yangi quiz", callback_data="qz:new"))
            kb.add(InlineKeyboardButton(text="🤖 AI yordamida yaratish", callback_data="qz:ai"))
            await call.message.edit_text("📭 Hali quiz yo'q.", reply_markup=kb)
            return
        try:
            await call.message.edit_text(
                f"📋 Quizlaringiz ({len(quizzes)} ta):",
                reply_markup=_quiz_list_kb(quizzes),
            )
        except Exception:
            pass

    elif action == "new":
        await call.answer()
        await state.finish()
        if not await _can_manage_quizzes(user):
            if int(user.ball or 0) < 1500:
                await call.message.answer("📝 Quiz yaratish narxi: 1500 Kitobcha (yoki 💎 Premium).\nHisobingizda yetarli emas.")
                return
        await call.message.answer(
            "📖 <b>Quiz qaysi asardan? Asar va muallif nomini kiriting:</b>\n\n"
            "<i>Misol:</i> <code>Abdulla Qodiriy: O'tkan kunlar</code> yoki <code>Tog'ay Murod: Otamdan qolgan dalalar</code>\n\n"
            "💡 <i>Mavhum nomlar qo'ymang — aniq kitob nomi qatnashchilarga qiziqroq bo'ladi.</i>",
            parse_mode="HTML",
        )
        await QuizCreateState.title.set()

    # View
    elif action == "v" and len(parts) > 2:
        await call.answer()
        quiz = await sync_to_async(Quiz.objects.select_related("creator").filter(id=parts[2]).first)()
        if not _can_edit_quiz(quiz, user):
            await call.answer("Topilmadi", show_alert=True)
            return
        back = parts[3] if len(parts) > 3 else "ls"
        text = await _quiz_view_text(quiz, show_admin_info=(back == "all"))
        try:
            await call.message.edit_text(text, parse_mode="HTML",
                                          reply_markup=_quiz_view_kb(quiz, back))
        except Exception:
            await call.message.answer(text, parse_mode="HTML",
                                       reply_markup=_quiz_view_kb(quiz, back))

    # All quizzes on the platform — site-admin only, not the creator-scoped list.
    elif action in ("all", "allp"):
        if not _is_admin(user):
            await call.answer("Barcha quizlarni ko'rish faqat adminlar uchun.", show_alert=True)
            return
        await call.answer()
        page = int(parts[2]) if action == "allp" and len(parts) > 2 else 0
        page_size = 10

        @sync_to_async
        def _load_all(page):
            from django.db.models import Count, Q
            qs = (
                Quiz.objects.select_related("creator")
                .annotate(
                    q_count=Count("questions", distinct=True),
                    solved_count=Count(
                        "sessions", filter=Q(sessions__status="finished"), distinct=True,
                    ),
                )
                .order_by("-created_at")
            )
            total = qs.count()
            items = list(qs[page * page_size: page * page_size + page_size])
            return items, total

        quizzes, total = await _load_all(page)
        has_more = (page + 1) * page_size < total
        if not quizzes:
            await _safe_edit_or_send(call, "📭 Hozircha hech qanday quiz yaratilmagan.")
            return
        await _safe_edit_or_send(
            call,
            f"🗂 <b>Barcha quizlar</b> ({total} ta)\n\nSahifa {page + 1}:",
            _all_quizzes_kb(quizzes, page, has_more),
        )

    # Edit menu
    elif action == "e" and len(parts) > 2:
        await call.answer()
        quiz_id = int(parts[2])
        await _safe_edit_or_send(
            call, "✏️ Nimani o'zgartirmoqchisiz?", _quiz_edit_kb(quiz_id),
        )

    # Edit title
    elif action == "et" and len(parts) > 2:
        await call.answer()
        await state.update_data(edit_quiz_id=int(parts[2]), edit_field="title")
        await call.message.answer("Yangi nomni kiriting:")
        await QuizEditState.title.set()

    # Edit description
    elif action == "ed" and len(parts) > 2:
        await call.answer()
        await state.update_data(edit_quiz_id=int(parts[2]), edit_field="description")
        await call.message.answer("Yangi tavsifni kiriting:")
        await QuizEditState.description.set()

    # Edit time
    elif action == "em" and len(parts) > 2:
        await call.answer()
        await state.update_data(edit_quiz_id=int(parts[2]), edit_field="time")
        await call.message.answer("Har savol necha soniya bo'lsin? (masalan: 30):")
        await QuizEditState.time.set()

    # Edit Questions List
    elif action == "eqs" and len(parts) > 2:
        await call.answer()
        quiz_id = int(parts[2])
        questions = await sync_to_async(list)(QuizQuestion.objects.filter(quiz_id=quiz_id).order_by('order'))
        kb = InlineKeyboardMarkup(row_width=1)
        for q in questions:
            kb.add(InlineKeyboardButton(text=f"❓ {q.text[:30]}...", callback_data=f"qz:qv:{q.id}"))
        kb.add(InlineKeyboardButton(text="« Orqaga", callback_data=f"qz:e:{quiz_id}"))
        await _safe_edit_or_send(call, "✏️ Qaysi savolni tahrirlaysiz?", kb)

    # Question View
    elif action == "qv" and len(parts) > 2:
        await call.answer()
        q_id = int(parts[2])
        await _render_question_view(call, q_id)

    # Edit Question Text
    elif action == "qt" and len(parts) > 2:
        await call.answer()
        q_id = int(parts[2])
        await state.update_data(edit_q_id=q_id)
        await call.message.answer("Yangi savol matnini kiriting:")
        await QuizEditState.edit_q_text.set()

    # Edit Question Hint
    elif action == "qh" and len(parts) > 2:
        await call.answer()
        q_id = int(parts[2])
        await state.update_data(edit_q_id=q_id)
        await call.message.answer(
            "Yangi maslahatni (hint) kiriting.\n"
            "<i>(Maslahatni o'chirish uchun «—» yuboring.)</i>",
            parse_mode="HTML",
        )
        await QuizEditState.edit_q_hint.set()

    # Edit an Option's text
    elif action == "optt" and len(parts) > 2:
        await call.answer()
        opt_id = int(parts[2])
        await state.update_data(edit_opt_id=opt_id)
        await call.message.answer("Variant uchun yangi matn kiriting:")
        await QuizEditState.edit_q_opts.set()

    # Mark an Option as the correct answer (radio: clears siblings)
    elif action == "optc" and len(parts) > 2:
        opt_id = int(parts[2])

        @sync_to_async
        def _set_correct():
            opt = QuizOption.objects.select_related("question").get(id=opt_id)
            QuizOption.objects.filter(question_id=opt.question_id).update(is_correct=False)
            QuizOption.objects.filter(id=opt_id).update(is_correct=True)
            return opt.question_id

        q_id = await _set_correct()
        await call.answer("✅ To'g'ri javob belgilandi")
        await _render_question_view(call, q_id)

    # Delete Question
    elif action == "qdel" and len(parts) > 2:
        q_id = int(parts[2])
        q = await sync_to_async(QuizQuestion.objects.select_related('quiz').get)(id=q_id)
        quiz_id = q.quiz_id
        await sync_to_async(q.delete)()
        await call.answer("Savol o'chirildi ✅")
        
        questions = await sync_to_async(list)(QuizQuestion.objects.filter(quiz_id=quiz_id).order_by('order'))
        kb = InlineKeyboardMarkup(row_width=1)
        for q_item in questions:
            kb.add(InlineKeyboardButton(text=f"❓ {q_item.text[:30]}...", callback_data=f"qz:qv:{q_item.id}"))
        kb.add(InlineKeyboardButton(text="« Orqaga", callback_data=f"qz:e:{quiz_id}"))
        await _safe_edit_or_send(call, "✏️ Qaysi savolni tahrirlaysiz?", kb)

    # Toggle shuffle
    elif action == "sh" and len(parts) > 2:
        quiz = await sync_to_async(Quiz.objects.filter(id=parts[2]).first)()
        if not _can_edit_quiz(quiz, user):
            await call.answer("Topilmadi", show_alert=True)
            return
        new_val = not quiz.shuffle
        await sync_to_async(Quiz.objects.filter(id=quiz.id).update)(shuffle=new_val)
        quiz.shuffle = new_val
        await call.answer("🔀 Shuffle " + ("yoqildi ✅" if new_val else "o'chirildi ❌"))
        text = await _quiz_view_text(quiz)
        try:
            await call.message.edit_text(text, parse_mode="HTML",
                                          reply_markup=_quiz_view_kb(quiz))
        except Exception:
            pass

    # Delete confirm
    elif action == "del" and len(parts) > 2:
        await call.answer()
        kb = InlineKeyboardMarkup(row_width=2)
        kb.row(
            InlineKeyboardButton(text="⚠️ Ha, o'chirish", callback_data=f"qz:dc:{parts[2]}"),
            InlineKeyboardButton(text="❌ Bekor", callback_data=f"qz:v:{parts[2]}"),
        )
        await call.message.edit_text(
            "🗑 Quizni o'chirishni tasdiqlaysizmi?\n<i>Barcha savollar ham o'chiriladi.</i>",
            parse_mode="HTML",
            reply_markup=kb,
        )

    # Delete confirmed
    elif action == "dc" and len(parts) > 2:
        quiz = await sync_to_async(Quiz.objects.filter(id=parts[2]).first)()
        if not _can_edit_quiz(quiz, user):
            await call.answer("Topilmadi", show_alert=True)
            return
        await sync_to_async(quiz.delete)()
        await call.answer("✅ O'chirildi")
        quizzes = await sync_to_async(list)(
            _visible_quizzes(user).prefetch_related("questions")
        )
        if not quizzes:
            kb = InlineKeyboardMarkup()
            kb.add(InlineKeyboardButton(text="➕ Yangi quiz", callback_data="qz:new"))
            await call.message.edit_text("📭 Hali quiz yo'q.", reply_markup=kb)
        else:
            await call.message.edit_text(
                f"📋 Quizlaringiz ({len(quizzes)} ta):",
                reply_markup=_quiz_list_kb(quizzes),
            )

    # Vizov (live battle) setup
    elif action == "viz" and len(parts) > 2:
        await call.answer()
        quiz = await sync_to_async(Quiz.objects.filter(id=parts[2]).first)()
        if not _can_edit_quiz(quiz, user):
            await call.answer("Topilmadi", show_alert=True)
            return
        q_count = await sync_to_async(quiz.questions.count)()
        if q_count == 0:
            await call.answer("Quiz bo'sh — avval savol qo'shing!", show_alert=True)
            return
        await state.update_data(vizov_quiz_id=quiz.id)
        kb = InlineKeyboardMarkup()
        kb.add(InlineKeyboardButton(text="⚡ Hozir boshlash", callback_data="qzviz:now"))
        await call.message.answer(
            f"🏆 <b>Vizov: {quiz.title}</b>\n\n"
            "Boshlanish vaqtini kiriting (masalan: <code>14:30</code>)\n"
            "yoki hozir boshlash uchun tugmani bosing:",
            parse_mode="HTML",
            reply_markup=kb,
        )
        await QuizBattleState.start_time.set()

    else:
        await call.answer()


# ─── Creation flow ─────────────────────────────────────────────────────────────

@dp.message_handler(state=QuizCreateState.title)
async def qz_got_title(message: types.Message, state: FSMContext):
    title = message.text.strip()
    if not title:
        await message.answer("Nom bo'sh bo'lmasligi kerak.")
        return
    await state.update_data(qz_title=title)
    await message.answer("📖 Quiz tavsifini kiriting (yoki — yuboring):")
    await QuizCreateState.description.set()


@dp.message_handler(state=QuizCreateState.description)
async def qz_got_desc(message: types.Message, state: FSMContext):
    user = await aget_user(message.from_user.id)
    data = await state.get_data()
    desc = message.text.strip() if message.text.strip() != "—" else ""

    @sync_to_async
    def _save():
        return Quiz.objects.create(
            creator=user,
            title=data["qz_title"],
            description=desc,
        )

    is_premium = await _can_manage_quizzes(user)
    if not is_premium:
        if int(user.ball or 0) < 1500:
            await message.answer("Sizda yetarli Kitobcha yo'q (1500 Kitobcha kerak). Amaliyot bekor qilindi.")
            await state.finish()
            return
        await sync_to_async(user.update_ball)(True, -1500)
        from tgbot.models import KitobchaLedger
        await sync_to_async(KitobchaLedger.objects.create)(user=user, delta=-1500, reason="manual_quiz_creation")

    quiz = await _save()
    await state.update_data(qz_id=quiz.id, q_count=0)
    await message.answer(
        f"✅ Quiz yaratildi.\n\n"
        f"Endi <b>1-savolni</b> kiriting:",
        parse_mode="HTML",
    )
    await QuizCreateState.q_text.set()


@dp.message_handler(state=QuizCreateState.q_text)
async def qz_got_q_text(message: types.Message, state: FSMContext):
    text = message.text.strip()
    if not text:
        await message.answer("Savol matni bo'sh bo'lmasligi kerak.")
        return
    await state.update_data(cur_q_text=text, cur_opts=[], cur_correct=None)
    await message.answer(
        f"<b>1-variant</b> matnini kiriting:",
        parse_mode="HTML",
    )
    await QuizCreateState.q_options.set()


@dp.message_handler(state=QuizCreateState.q_options)
async def qz_got_option(message: types.Message, state: FSMContext):
    data = await state.get_data()
    opts: list = data.get("cur_opts", [])

    if len(opts) >= 5:
        await message.answer("Maksimal 5 ta variant. Yuqoridagi tugmalardan birini bosing.")
        return

    opts.append(message.text.strip())
    await state.update_data(cur_opts=opts)

    # Show current options list + action buttons
    opts_text = "\n".join(f"{'ABCDE'[i]}) {o}" for i, o in enumerate(opts))
    kb = InlineKeyboardMarkup(row_width=1)
    if len(opts) < 5:
        kb.add(InlineKeyboardButton(
            text=f"➕ {len(opts)+1}-variant qo'shish", callback_data="qzc:more"
        ))
    if len(opts) >= 2:
        kb.add(InlineKeyboardButton(
            text="✅ To'g'ri javobni belgilang", callback_data="qzc:pick"
        ))

    await message.answer(
        f"<b>Variantlar:</b>\n{opts_text}",
        parse_mode="HTML",
        reply_markup=kb,
    )


@dp.callback_query_handler(lambda c: c.data == "qzc:more", state=QuizCreateState.q_options)
async def qzc_add_more(call: types.CallbackQuery, state: FSMContext):
    await call.answer()
    data = await state.get_data()
    n = len(data.get("cur_opts", [])) + 1
    await call.message.answer(f"<b>{n}-variant</b> matnini kiriting:", parse_mode="HTML")


@dp.callback_query_handler(lambda c: c.data == "qzc:pick", state=QuizCreateState.q_options)
async def qzc_pick_correct(call: types.CallbackQuery, state: FSMContext):
    await call.answer()
    data = await state.get_data()
    opts = data.get("cur_opts", [])
    kb = InlineKeyboardMarkup(row_width=1)
    for i, opt in enumerate(opts):
        kb.add(InlineKeyboardButton(
            text=f"{'ABCDE'[i]}) {opt}",
            callback_data=f"qzc:co:{i}",
        ))
    await call.message.answer(
        "✅ To'g'ri javobni tanlang:",
        reply_markup=kb,
    )


@dp.callback_query_handler(lambda c: c.data and c.data.startswith("qzc:co:"), state=QuizCreateState.q_options)
async def qzc_correct_chosen(call: types.CallbackQuery, state: FSMContext):
    await call.answer()
    idx = int(call.data.split(":")[2])
    await state.update_data(cur_correct=idx)
    await call.message.answer(
        "💡 Hint kiriting (javob topilmasa ko'rsatiladi):"
    )
    await QuizCreateState.q_hint.set()


@dp.message_handler(state=QuizCreateState.q_hint)
async def qz_got_hint(message: types.Message, state: FSMContext):
    hint = message.text.strip()
    data = await state.get_data()

    @sync_to_async
    def _save_question():
        q = QuizQuestion.objects.create(
            quiz_id=data["qz_id"],
            text=data["cur_q_text"],
            hint=hint,
            order=data.get("q_count", 0),
        )
        for i, opt_text in enumerate(data["cur_opts"]):
            QuizOption.objects.create(
                question=q,
                text=opt_text,
                is_correct=(i == data["cur_correct"]),
                order=i,
            )
        return q

    await _save_question()
    q_count = data.get("q_count", 0) + 1
    await state.update_data(q_count=q_count, cur_opts=[], cur_q_text=None, cur_correct=None)

    kb = InlineKeyboardMarkup(row_width=1)
    kb.add(
        InlineKeyboardButton(text=f"➕ {q_count+1}-savol qo'shish", callback_data="qzc:nq"),
        InlineKeyboardButton(text="✅ Tayyor", callback_data="qzc:done"),
    )
    await message.answer(
        f"✅ <b>{q_count}-savol</b> saqlandi.",
        parse_mode="HTML",
        reply_markup=kb,
    )


@dp.callback_query_handler(lambda c: c.data == "qzc:nq", state=QuizCreateState.q_hint)
async def qzc_next_question(call: types.CallbackQuery, state: FSMContext):
    await call.answer()
    data = await state.get_data()
    n = data.get("q_count", 0) + 1
    await call.message.answer(f"<b>{n}-savol</b> matnini kiriting:", parse_mode="HTML")
    await QuizCreateState.q_text.set()


@dp.callback_query_handler(lambda c: c.data == "qzc:done", state=QuizCreateState.q_hint)
async def qzc_done_questions(call: types.CallbackQuery, state: FSMContext):
    await call.answer()
    await call.message.answer("⏱ Har bir savol necha soniyalik bo'lsin? (masalan: 30):")
    await QuizCreateState.time_limit.set()


@dp.message_handler(state=QuizCreateState.time_limit)
async def qz_got_time(message: types.Message, state: FSMContext):
    try:
        secs = int(message.text.strip())
        if secs < 5 or secs > 300:
            raise ValueError
    except ValueError:
        await message.answer("Iltimos, 5–300 orasidagi sonni kiriting.")
        return

    data = await state.get_data()
    quiz = await sync_to_async(Quiz.objects.filter(id=data["qz_id"]).first)()
    if not quiz:
        await message.answer("Xatolik.")
        await state.finish()
        return

    await sync_to_async(Quiz.objects.filter(id=quiz.id).update)(time_per_question=secs)
    quiz.time_per_question = secs
    await state.finish()

    link = _quiz_link(quiz.link_code)
    q_count = await sync_to_async(quiz.questions.count)()
    await message.answer(
        f"🎉 <b>Quiz tayyor!</b>\n\n"
        f"📝 <b>{quiz.title}</b>\n"
        f"❓ {q_count} ta savol · ⏱ {secs} soniya\n\n"
        f"🔗 Link:\n<code>{link}</code>\n\n"
        f"Link orqali solo yechish yoki Vizov uchun quyidagi tugmani bosing:",
        parse_mode="HTML",
        reply_markup=_quiz_view_kb(quiz),
    )


# ─── Edit flow ─────────────────────────────────────────────────────────────────

@dp.message_handler(state=QuizEditState.title)
async def qze_got_title(message: types.Message, state: FSMContext):
    data = await state.get_data()
    await sync_to_async(Quiz.objects.filter(id=data["edit_quiz_id"]).update)(title=message.text.strip())
    await state.finish()
    await message.answer("✅ Nom yangilandi.")


@dp.message_handler(state=QuizEditState.description)
async def qze_got_desc(message: types.Message, state: FSMContext):
    data = await state.get_data()
    desc = message.text.strip() if message.text.strip() != "—" else ""
    await sync_to_async(Quiz.objects.filter(id=data["edit_quiz_id"]).update)(description=desc)
    await state.finish()
    await message.answer("✅ Tavsif yangilandi.")


@dp.message_handler(state=QuizEditState.time)
async def qze_got_time(message: types.Message, state: FSMContext):
    try:
        secs = int(message.text.strip())
        if secs < 5 or secs > 300:
            raise ValueError
    except ValueError:
        await message.answer("5–300 orasidagi son kiriting.")
        return
    data = await state.get_data()
    await sync_to_async(Quiz.objects.filter(id=data["edit_quiz_id"]).update)(time_per_question=secs)
    await state.finish()
    await message.answer(f"✅ Vaqt {secs} soniyaga yangilandi.")

def _question_view_markup(q, opts):
    kb = InlineKeyboardMarkup(row_width=2)
    for i, opt in enumerate(opts):
        letter = "ABCDE"[i] if i < 5 else "-"
        correct_label = "✅ To'g'ri" if opt.is_correct else "⚪️ To'g'ri deb belgilash"
        kb.row(
            InlineKeyboardButton(text=f"✏️ {letter} matni", callback_data=f"qz:optt:{opt.id}"),
            InlineKeyboardButton(text=correct_label, callback_data=f"qz:optc:{opt.id}"),
        )
    kb.row(InlineKeyboardButton(text="✏️ Savol matni", callback_data=f"qz:qt:{q.id}"))
    kb.row(InlineKeyboardButton(text="💡 Maslahatni o'zgartirish", callback_data=f"qz:qh:{q.id}"))
    kb.row(InlineKeyboardButton(text="🗑 Savolni o'chirish", callback_data=f"qz:qdel:{q.id}"))
    kb.row(InlineKeyboardButton(text="« Orqaga", callback_data=f"qz:eqs:{q.quiz_id}"))
    return kb


def _question_view_body(q, opts):
    text = f"❓ <b>{q.text}</b>\n\n"
    if q.hint:
        text += f"💡 Maslahat: <i>{q.hint}</i>\n\n"
    text += "Variantlar (✅ = to'g'ri javob):\n"
    for i, opt in enumerate(opts):
        mark = "✅" if opt.is_correct else "▫️"
        text += f"{mark} {'ABCDE'[i] if i < 5 else '-'}) {opt.text}\n"
    return text


@dp.message_handler(state=QuizEditState.edit_q_text)
async def qze_got_q_text(message: types.Message, state: FSMContext):
    data = await state.get_data()
    q_id = data.get("edit_q_id")
    await sync_to_async(QuizQuestion.objects.filter(id=q_id).update)(text=message.text.strip())

    @sync_to_async
    def _load(qid):
        q = QuizQuestion.objects.select_related("quiz").get(id=qid)
        return q, list(q.options.all().order_by("order"))

    q, opts = await _load(q_id)
    await state.finish()
    await message.answer(
        "✅ Savol matni yangilandi.\n\n" + _question_view_body(q, opts),
        parse_mode="HTML",
        reply_markup=_question_view_markup(q, opts),
    )


@dp.message_handler(state=QuizEditState.edit_q_hint)
async def qze_got_q_hint(message: types.Message, state: FSMContext):
    data = await state.get_data()
    q_id = data.get("edit_q_id")
    hint = message.text.strip()
    if hint == "—":
        hint = ""
    await sync_to_async(QuizQuestion.objects.filter(id=q_id).update)(hint=hint)

    @sync_to_async
    def _load(qid):
        q = QuizQuestion.objects.select_related("quiz").get(id=qid)
        return q, list(q.options.all().order_by("order"))

    q, opts = await _load(q_id)
    await state.finish()
    await message.answer(
        "✅ Maslahat yangilandi.\n\n" + _question_view_body(q, opts),
        parse_mode="HTML",
        reply_markup=_question_view_markup(q, opts),
    )


@dp.message_handler(state=QuizEditState.edit_q_opts)
async def qze_got_opt_text(message: types.Message, state: FSMContext):
    data = await state.get_data()
    opt_id = data.get("edit_opt_id")
    new_text = message.text.strip()[:500]

    @sync_to_async
    def _update_and_load(oid, txt):
        QuizOption.objects.filter(id=oid).update(text=txt)
        opt = QuizOption.objects.select_related("question__quiz").get(id=oid)
        q = opt.question
        return q, list(q.options.all().order_by("order"))

    q, opts = await _update_and_load(opt_id, new_text)
    await state.finish()
    await message.answer(
        "✅ Variant yangilandi.\n\n" + _question_view_body(q, opts),
        parse_mode="HTML",
        reply_markup=_question_view_markup(q, opts),
    )


# ─── Vizov scheduling ─────────────────────────────────────────────────────────

@dp.callback_query_handler(lambda c: c.data == "qzviz:now", state=QuizBattleState.start_time)
async def vizov_now(call: types.CallbackQuery, state: FSMContext):
    await call.answer()
    data = await state.get_data()
    await state.finish()
    await _launch_vizov(call.message, data["vizov_quiz_id"], None, call.from_user.id)


@dp.message_handler(state=QuizBattleState.start_time)
async def vizov_scheduled(message: types.Message, state: FSMContext):
    text = message.text.strip()
    data = await state.get_data()
    await state.finish()

    # Parse HH:MM
    try:
        h, m = map(int, text.split(":"))
        now = __import__('django.utils.timezone', fromlist=['timezone']).timezone.now()
        # Use Django timezone module properly
        from django.utils import timezone as tz
        today = tz.localtime(tz.now())
        from datetime import datetime as _dt
        start_dt = today.replace(hour=h, minute=m, second=0, microsecond=0)
        if start_dt <= today:
            # next day
            from datetime import timedelta
            start_dt += timedelta(days=1)
    except Exception:
        await message.answer("Noto'g'ri format. HH:MM ko'rinishida kiriting (masalan: 14:30).")
        await QuizBattleState.start_time.set()
        await state.update_data(**data)
        return

    await _launch_vizov(message, data["vizov_quiz_id"], start_dt, message.from_user.id)


async def _launch_vizov(msg, quiz_id: int, start_dt, creator_tg_id: int):
    from django.utils import timezone as tz

    creator = await aget_user(creator_tg_id)

    @sync_to_async
    def _create_session():
        quiz = Quiz.objects.get(id=quiz_id)
        import random, json as _j
        qs = list(quiz.questions.values_list("id", flat=True))
        if quiz.shuffle:
            random.shuffle(qs)
        session = QuizSession.objects.create(
            quiz=quiz,
            creator=creator,
            chat_id=creator.telegram_id,
            status='waiting',
            scheduled_start=start_dt,
            question_order=_j.dumps(qs),
            is_group=False,
        )
        return session, quiz

    session, quiz = await _create_session()

    time_label = (
        "hozir boshlanadi ⚡"
        if start_dt is None
        else f"boshlanadi: <b>{start_dt.strftime('%H:%M')}</b>"
    )

    join_kb = InlineKeyboardMarkup()
    join_kb.add(InlineKeyboardButton(
        text="🎮 Qatnashish",
        callback_data=f"qjoin:{session.id}",
    ))

    # Broadcast join invite to all registered users
    from tgbot.tasks import broadcast_vizov_invite
    broadcast_vizov_invite.delay(
        session_id=session.id,
        quiz_title=quiz.title,
        quiz_desc=quiz.description,
        q_count=quiz.questions.count(),
        time_secs=quiz.time_per_question,
        time_label=time_label,
    )

    await msg.answer(
        f"✅ <b>Vizov yaratildi!</b>\n\n"
        f"📖 <b>{quiz.title}</b>\n"
        f"📤 Barcha foydalanuvchilarga taklif yuborilmoqda...\n\n"
        f"⏰ {time_label.replace('<b>', '').replace('</b>', '')}\n\n"
        f"Siz ham quyidagi tugma orqali qatnashishingiz mumkin 👇",
        parse_mode="HTML",
        reply_markup=join_kb,
    )

    if start_dt is None:
        from tgbot.tasks import quiz_start_session
        quiz_start_session.apply_async((session.id,), countdown=30)
    else:
        from django.utils import timezone as tz
        delay = max(0, int((start_dt - tz.now()).total_seconds()))
        from tgbot.tasks import quiz_start_session
        quiz_start_session.apply_async((session.id,), countdown=delay)
