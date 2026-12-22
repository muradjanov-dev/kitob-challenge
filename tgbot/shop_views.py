"""Kitob Challenge Shop — Telegram Mini App.

Admins upload products via Django admin; users (currently gated to is_admin
for testing) browse and buy with their Kitobcha balance.

Telegram WebApp authentication: every API request must include the raw
`initData` query string from `window.Telegram.WebApp.initData` either as a
header (`X-Telegram-Init-Data`) or as a body field. We verify the HMAC and
look up the TelegramProfile by `id` from the embedded user payload.

To open the shop to all users later: remove the `is_admin` check in
`_require_authed_admin` AND switch the menu keyboard to show the WebApp
button to non-admins (see tgbot/bot/keyboards/reply.py).
"""

import hashlib
import hmac
import html as _html
import json
import secrets
from decimal import Decimal
from functools import wraps
from urllib.parse import parse_qsl

import requests
from django.conf import settings
from django.db import transaction
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from tgbot.models import (
    CHARITY_MIN_CONTRIBUTION, Payment, ShopProduct, ShopPurchase, ShopAuctionBid,
    TelegramProfile, KitobchaLedger,
)

# Smallest opening bid and smallest raise in an auction.
MIN_BID_STEP = CHARITY_MIN_CONTRIBUTION
# The same for an auction in so'm (paid from the wallet).
MIN_BID_STEP_SOM = 1000


def _bid_step(product) -> int:
    return MIN_BID_STEP_SOM if product.is_som else MIN_BID_STEP


def _wallet_of(profile) -> int:
    return int(getattr(profile, "wallet_balance", 0) or 0)


# Egasi, 2026-12-22: so'mli hamyon yashirin (services/wallet.HIDDEN) — so'mli mahsulot/auksionlar
# ro'yxatda yo'q, xarid/taklif qabul qilinmaydi, sahifaga hamyon balansi berilmaydi (null — qator
# ko'rinmaydi). Mahsulotlar bazada turadi; HIDDEN=False qilinsa qaytadi.
def _som_hidden() -> bool:
    from tgbot.services import wallet as _w
    return _w.is_live_launch() and _w.HIDDEN


def _wallet_public(profile):
    return None if _som_hidden() else _wallet_of(profile)


def _shown_products(qs):
    from tgbot.models import CURRENCY_SOM
    return qs.exclude(currency=CURRENCY_SOM) if _som_hidden() else qs


# ─────────────────────────────────────────────────────────────────────────────
# initData verification.
#
# Per https://core.telegram.org/bots/webapps#validating-data-received-via-the-mini-app,
# the secret key is HMAC_SHA256(key=b"WebAppData", msg=bot_token).
# The hash over (k=v) pairs sorted by k, joined by \n, must match the `hash`
# field.
# ─────────────────────────────────────────────────────────────────────────────
def _verify_init_data(init_data: str) -> dict | None:
    if not init_data:
        print("shop_verify: init_data empty")
        return None
    try:
        # strict_parsing=False — some Telegram clients put fields with quirky
        # encoding into initData; strict mode would raise on them.
        pairs = dict(parse_qsl(init_data, keep_blank_values=True, strict_parsing=False))
    except ValueError as e:
        print(f"shop_verify: parse_qsl failed: {e}")
        return None
    received_hash = pairs.pop("hash", None)
    if not received_hash:
        print(f"shop_verify: no hash in pairs, keys={list(pairs.keys())}")
        return None
    # Per Telegram docs: data_check_string is k=v lines sorted by k, joined by \n.
    # Values are the URL-decoded form (parse_qsl already decoded them).
    data_check_string = "\n".join(f"{k}={v}" for k, v in sorted(pairs.items()))
    secret_key = hmac.new(b"WebAppData", settings.API_TOKEN.encode(), hashlib.sha256).digest()
    computed = hmac.new(secret_key, data_check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(computed, received_hash):
        # Log enough to diagnose without leaking the bot token.
        print(
            f"shop_verify: hash mismatch. computed={computed[:12]}... "
            f"received={received_hash[:12]}... keys={sorted(pairs.keys())} "
            f"raw_len={len(init_data)}"
        )
        return None
    user_json = pairs.get("user")
    if not user_json:
        print(f"shop_verify: no user field in initData, keys={list(pairs.keys())}")
        return None
    try:
        user = json.loads(user_json)
    except json.JSONDecodeError as e:
        print(f"shop_verify: user JSON decode failed: {e}")
        return None
    if not isinstance(user, dict) or "id" not in user:
        print(f"shop_verify: user payload missing id: {user!r}")
        return None
    return user


def _read_init_data(request: HttpRequest) -> str:
    """initData may arrive via header (preferred for API calls) or as a query
    param on the initial HTML page load. We accept both."""
    return (
        request.headers.get("X-Telegram-Init-Data")
        or request.GET.get("initData")
        or ""
    )


def _resolve_profile(init_data: str) -> tuple[TelegramProfile | None, str | None]:
    """Returns (profile, error_code). error_code is None on success."""
    tg_user = _verify_init_data(init_data)
    if not tg_user:
        return None, "invalid_init_data"
    try:
        profile = TelegramProfile.objects.get(telegram_id=tg_user["id"])
    except TelegramProfile.DoesNotExist:
        return None, "profile_not_found"
    return profile, None


def _require_authed(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        init_data = _read_init_data(request)
        profile, err = _resolve_profile(init_data)
        if err:
            return JsonResponse({"ok": False, "error": err}, status=403)
        request.tg_profile = profile
        return view(request, *args, **kwargs)
    return wrapper


# Back-compat alias — earlier code (admin-only test mode) used this name.
_require_authed_admin = _require_authed


# ─────────────────────────────────────────────────────────────────────────────
# Views.
# ─────────────────────────────────────────────────────────────────────────────
def shop_index(request: HttpRequest) -> HttpResponse:
    """Single-page Mini App. The page itself doesn't require a valid initData
    (the Telegram WebApp SDK injects it client-side); the actual gate is on
    every API call. This keeps initial render fast and lets us show a friendly
    'not authorized' state instead of a 403 wall."""
    from tgbot.services import app_shell
    if app_shell.wanted(request):
        return app_shell.render_shell(request, "/shop/")
    resp = render(request, "shop/index.html", {
        "shop_currency_label": "Kitobcha",
    })
    # Telegram Desktop's embedded WebView2 caches aggressively. Force a fresh
    # fetch on every open so JS fixes ship immediately to clients that
    # already loaded the page in this session.
    resp["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
    resp["Pragma"] = "no-cache"
    return resp


def _product_payload(p: ShopProduct, request: HttpRequest) -> dict:
    img = None
    if p.image:
        try:
            img = request.build_absolute_uri(p.image.url)
        except Exception:
            img = None

    # A refunded bid (auction paused and its bids handed back) no longer counts.
    live_bids = p.auction_bids.filter(is_refunded=False)
    top_bid = live_bids.first() if p.is_auction else None
    highest_bid = top_bid.amount if top_bid else (p.min_start_bid or 100)

    from django.utils import timezone
    is_ended = bool(p.is_auction and p.auction_end_at and timezone.now() >= p.auction_end_at)

    return {
        "id": p.id,
        "name": p.name,
        "currency": p.currency,
        "description": p.description or "",
        "image_url": img,
        "price": p.price_kitobcha,
        "stock_qty": p.stock_qty,
        "is_available": p.is_available,
        "is_auction": p.is_auction,
        "min_start_bid": p.min_start_bid or 100,
        "auction_end_at": p.auction_end_at.isoformat() if p.auction_end_at else None,
        "highest_bid": highest_bid,
        "bids_count": live_bids.count() if p.is_auction else 0,
        "is_ended": is_ended,
        "grants_premium_days": p.grants_premium_days,
        "is_charity": p.is_charity,
        "charity_step": p.charity_step if p.is_charity else None,
        "charity_raised": _charity_raised(p) if p.is_charity else None,
    }


def _charity_raised(p: ShopProduct) -> int:
    from tgbot.services.charity import raised_total
    return raised_total(p.id)


def _optional_profile(request: HttpRequest):
    """The signed-in reader, or None. The product, bid board and fund
    totals are public -- only "my bid" and the balance need a session -- so a
    detail sheet opened from a browser link, or before a slow Telegram client
    has handed over initData, still loads instead of "yuklab bo'lmadi"."""
    profile, _err = _resolve_profile(_read_init_data(request))
    return profile


@csrf_exempt
@require_GET
def api_auction_details(request: HttpRequest) -> JsonResponse:
    viewer = _optional_profile(request)
    try:
        product_id = int(request.GET.get("product_id", 0))
    except (ValueError, TypeError):
        return JsonResponse({"ok": False, "error": "invalid_product_id"}, status=400)

    product = _shown_products(ShopProduct.objects.filter(id=product_id, is_active=True, is_auction=True)).first()
    if not product:
        return JsonResponse({"ok": False, "error": "auction_not_found"}, status=404)

    # Top 20 bids
    live_bids = product.auction_bids.filter(is_refunded=False)
    bids_qs = live_bids.select_related("user").order_by("-amount", "created_at")[:20]
    top_bids = []
    for idx, b in enumerate(bids_qs, 1):
        name = b.user.full_name or f"User #{b.user.telegram_id}"
        top_bids.append({
            "rank": idx,
            "user_id": b.user.id,
            "name": name,
            "amount": b.amount,
            "is_me": bool(viewer and b.user_id == viewer.id),
        })

    my_bid_obj = live_bids.filter(user=viewer).first() if viewer else None
    my_bid = my_bid_obj.amount if my_bid_obj else 0
    my_rank = None
    if my_bid_obj:
        my_rank = live_bids.filter(amount__gt=my_bid_obj.amount).count() + 1

    from django.utils import timezone
    is_ended = bool(product.auction_end_at and timezone.now() >= product.auction_end_at)

    return JsonResponse({
        "ok": True,
        "product": _product_payload(product, request),
        "top_bids": top_bids,
        "my_bid": my_bid,
        "my_rank": my_rank,
        "is_ended": is_ended,
        "balance": int(viewer.ball or 0) if viewer else None,
        "wallet_balance": _wallet_public(viewer) if viewer else None,
        "signed_in": bool(viewer),
    })


@csrf_exempt
@require_POST
@_require_authed_admin
def api_bid(request: HttpRequest) -> JsonResponse:
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"ok": False, "error": "bad_json"}, status=400)

    product_id = body.get("product_id")
    bid_amount = body.get("bid_amount")
    if not isinstance(product_id, int) or not isinstance(bid_amount, int):
        return JsonResponse({"ok": False, "error": "invalid_params"}, status=400)

    from django.utils import timezone
    now = timezone.now()

    try:
        with transaction.atomic():
            user = TelegramProfile.objects.select_for_update().get(id=request.tg_profile.id)
            product = _shown_products(ShopProduct.objects.select_for_update().filter(
                id=product_id, is_active=True, is_auction=True,
            )).first()
            if not product:
                return JsonResponse({"ok": False, "error": "auction_not_found"}, status=404)

            if product.auction_end_at and now >= product.auction_end_at:
                return JsonResponse({"ok": False, "error": "auction_ended"}, status=400)

            # Advertising slots are a Premium-only privilege. Checked here, on
            # the write path, not just hidden in the UI.
            if product.premium_only and not user.has_active_premium():
                from tgbot.services import wallet as _wallet
                return JsonResponse({
                    "ok": False,
                    "error": "premium_required",
                    "message": ("👛 Bu auksionda hamyonini bir martada 15 000 so'm va undan ko'p to'ldirgan kitobxonlar qatnasha oladi."
                                if _wallet.shown(user) else
                                "⭐️ Bu auksionda faqat imtiyozli kitobxonlar qatnasha oladi."
                                if _wallet.launched(user) else
                                "⭐️ Bu auksionda faqat Premium a'zolar qatnasha oladi."),
                }, status=403)

            step = _bid_step(product)
            min_start = max(product.min_start_bid or 0, step)
            if bid_amount < min_start:
                return JsonResponse({
                    "ok": False,
                    "error": "bid_too_low",
                    "min_required": min_start,
                }, status=400)

            # Taklif qabul qilinishidan OLDINGI yetakchi: yangi taklif uni
            # 1-o'rindan surib chiqarsa, pastda unga xabar yuboriladi.
            prev_leader_bid = (
                ShopAuctionBid.objects.filter(product=product, is_refunded=False)
                .select_related("user")
                .order_by("-amount", "created_at")
                .first()
            )

            # Get user's current existing bid if any
            existing_bid = ShopAuctionBid.objects.select_for_update().filter(
                product=product, user=user
            ).first()
            # A bid already handed back (the auction was paused) starts from zero.
            old_bid_amount = existing_bid.amount if existing_bid and not existing_bid.is_refunded else 0

            # Every Kitobcha a user puts in anywhere is at least 100 -- an
            # opening bid and each raise alike.
            if old_bid_amount and bid_amount - old_bid_amount < step:
                return JsonResponse({
                    "ok": False,
                    "error": "must_increase_bid",
                    "my_current_bid": old_bid_amount,
                    "min_step": step,
                }, status=400)

            diff = bid_amount - old_bid_amount
            user_balance = _wallet_of(user) if product.is_som else int(user.ball or 0)
            if user_balance < diff:
                return JsonResponse({
                    "ok": False,
                    "error": "insufficient_balance",
                    "balance": user_balance,
                    "needed": diff,
                }, status=400)

            if product.is_som:
                # So'm bids are held in the wallet like Kitobcha ones are held
                # in the balance: refunded when the auction is lost or called off.
                from tgbot.models import WalletTransaction
                from tgbot.services import wallet as _wallet
                _wallet.spend_locked(user, diff, WalletTransaction.KIND_SHOP, f"Auksion taklifi #{product.id}")
            else:
                # Deduct the difference from user ball
                user.ball = (user.ball or Decimal("0")) - Decimal(diff)
                user.save(update_fields=["ball"])
                KitobchaLedger.objects.create(
                    user=user, delta=-diff, reason=f"shop_auction_bid:{product.id}"
                )

            # Save / update the user's bid
            if existing_bid:
                existing_bid.amount = bid_amount
                existing_bid.is_refunded = False
                existing_bid.save(update_fields=["amount", "is_refunded", "updated_at"])
            else:
                ShopAuctionBid.objects.create(
                    product=product,
                    user=user,
                    amount=bid_amount,
                )

            new_balance = int(user.ball or 0)

            # Yangi taklif yetakchilikni tortib oldimi? Faqat shu holatda va
            # faqat boshqa odam surib chiqarilganda xabar yuboriladi.
            outbid_target = None
            if (prev_leader_bid
                    and prev_leader_bid.user_id != user.id
                    and bid_amount > prev_leader_bid.amount):
                outbid_target = (prev_leader_bid.user, prev_leader_bid.amount)
    except TelegramProfile.DoesNotExist:
        return JsonResponse({"ok": False, "error": "profile_missing"}, status=403)

    # Tranzaksiyadan TASHQARIDA: tarmoq chaqiruvi qulflarni ushlab turmasin.
    if outbid_target:
        _notify_outbid(product, outbid_target[0], outbid_target[1], bid_amount)

    return JsonResponse({
        "ok": True,
        "balance": new_balance,
        "wallet_balance": _wallet_public(user),
        "my_bid": bid_amount,
        "message": "Stavkangiz muvaffaqiyatli qabul qilindi!",
    })


def _notify_outbid(product, loser, loser_amount: int, new_amount: int) -> None:
    """1-o'rinni boy bergan ishtirokchiga darhol xabar + auksionga tugma.

    Eng muhim payt shu: odam yutayotganini bilib turib, sezdirmasdan ortda
    qolsa, auksionga qaytmaydi. Shuning uchun xabar aynan yetakchilik
    qo'ldan ketgan lahzada boradi.

    Best-effort: xato bo'lsa yutiladi -- taklif allaqachon qabul qilingan,
    xabar yuborilmagani uchun so'rov muvaffaqiyatsiz bo'lmasligi kerak.
    """
    try:
        from src.settings import WEB_DOMAIN
    except Exception:
        WEB_DOMAIN = ""

    unit = product.currency_label
    back = "mablag'ingiz hamyoningizga" if product.is_som else "Kitobchalaringiz"
    text = (
        "\u26A0\uFE0F <b>Kitob qo'lingizdan chiqyapti!</b>\n\n"
        f"\U0001F4DA <b>{_html.escape(product.name)}</b> auksionida sizdan "
        "ko'proq taklif qilishdi.\n\n"
        f"\U0001FA99 Sizning taklifingiz: <b>{loser_amount}</b> {unit}\n"
        f"\U0001F525 Hozirgi eng yuqori: <b>{new_amount}</b> {unit}\n\n"
        f"<i>Agar yutmasangiz, {back} to'liq qaytariladi. "
        "Ammo kitob boshqaga ketadi \u2014 taklifingizni oshirasizmi?</i>"
    )
    keyboard = {"inline_keyboard": [[{
        "text": "\U0001F525 Taklifni oshirish",
        "web_app": {"url": f"{WEB_DOMAIN}/shop/"},
    }]]}
    try:
        requests.post(
            f"https://api.telegram.org/bot{settings.API_TOKEN}/sendMessage",
            data={
                "chat_id": loser.telegram_id,
                "text": text,
                "parse_mode": "HTML",
                "reply_markup": json.dumps(keyboard),
            },
            timeout=8,
        )
    except Exception as e:
        print(f"_notify_outbid({loser.telegram_id}): {e}")



@csrf_exempt
@require_GET
def api_charity_details(request: HttpRequest) -> JsonResponse:
    from tgbot.services import charity
    viewer = _optional_profile(request)
    try:
        product_id = int(request.GET.get("product_id", 0))
    except (ValueError, TypeError):
        return JsonResponse({"ok": False, "error": "invalid_product_id"}, status=400)
    product = ShopProduct.objects.filter(id=product_id, is_active=True, is_charity=True).first()
    if not product:
        return JsonResponse({"ok": False, "error": "charity_not_found"}, status=404)
    return JsonResponse({
        "ok": True,
        "product": _product_payload(product, request),
        "balance": int(viewer.ball or 0) if viewer else None,
        "signed_in": bool(viewer),
        **charity.details(product, viewer.id if viewer else None),
    })


@csrf_exempt
@require_POST
@_require_authed
def api_donate(request: HttpRequest) -> JsonResponse:
    from tgbot.services import charity
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"ok": False, "error": "bad_json"}, status=400)
    product_id, amount = body.get("product_id"), body.get("amount")
    if not isinstance(product_id, int) or not isinstance(amount, int):
        return JsonResponse({"ok": False, "error": "invalid_params"}, status=400)
    try:
        result = charity.contribute(request.tg_profile.id, product_id, amount)
    except charity.CharityError as e:
        status = 404 if e.code == "charity_not_found" else 400
        return JsonResponse({"ok": False, "error": e.code, **e.extra}, status=status)
    return JsonResponse({"ok": True, **result})


@csrf_exempt
@require_GET
def api_products_public(request: HttpRequest) -> JsonResponse:
    """Catalog only, no Telegram auth -- the product list itself (name,
    price, image, stock) isn't personal data, so it doesn't need to wait on
    initData at all. This is what makes the shop page feel instant: the grid
    renders the moment this resolves, while the slower authed balance/'me'
    call (api_me) fills in the personal parts in the background. Cached
    briefly since it's now the very first thing every shop-page load hits."""
    from django.core.cache import cache

    cached = cache.get("kc_shop_products_public_v1")
    if cached is None:
        products = list(_shown_products(ShopProduct.objects.filter(is_active=True)).order_by("sort_order", "-created_at"))
        products.sort(key=lambda p: not p.is_available)
        cached = [_product_payload(p, request) for p in products]
        cache.set("kc_shop_products_public_v1", cached, 20)
    return JsonResponse({"ok": True, "products": cached})


@csrf_exempt
@require_GET
@_require_authed_admin
def api_products(request: HttpRequest) -> JsonResponse:
    products = list(_shown_products(ShopProduct.objects.filter(is_active=True)).order_by("sort_order", "-created_at"))
    # In-stock items first (admin's sort_order/-created_at order preserved within
    # each group) — sold-out items sink to the bottom instead of cluttering the top.
    products.sort(key=lambda p: not p.is_available)
    return JsonResponse({
        "ok": True,
        "products": [_product_payload(p, request) for p in products],
        "me": {
            "telegram_id": request.tg_profile.telegram_id,
            "full_name": request.tg_profile.full_name or "",
            "balance": int(request.tg_profile.ball or 0),
            "wallet_balance": _wallet_public(request.tg_profile),
            "active_theme": request.tg_profile.active_theme,
            "unlocked_themes": request.tg_profile.unlocked_themes or [],
        },
    })


@csrf_exempt
@require_GET
@_require_authed_admin
def api_me(request: HttpRequest) -> JsonResponse:
    return JsonResponse({
        "ok": True,
        "telegram_id": request.tg_profile.telegram_id,
        "full_name": request.tg_profile.full_name or "",
        "balance": int(request.tg_profile.ball or 0),
        "wallet_balance": _wallet_public(request.tg_profile),
        "active_theme": request.tg_profile.active_theme,
        "unlocked_themes": request.tg_profile.unlocked_themes or [],
    })


def _gen_purchase_code() -> str:
    """12-char uppercase base32-ish code, e.g. 'KC-7F9X-A2H4'."""
    alpha = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # avoid look-alike chars
    rnd = lambda n: "".join(secrets.choice(alpha) for _ in range(n))
    return f"KC-{rnd(4)}-{rnd(4)}"


@csrf_exempt
@require_POST
@_require_authed_admin
def api_buy(request: HttpRequest) -> JsonResponse:
    try:
        body = json.loads(request.body.decode("utf-8") or "{}")
    except json.JSONDecodeError:
        return JsonResponse({"ok": False, "error": "bad_json"}, status=400)
    product_id = body.get("product_id")
    if not isinstance(product_id, int):
        return JsonResponse({"ok": False, "error": "product_id_required"}, status=400)

    # Atomic: lock the buyer row and the product row, recheck availability,
    # decrement balance + stock, write the purchase. select_for_update keeps
    # double-spend safe under concurrent clicks.
    try:
        with transaction.atomic():
            user = TelegramProfile.objects.select_for_update().get(id=request.tg_profile.id)
            product = _shown_products(ShopProduct.objects.select_for_update().filter(
                id=product_id, is_active=True,
            )).first()
            if not product or product.is_charity or product.is_auction:
                return JsonResponse({"ok": False, "error": "product_unavailable"}, status=400)
            if product.stock_qty is not None and product.stock_qty <= 0:
                return JsonResponse({"ok": False, "error": "out_of_stock"}, status=400)
            price = product.price_kitobcha
            have = _wallet_of(user) if product.is_som else int(user.ball or 0)
            if have < price:
                return JsonResponse({
                    "ok": False, "error": "insufficient_balance",
                    "balance": have, "price": price, "currency": product.currency,
                }, status=400)

            if product.is_som:
                from tgbot.models import WalletTransaction
                from tgbot.services import wallet as _wallet
                _wallet.spend_locked(user, price, WalletTransaction.KIND_SHOP, f"Do'kon: {product.name}")
            else:
                user.ball = (user.ball or Decimal("0")) - Decimal(price)
                user.save(update_fields=["ball"])
                KitobchaLedger.objects.create(user=user, delta=-price, reason="shop_purchase")
            if product.stock_qty is not None:
                product.stock_qty = product.stock_qty - 1
                product.save(update_fields=["stock_qty"])

            # Unique code with a few retries to dodge the astronomically rare
            # collision.
            for _ in range(5):
                code = _gen_purchase_code()
                if not ShopPurchase.objects.filter(code=code).exists():
                    break
            else:
                return JsonResponse({"ok": False, "error": "code_gen_failed"}, status=500)

            purchase = ShopPurchase.objects.create(
                user=user,
                product=product,
                product_name_snapshot=product.name,
                price_at_purchase=price,
                currency=product.currency,
                code=code,
                status=ShopPurchase.STATUS_PENDING,
            )

            # Premium-granting products (e.g. "Kitob Challenge Premium — 1
            # oy") are fulfilled instantly: no admin hand-off needed, and any
            # remaining active Premium is extended rather than reset.
            premium_grant = None
            if product.grants_premium_days:
                premium_grant = Payment.grant_or_extend(user, product.grants_premium_days)
                purchase.status = ShopPurchase.STATUS_FULFILLED
                purchase.save(update_fields=["status"])
    except TelegramProfile.DoesNotExist:
        return JsonResponse({"ok": False, "error": "profile_missing"}, status=403)

    if premium_grant:
        try:
            _notify_user_of_premium_grant(user, product, premium_grant)
        except Exception as e:
            print(f"shop: premium-grant notify failed for purchase {purchase.code}: {e}")
    else:
        # Fire-and-forget admin notifications. Wrapped in try/except so a
        # Telegram API hiccup never fails the actual purchase — the user
        # already paid.
        try:
            _notify_admins_of_purchase(purchase, user)
        except Exception as e:
            print(f"shop: admin notify failed for purchase {purchase.code}: {e}")

    return JsonResponse({
        "ok": True,
        "purchase": {
            "code": purchase.code,
            "product_name": purchase.product_name_snapshot,
            "price": purchase.price_at_purchase,
            "currency": purchase.currency,
        },
        "balance": int(user.ball or 0),
        "wallet_balance": _wallet_public(user),
    })


def _notify_admins_of_purchase(purchase: ShopPurchase, buyer: TelegramProfile) -> None:
    """DM every is_admin user about a new purchase so they can hand over the
    prize. The message carries the buyer's full profile plus one-tap contact
    options so the admin can reach out immediately.
    Best-effort: failures are logged and swallowed (caller does this)."""
    admins = list(
        TelegramProfile.objects
        .filter(is_admin=True, is_blocked=False)
        .values_list("telegram_id", flat=True)
    )
    if not admins:
        return

    name = _html.escape(buyer.full_name or "Kitobxon")
    product = _html.escape(purchase.product_name_snapshot or "")

    # Full buyer profile so the admin has everything needed to deliver the prize.
    username = f"@{buyer.username}" if buyer.username else "—"
    phone = _html.escape(buyer.phone_number or "—")
    gender_label = {"male": "Erkak", "female": "Ayol"}.get(buyer.gender or "", "—")
    try:
        region_label = buyer.region.name if buyer.region else "—"
    except Exception:
        region_label = "—"
    region_label = _html.escape(region_label or "—")
    try:
        referrals_total = buyer.referrals.count()
    except Exception:
        referrals_total = 0
    balance_left = int(buyer.ball or 0)

    # Two ways to reach the buyer: a tg://user deep-link (works even with no
    # @username) and the @username itself when present.
    contact_link = f"<a href=\"tg://user?id={buyer.telegram_id}\">✍️ Xabar yozish</a>"

    text = (
        "🛒 <b>Yangi xarid!</b>\n\n"
        f"🎁 <b>Mahsulot:</b> {product}\n"
        f"💰 <b>Narx:</b> {purchase.price_at_purchase} {'so' + chr(39) + 'm (hamyondan)' if purchase.currency == 'som' else 'Kitobcha'}\n"
        f"🎫 <b>Kod:</b> <code>{purchase.code}</code>\n\n"
        f"👤 <b>Xaridor ma'lumotlari</b>\n"
        f"• Ism: <b>{name}</b>\n"
        f"• Username: {username}\n"
        f"• Telefon: {phone}\n"
        f"• Telegram ID: <code>{buyer.telegram_id}</code>\n"
        f"• Jins: {gender_label}\n"
        f"• Hudud: {region_label}\n"
        f"• Takliflar soni: {referrals_total} ta\n"
        f"• Qolgan balans: <b>{balance_left} Kitobcha</b>\n\n"
        f"📞 {contact_link} — mukofotni topshiring va admin paneldan "
        "<i>Fulfilled</i> deb belgilang."
    )
    url = f"https://api.telegram.org/bot{settings.API_TOKEN}/sendMessage"
    for admin_id in admins:
        try:
            requests.post(url, data={
                "chat_id": admin_id,
                "text": text,
                "parse_mode": "HTML",
                "disable_web_page_preview": "true",
            }, timeout=5)
        except Exception as e:
            print(f"shop: notify admin {admin_id} failed: {e}")


def _notify_user_of_premium_grant(buyer: TelegramProfile, product: ShopProduct, grant: Payment) -> None:
    """DM the buyer that their Premium-granting shop purchase was applied
    instantly — no admin hand-off needed for these, unlike ordinary prizes."""
    text = (
        "🎉 <b>Tabriklaymiz! Premium faollashtirildi!</b>\n\n"
        f"🛍 <b>{_html.escape(product.name)}</b> sotib olindi.\n"
        f"📅 Muddati: <b>{grant.start_date.strftime('%d.%m.%Y')}</b> — "
        f"<b>{grant.end_date.strftime('%d.%m.%Y')}</b>\n\n"
        "Agar avvaldan faol Premiumingiz bo'lsa, yangi kunlar shu muddatga "
        "qo'shildi — muddat qisqarmadi, faqat uzaydi.\n\n"
        "Kabinetingizni oching va barcha imkoniyatlardan bahramand bo'ling! 🚀"
    )
    requests.post(
        f"https://api.telegram.org/bot{settings.API_TOKEN}/sendMessage",
        data={"chat_id": buyer.telegram_id, "text": text, "parse_mode": "HTML"},
        timeout=5,
    )
