from datetime import date, timedelta
from io import BytesIO
import json
import os
import random
import ssl
import threading
import time
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo

try:
    import certifi
except ImportError:
    certifi = None

import openpyxl
from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.models import User
from django.core.mail import send_mail
from django.db.models import Count, Q
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.html import escape
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.text import slugify

from .models import (
    Category,
    CustomerProfile,
    Order,
    OrderItem,
    Product,
    ProductImage,
    ProductVariant,
    PromoBanner,
    StoreSetting,
)

FREE_DELIVERY_THRESHOLD = 99
DEFAULT_DELIVERY_FEE = 15

OTP_RESEND_COOLDOWN_SECONDS = 60
OTP_MAX_REQUESTS_PER_WINDOW = 4
OTP_REQUEST_WINDOW_SECONDS = 1200  # 20 minutes
OTP_MAX_WRONG_ATTEMPTS = 5


def _delete_file_if_unused(
    file_name,
    storage=None,
    exclude_product_id=None,
    exclude_gallery_id=None,
    exclude_banner_id=None,
):
    if not file_name:
        return

    prod_qs = Product.objects.filter(image=file_name)
    if exclude_product_id is not None:
        prod_qs = prod_qs.exclude(id=exclude_product_id)

    gal_qs = ProductImage.objects.filter(image=file_name)
    if exclude_gallery_id is not None:
        gal_qs = gal_qs.exclude(id=exclude_gallery_id)

    banner_qs = PromoBanner.objects.filter(image=file_name)
    if exclude_banner_id is not None:
        banner_qs = banner_qs.exclude(id=exclude_banner_id)

    if prod_qs.exists() or gal_qs.exists() or banner_qs.exists():
        return

    active_storage = storage or Product._meta.get_field('image').storage
    try:
        if active_storage and active_storage.exists(file_name):
            active_storage.delete(file_name)
            return
    except Exception:
        pass

    if getattr(settings, 'MEDIA_ROOT', None):
        full_path = os.path.join(settings.MEDIA_ROOT, file_name)
        if os.path.isfile(full_path):
            try:
                os.remove(full_path)
            except OSError:
                pass


def _get_store_setting():
    setting_obj = StoreSetting.objects.order_by('id').first()
    if not setting_obj:
        setting_obj = StoreSetting.objects.create(show_promo_strip=True, banner_interval_seconds=4)
    return setting_obj


def _calculate_delivery(item_total):
    if item_total <= 0:
        return 0, 0
    if FREE_DELIVERY_THRESHOLD <= 0 or item_total >= FREE_DELIVERY_THRESHOLD:
        return 0, 0
    amount_short = FREE_DELIVERY_THRESHOLD - item_total
    return DEFAULT_DELIVERY_FEE, amount_short


def _run_in_background(func, *args, **kwargs):
    def _worker():
        try:
            func(*args, **kwargs)
        except Exception as e:
            print(f"BG ERROR ({func.__name__}): {e}", flush=True)

    threading.Thread(target=_worker, daemon=True).start()


def _build_order_email_snapshot(order):
    ist_now = timezone.now().astimezone(ZoneInfo('Asia/Kolkata'))
    time_str = ist_now.strftime('%d %b %Y, %I:%M %p')
    customer_name = (
        order.full_name
        or (order.user.first_name if order.user else '')
        or 'Customer'
    ).strip()
    recipient_email = (order.user.email if order.user and order.user.email else '').strip()

    items_data = [
        {
            'product_name': it.product_name,
            'variant_label': it.variant_label,
            'qty': it.qty,
            'subtotal': it.subtotal,
        }
        for it in order.items.all()
    ]

    return {
        'order_id': order.id,
        'status': order.status,
        'customer_name': customer_name,
        'mobile_no': order.mobile_no,
        'address': order.address or '',
        'item_total': order.item_total,
        'delivery_fee': order.delivery_fee,
        'total_amount': order.total_amount,
        'recipient_email': recipient_email,
        'time_str': time_str,
        'items': items_data,
    }


def _send_order_status_email_from_snapshot(snap, event_type='placed'):
    recipient_email = (snap.get('recipient_email') or '').strip()
    if not recipient_email:
        return False

    customer_name = snap.get('customer_name') or 'Customer'
    safe_name = escape(customer_name)
    safe_address = escape(snap.get('address') or '')
    time_str = snap.get('time_str') or ''
    order_id = snap.get('order_id')

    status_meta = {
        'placed': {
            'subject': f'QuickMart - Order #{order_id} Confirmed / Placed',
            'badge_bg': '#16a34a',
            'badge_text': 'ORDER PLACED',
            'headline': f'आपका ऑर्डर <strong>#{order_id}</strong> सफलतापूर्वक प्राप्त हो गया है!',
            'note': 'हमारी टीम आपके ऑर्डर की तैयारी कर रही है। जैसे ही स्थिति बदलेगी, आपको अपडेट मिल जाएगा।',
        },
        'Confirmed': {
            'subject': f'QuickMart - Order #{order_id} Confirmed',
            'badge_bg': '#2563eb',
            'badge_text': 'CONFIRMED',
            'headline': f'आपका ऑर्डर <strong>#{order_id}</strong> कन्फर्म हो गया है।',
            'note': 'आपका सामान पैक किया जा रहा है और जल्द ही डिस्पैच के लिए तैयार होगा।',
        },
        'Out for Delivery': {
            'subject': f'QuickMart - Order #{order_id} Out for Delivery',
            'badge_bg': '#d97706',
            'badge_text': 'OUT FOR DELIVERY',
            'headline': f'आपका ऑर्डर <strong>#{order_id}</strong> डिलीवरी के लिए निकल चुका है!',
            'note': 'कृपया अपना फ़ोन और पता उपलब्ध रखें ताकि डिलीवरी आसानी से हो सके।',
        },
        'Delivered': {
            'subject': f'QuickMart - Order #{order_id} Delivered',
            'badge_bg': '#0c831f',
            'badge_text': 'DELIVERED',
            'headline': f'आपका ऑर्डर <strong>#{order_id}</strong> सफलतापूर्वक डिलीवर हो गया है!',
            'note': 'QuickMart से खरीदारी करने के लिए धन्यवाद। ताज़ी सब्ज़ियों और ज़रूरी सामान के लिए फिर जुड़ें!',
        },
    }

    meta = status_meta.get(event_type)
    if not meta:
        return False

    item_lines_plain = []
    item_rows_html = []
    for it in snap.get('items', []):
        item_lines_plain.append(
            f"- {it['product_name']} ({it['variant_label']}) x {it['qty']} = ₹{it['subtotal']}"
        )
        item_rows_html.append(
            f"<tr>"
            f"<td style='padding:6px 4px; border-bottom:1px solid #f1f5f9; font-size:13px; color:#111827;'>"
            f"{escape(it['product_name'])} <span style='color:#6b7280;'>({escape(it['variant_label'])})</span> &times; {it['qty']}"
            f"</td>"
            f"<td style='padding:6px 4px; border-bottom:1px solid #f1f5f9; font-size:13px; font-weight:700; color:#111827; text-align:right;'>"
            f"₹{it['subtotal']}"
            f"</td>"
            f"</tr>"
        )

    delivery_fee = snap.get('delivery_fee', 0)
    delivery_label = "FREE" if delivery_fee == 0 else f"₹{delivery_fee}"

    plain_message = (
        f"नमस्ते {customer_name},\n\n"
        f"Order #{order_id} | Status: {snap.get('status')} ({meta['badge_text']})\n"
        f"Items:\n" + ("\n".join(item_lines_plain) if item_lines_plain else "Items summary attached in order.") + "\n\n"
        f"Item Total: ₹{snap.get('item_total')}\n"
        f"Delivery Fee: {delivery_label}\n"
        f"Total Amount: ₹{snap.get('total_amount')}\n"
        f"Address: {snap.get('address')}\n"
        f"Updated at: {time_str}\n\n"
        f"धन्यवाद,\nQuickMart Team"
    )

    items_table_html = ""
    if item_rows_html:
        items_table_html = (
            "<table style='width:100%; border-collapse:collapse; margin:12px 0 14px;'>"
            + "".join(item_rows_html)
            + "</table>"
        )

    html_message = f"""
    <div style="background-color:#f4f6f8; padding:22px 12px; font-family:Arial, sans-serif;">
        <div style="max-width:460px; margin:0 auto; background:#ffffff; border:1px solid #e5e7eb; border-radius:16px; padding:24px 20px; box-shadow:0 4px 14px rgba(0,0,0,0.06);">
            <div style="text-align:center; font-size:21px; font-weight:900; color:#0c831f; margin-bottom:12px;">
                QuickMart &#128722;
            </div>

            <div style="text-align:center; margin-bottom:16px;">
                <span style="display:inline-block; background:{meta['badge_bg']}; color:#ffffff; font-size:11px; font-weight:800; letter-spacing:0.8px; padding:5px 12px; border-radius:999px;">
                    {meta['badge_text']} &bull; ORDER #{order_id}
                </span>
            </div>

            <p style="font-size:14.5px; color:#111827; margin:0 0 10px;">
                नमस्ते <strong>{safe_name}</strong>,
            </p>

            <p style="font-size:14px; color:#1f2937; line-height:1.5; margin:0 0 10px;">
                {meta['headline']}
            </p>

            {items_table_html}

            <div style="background:#f8fafc; border:1px solid #e2e8f0; border-radius:10px; padding:10px 12px; font-size:13px; color:#334155; margin-bottom:14px;">
                <div style="display:flex; justify-content:space-between; margin-bottom:4px;">
                    <span>Items Total:</span>
                    <strong>₹{snap.get('item_total')}</strong>
                </div>
                <div style="display:flex; justify-content:space-between; margin-bottom:6px;">
                    <span>Delivery Fee:</span>
                    <strong>{delivery_label}</strong>
                </div>
                <div style="border-top:1px dashed #cbd5e1; padding-top:6px; font-size:14px; color:#0f172a;">
                    <strong>Total Payable: ₹{snap.get('total_amount')}</strong>
                </div>
                <div style="margin-top:8px; font-size:12px; color:#475569; line-height:1.4;">
                    <strong>Delivery Address:</strong> {safe_address}
                </div>
            </div>

            <p style="font-size:12.5px; color:#374151; line-height:1.5; margin:0 0 16px;">
                {meta['note']}<br>
                <span style="color:#6b7280;">समय: <strong>{time_str}</strong></span>
            </p>

            <div style="border-top:1px solid #e5e7eb; padding-top:12px; text-align:center; font-size:12.5px; color:#6b7280;">
                धन्यवाद, <strong style="color:#374151;">QuickMart Team</strong>
            </div>
        </div>
    </div>
    """

    try:
        send_mail(
            subject=meta['subject'],
            message=plain_message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[recipient_email],
            fail_silently=False,
            html_message=html_message,
        )
        return True
    except Exception as e:
        print(f"CUSTOMER EMAIL ERROR: {e}", flush=True)
        return False


def _send_admin_new_order_alert_from_snapshot(snap):
    raw_recipients = getattr(settings, 'STORE_ALERT_EMAILS', None)
    if isinstance(raw_recipients, (list, tuple, set)):
        recipient_list = [str(e).strip() for e in raw_recipients if str(e).strip()]
    elif isinstance(raw_recipients, str) and raw_recipients.strip():
        recipient_list = [e.strip() for e in raw_recipients.split(',') if e.strip()]
    else:
        fallback = (
            getattr(settings, 'STORE_ALERT_EMAIL', '')
            or getattr(settings, 'GMAIL_USER', '')
        ).strip()
        recipient_list = [fallback] if fallback else []

    if not recipient_list:
        return False

    items_summary = "\n".join(
        f"- {it['product_name']} ({it['variant_label']}) x {it['qty']} = ₹{it['subtotal']}"
        for it in snap.get('items', [])
    )

    order_id = snap.get('order_id')
    subject = f"QuickMart Alert: New Order #{order_id} (₹{snap.get('total_amount')})"
    message = (
        f"Naya Order Prapt Hua Hai!\n\n"
        f"Order ID: #{order_id}\n"
        f"Customer: {snap.get('customer_name')} ({snap.get('mobile_no')})\n"
        f"Total Amount: ₹{snap.get('total_amount')}\n"
        f"Address: {snap.get('address')}\n"
        f"Time: {snap.get('time_str')}\n\n"
        f"Items:\n{items_summary}"
    )

    try:
        send_mail(
            subject=subject,
            message=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=recipient_list,
            fail_silently=False,
        )
        return True
    except Exception as e:
        print(f"ADMIN EMAIL ERROR: {e}", flush=True)
        return False


def _send_telegram_new_order_alert_from_snapshot(snap):
    token = (getattr(settings, 'TELEGRAM_BOT_TOKEN', '') or '').strip()
    chat_id = (getattr(settings, 'TELEGRAM_CHAT_ID', '') or '').strip()
    if not token or not chat_id:
        return False

    items_summary = "\n".join(
        f"• {it['product_name']} ({it['variant_label']}) x {it['qty']} = ₹{it['subtotal']}"
        for it in snap.get('items', [])
    )

    text = (
        f"🛒 QuickMart — Naya Order #{snap.get('order_id')}\n"
        f"👤 Customer: {snap.get('customer_name')} ({snap.get('mobile_no')})\n"
        f"💰 Total Amount: ₹{snap.get('total_amount')}\n"
        f"📍 Address: {snap.get('address')}\n"
        f"🕒 Time: {snap.get('time_str')}\n\n"
        f"Items:\n{items_summary}"
    )

    url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = urllib.parse.urlencode({
        'chat_id': chat_id,
        'text': text,
    }).encode('utf-8')

    verify_ssl = getattr(settings, 'TELEGRAM_SSL_VERIFY', True)
    if verify_ssl:
        ssl_ctx = (
            ssl.create_default_context(cafile=certifi.where())
            if certifi is not None
            else ssl.create_default_context()
        )
    else:
        ssl_ctx = ssl._create_unverified_context()

    try:
        req = urllib.request.Request(url, data=payload, method='POST')
        with urllib.request.urlopen(req, timeout=10, context=ssl_ctx) as resp:
            data = json.loads(resp.read().decode('utf-8'))
            return bool(data.get('ok'))
    except Exception as e:
        print(f"TELEGRAM ERROR: {e}", flush=True)
        return False


def _send_order_status_email(order, event_type='placed'):
    return _send_order_status_email_from_snapshot(
        _build_order_email_snapshot(order),
        event_type=event_type,
    )


def _send_admin_new_order_alert(order):
    return _send_admin_new_order_alert_from_snapshot(_build_order_email_snapshot(order))


def _get_cart_summary(cart):
    variants = ProductVariant.objects.select_related('product').filter(
        id__in=cart.keys(),
        product__is_available=True,
    )
    total_items = 0
    total_amount = 0
    total_savings = 0
    items = []

    for v in variants:
        qty = cart.get(str(v.id), 0)
        if qty <= 0:
            continue
        subtotal = v.price * qty
        saving = (v.mrp - v.price) * qty if (v.mrp and v.mrp > v.price) else 0

        items.append({
            'variant': v,
            'product': v.product,
            'qty': qty,
            'subtotal': subtotal,
            'saving': saving,
        })
        total_items += qty
        total_amount += subtotal
        total_savings += saving

    return items, total_items, total_amount, total_savings


def _validate_and_clean_cart(request):
    cart = request.session.get('cart', {})
    if not cart:
        return [], 0, 0, 0, []

    variants_map = {
        str(v.id): v
        for v in ProductVariant.objects.select_related('product').filter(id__in=cart.keys())
    }

    cleaned_cart = {}
    removed_messages = []
    changed = False

    for vid, raw_qty in list(cart.items()):
        try:
            qty = int(raw_qty)
        except (TypeError, ValueError):
            changed = True
            continue

        if qty <= 0:
            changed = True
            continue

        variant = variants_map.get(str(vid))
        if not variant:
            removed_messages.append("Ek selected pack ab catalog mein uplabdh nahi hai (cart se hataya gaya).")
            changed = True
            continue

        if not variant.product.is_available:
            removed_messages.append(
                f"'{variant.product.name} ({variant.label})' abhi Out of Stock ho gaya hai (cart se hataya gaya)."
            )
            changed = True
            continue

        cleaned_cart[str(vid)] = qty

    if changed:
        request.session['cart'] = cleaned_cart

    items, total_items, total_amount, total_savings = _get_cart_summary(cleaned_cart)
    return items, total_items, total_amount, total_savings, removed_messages


def store_home(request, category_slug=None):
    categories = Category.objects.all()
    selected_category = None
    products = Product.objects.filter(is_available=True).prefetch_related('variants')
    search_query = request.GET.get('q', '').strip()

    if category_slug:
        selected_category = get_object_or_404(Category, slug=category_slug)
        products = products.filter(category=selected_category)

    if search_query:
        products = products.filter(name__icontains=search_query)

    selected_pack_id = request.GET.get('pack')
    product_cards = []
    for prod in products:
        variant_list = list(prod.variants.all())
        if not variant_list:
            continue
        active_variant = variant_list[0]
        if selected_pack_id:
            for v in variant_list:
                if str(v.id) == str(selected_pack_id):
                    active_variant = v
                    break
        product_cards.append({
            'product': prod,
            'variants': variant_list,
            'active_variant': active_variant,
        })

    cart = request.session.get('cart', {})
    _, total_items, total_amount, total_savings = _get_cart_summary(cart)

    customer_first_name = ''
    if request.user.is_authenticated:
        profile = CustomerProfile.objects.filter(user=request.user).first()
        full_name = (
            profile.full_name
            if profile and profile.full_name
            else (request.user.first_name or request.user.username)
        ).strip()
        customer_first_name = full_name.split()[0] if full_name else request.user.username

    store_setting = _get_store_setting()
    promo_banners = (
        list(PromoBanner.objects.filter(is_active=True))
        if store_setting.show_promo_strip
        else []
    )
    banner_interval_seconds = max(1, min(60, int(store_setting.banner_interval_seconds or 4)))

    context = {
        'categories': categories,
        'selected_category': selected_category,
        'product_cards': product_cards,
        'search_query': search_query,
        'cart': cart,
        'total_items': total_items,
        'total_amount': total_amount,
        'total_savings': total_savings,
        'customer_first_name': customer_first_name,
        'promo_banners': promo_banners,
        'banner_interval_ms': banner_interval_seconds * 1000,
        'store_setting': store_setting,
    }
    return render(request, 'store/home.html', context)


def update_cart(request, variant_id, action):
    cart = request.session.get('cart', {})
    vid = str(variant_id)

    if action == 'add':
        variant = ProductVariant.objects.select_related('product').filter(id=variant_id).first()
        if not variant or not variant.product.is_available:
            if vid in cart:
                del cart[vid]
                request.session['cart'] = cart
            messages.error(request, 'Yeh item abhi Out of Stock hai.')
            return redirect(request.META.get('HTTP_REFERER', 'store_home'))
        cart[vid] = cart.get(vid, 0) + 1
    elif action == 'remove':
        if vid in cart:
            if cart[vid] > 1:
                cart[vid] -= 1
            else:
                del cart[vid]

    request.session['cart'] = cart
    return redirect(request.META.get('HTTP_REFERER', 'store_home'))


def signup_view(request):
    if request.user.is_authenticated:
        return redirect('store_home')

    if request.method == 'POST':
        full_name = request.POST.get('full_name', '').strip()
        mobile_no = request.POST.get('mobile_no', '').strip()
        email = request.POST.get('email', '').strip().lower()
        password = request.POST.get('password', '').strip()
        confirm_password = request.POST.get('confirm_password', '').strip()

        if not full_name or not mobile_no or not password or not confirm_password:
            messages.error(request, 'Sabhi fields (Name, Mobile, Password, Re-password) bharna zaroori hai.')
            return render(request, 'store/signup.html')

        if password != confirm_password:
            messages.error(request, 'Password aur Re-enter Password match nahi kar rahe hain.')
            return render(request, 'store/signup.html')

        if CustomerProfile.objects.filter(mobile_no=mobile_no).exists() or User.objects.filter(username=mobile_no).exists():
            messages.error(request, 'Yeh mobile number pehle se registered hai. Kripya Login karein.')
            return render(request, 'store/signup.html')

        if email and User.objects.filter(email__iexact=email).exists():
            messages.error(request, 'Yeh Gmail ID pehle se kisi account se judi hai.')
            return render(request, 'store/signup.html')

        user = User.objects.create_user(username=mobile_no, email=email, password=password)
        first_part = full_name.split()[0]
        user.first_name = first_part
        user.save()

        CustomerProfile.objects.create(
            user=user,
            full_name=full_name,
            mobile_no=mobile_no,
        )

        login(request, user)
        messages.success(request, f'Swagat hai, {full_name}!')
        return redirect('store_home')

    return render(request, 'store/signup.html')

def login_view(request):
    if request.user.is_authenticated:
        return redirect('store_home')

    next_url = request.POST.get('next') or request.GET.get('next') or ''

    if request.method == 'POST':
        mobile_no = request.POST.get('mobile_no', '').strip()
        password = request.POST.get('password', '').strip()

        user = authenticate(request, username=mobile_no, password=password)
        if user is not None:
            login(request, user)
            if next_url and url_has_allowed_host_and_scheme(next_url, allowed_hosts={request.get_host()}):
                return redirect(next_url)
            return redirect('store_home')

        messages.error(request, 'Galat mobile number ya password hai.')

    return render(request, 'store/login.html', {'next': next_url})


def logout_view(request):
    logout(request)
    return redirect('store_home')


def forgot_password_view(request):
    if request.user.is_authenticated:
        return redirect('store_home')

    now = time.time()
    req_history = [
        ts for ts in request.session.get('otp_request_timestamps', [])
        if (now - ts) < OTP_REQUEST_WINDOW_SECONDS
    ]
    request.session['otp_request_timestamps'] = req_history

    existing_otp = request.session.get('reset_otp_data') or {}
    last_sent_at = existing_otp.get('last_sent_at', 0)

    if request.method == 'POST':
        if len(req_history) >= OTP_MAX_REQUESTS_PER_WINDOW:
            messages.error(
                request,
                'Aapne kuch hi samay mein bahut zyada OTP request kar li hain. Kripya 20 minute baad try karein.'
            )
            return render(request, 'store/forgot_password.html')

        if last_sent_at and (now - last_sent_at) < OTP_RESEND_COOLDOWN_SECONDS:
            wait_sec = int(OTP_RESEND_COOLDOWN_SECONDS - (now - last_sent_at)) + 1
            messages.error(
                request,
                f'Kripya naya OTP maangne se pehle {wait_sec} second aur intezar karein.'
            )
            return render(request, 'store/forgot_password.html')

        email = request.POST.get('email', '').strip().lower()
        user = User.objects.filter(email__iexact=email).first()

        if not user:
            messages.error(request, 'Is Gmail ID se koi account registered nahi hai.')
            return render(request, 'store/forgot_password.html')

        otp = str(random.randint(100000, 999999))
        request.session['reset_otp_data'] = {
            'user_id': user.id,
            'email': user.email,
            'otp': otp,
            'expires_at': now + 600,
            'last_sent_at': now,
            'wrong_attempts': 0,
        }

        profile = CustomerProfile.objects.filter(user=user).first()
        display_name = (
            profile.full_name
            if profile and profile.full_name
            else (user.first_name or user.username)
        ).strip()
        safe_name = escape(display_name)
        ist_now = timezone.now().astimezone(ZoneInfo('Asia/Kolkata'))
        sent_time_str = ist_now.strftime('%d %b %Y, %I:%M %p')

        plain_message = (
            f"नमस्ते {display_name},\n\n"
            f"QuickMart में आपका स्वागत है! आपके अकाउंट का पासवर्ड रीसेट करने का OTP नीचे दिया गया है:\n\n"
            f"{otp}\n\n"
            f"यह OTP {sent_time_str} पर भेजा गया है और केवल 10 मिनट के लिए मान्य है। कृपया इसे किसी के साथ शेयर न करें।\n\n"
            f"धन्यवाद,\n"
            f"QuickMart Team"
        )

        html_message = f"""
        <div style="background-color:#f4f6f8; padding:24px 12px; font-family:Arial, sans-serif;">
            <div style="max-width:440px; margin:0 auto; background:#ffffff; border:1px solid #e5e7eb; border-radius:16px; padding:26px 22px; box-shadow:0 4px 14px rgba(0,0,0,0.06);">
                <div style="text-align:center; font-size:22px; font-weight:900; color:#0c831f; margin-bottom:20px;">
                    QuickMart &#128722;
                </div>

                <p style="font-size:15px; color:#111827; margin:0 0 12px;">
                    नमस्ते <strong>{safe_name}</strong>,
                </p>

                <p style="font-size:14.5px; color:#374151; line-height:1.55; margin:0 0 20px;">
                    QuickMart में आपका स्वागत है! आपके अकाउंट का पासवर्ड रीसेट करने का OTP नीचे दिया गया है:
                </p>

                <div style="background:#38d36b; color:#0b1f12; font-size:30px; font-weight:900; letter-spacing:6px; text-align:center; padding:14px 16px; border-radius:12px; margin:0 0 20px;">
                    {otp}
                </div>

                <p style="font-size:13.5px; color:#374151; line-height:1.55; margin:0 0 22px;">
                    यह OTP <strong>{sent_time_str}</strong> पर भेजा गया है और केवल <strong>10 मिनट</strong> के लिए मान्य है। कृपया इसे किसी के साथ शेयर न करें।
                </p>

                <div style="border-top:1px solid #e5e7eb; padding-top:14px; text-align:center; font-size:13px; color:#6b7280; line-height:1.5;">
                    धन्यवाद,<br>
                    <strong style="color:#374151;">QuickMart Team</strong>
                </div>
            </div>
        </div>
        """

        try:
            send_mail(
                subject=f'QuickMart - Password Reset OTP: {otp}',
                message=plain_message,
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[user.email],
                fail_silently=False,
                html_message=html_message,
            )
            req_history.append(now)
            request.session['otp_request_timestamps'] = req_history
            messages.success(request, f'OTP aapki Gmail ID ({user.email}) par bhej diya gaya hai.')
            return redirect('verify_reset_otp')
        except Exception as e:
            messages.error(request, f'Email bhejne mein samasya aayi: {e}')

    return render(request, 'store/forgot_password.html')


def verify_reset_otp_view(request):
    if request.user.is_authenticated:
        return redirect('store_home')

    otp_data = request.session.get('reset_otp_data')
    if not otp_data:
        messages.error(request, 'Pehle apni Gmail ID darj karke OTP mangwayein.')
        return redirect('forgot_password')

    if request.method == 'POST':
        entered_otp = request.POST.get('otp', '').strip()
        new_password = request.POST.get('new_password', '').strip()
        confirm_password = request.POST.get('confirm_password', '').strip()

        if time.time() > otp_data.get('expires_at', 0):
            del request.session['reset_otp_data']
            messages.error(request, 'OTP expire ho gaya hai. Kripya dobara OTP mangwayein.')
            return redirect('forgot_password')

        if entered_otp != otp_data.get('otp'):
            wrong_count = int(otp_data.get('wrong_attempts', 0)) + 1
            if wrong_count >= OTP_MAX_WRONG_ATTEMPTS:
                del request.session['reset_otp_data']
                messages.error(
                    request,
                    'Aapne 5 baar galat OTP daala hai. Suraksha ke liye yeh OTP lock kar diya gaya hai—naya OTP mangwayein.'
                )
                return redirect('forgot_password')

            otp_data['wrong_attempts'] = wrong_count
            request.session['reset_otp_data'] = otp_data
            left = OTP_MAX_WRONG_ATTEMPTS - wrong_count
            messages.error(request, f'Galat OTP darj kiya gaya hai. ({left} koshish baaki hain)')
            return render(request, 'store/verify_reset_otp.html', {'email': otp_data.get('email')})

        if len(new_password) < 4:
            messages.error(request, 'Naya password kam se kam 4 characters ka rakhein.')
            return render(request, 'store/verify_reset_otp.html', {'email': otp_data.get('email')})

        if new_password != confirm_password:
            messages.error(request, 'Dono password match nahi kar rahe hain.')
            return render(request, 'store/verify_reset_otp.html', {'email': otp_data.get('email')})

        user = get_object_or_404(User, id=otp_data['user_id'])
        user.set_password(new_password)
        user.save()

        del request.session['reset_otp_data']
        request.session.pop('otp_request_timestamps', None)
        messages.success(request, 'Password successfully reset ho gaya! Ab naye password se Login karein.')
        return redirect('login')

    return render(request, 'store/verify_reset_otp.html', {'email': otp_data.get('email')})


def cart_detail(request):
    items, total_items, item_total, total_savings, removed_messages = _validate_and_clean_cart(request)
    for msg in removed_messages:
        messages.error(request, msg)

    delivery_fee, amount_for_free_delivery = _calculate_delivery(item_total)
    grand_total = item_total + delivery_fee

    profile = None
    if request.user.is_authenticated:
        profile = CustomerProfile.objects.filter(user=request.user).first()

    context = {
        'items': items,
        'total_items': total_items,
        'item_total': item_total,
        'total_savings': total_savings,
        'delivery_fee': delivery_fee,
        'amount_for_free_delivery': amount_for_free_delivery,
        'free_delivery_threshold': FREE_DELIVERY_THRESHOLD,
        'grand_total': grand_total,
        'profile': profile,
    }
    return render(request, 'store/cart.html', context)


@login_required(login_url='login')
def place_order(request):
    if request.method != 'POST':
        return redirect('cart_detail')

    items, total_items, item_total, _, removed_messages = _validate_and_clean_cart(request)
    if removed_messages:
        for msg in removed_messages:
            messages.error(request, msg)
        messages.error(request, 'Cart update ho gaya hai. Kripya available items ke saath dobara order confirm karein.')
        return redirect('cart_detail')

    if not items:
        messages.error(request, 'Aapka cart khaali hai.')
        return redirect('cart_detail')

    full_name = request.POST.get('full_name', '').strip()
    mobile_no = request.POST.get('mobile_no', '').strip()
    address = request.POST.get('address', '').strip()

    if not full_name or not mobile_no or not address:
        messages.error(request, 'Delivery ke liye Name, Mobile Number, aur Address bharna zaroori hai.')
        return redirect('cart_detail')

    delivery_fee, _ = _calculate_delivery(item_total)
    grand_total = item_total + delivery_fee

    order = Order.objects.create(
        user=request.user,
        full_name=full_name,
        mobile_no=mobile_no,
        address=address,
        item_total=item_total,
        delivery_fee=delivery_fee,
        total_amount=grand_total,
    )

    for row in items:
        OrderItem.objects.create(
            order=order,
            variant=row['variant'],
            product_name=row['product'].name,
            variant_label=row['variant'].label,
            unit_price=row['variant'].price,
            qty=row['qty'],
            subtotal=row['subtotal'],
        )

    profile, _ = CustomerProfile.objects.get_or_create(
        user=request.user,
        defaults={'full_name': full_name, 'mobile_no': mobile_no, 'address': address},
    )
    profile.full_name = full_name
    profile.mobile_no = mobile_no
    profile.address = address
    profile.save()

    order_snap = _build_order_email_snapshot(order)
    _run_in_background(_send_order_status_email_from_snapshot, order_snap, event_type='placed')
    _run_in_background(_send_admin_new_order_alert_from_snapshot, order_snap)
    _run_in_background(_send_telegram_new_order_alert_from_snapshot, order_snap)

    request.session['cart'] = {}
    return render(request, 'store/order_success.html', {'order': order})


@login_required(login_url='login')
def my_orders(request):
    orders = (
        Order.objects.filter(user=request.user)
        .prefetch_related('items')
        .order_by('-created_at')
    )
    return render(request, 'store/my_orders.html', {'orders': orders})


@login_required(login_url='login')
def cancel_order(request, order_id):
    if request.method != 'POST':
        return redirect('my_orders')

    order = get_object_or_404(Order, id=order_id, user=request.user)

    if order.status != 'Pending':
        messages.error(request, f"Order #{order.id} ab '{order.status}' stage mein hai, isliye cancel nahi ho sakta.")
        return redirect('my_orders')

    order.status = 'Cancelled'
    order.save(update_fields=['status'])
    messages.success(request, f"Order #{order.id} cancel kar diya gaya hai.")
    return redirect('my_orders')


def _is_staff_user(user):
    return user.is_active and user.is_staff


def _get_filtered_orders_queryset(request):
    status_filter = request.GET.get('status', '').strip()
    date_filter = request.GET.get('date', '').strip()
    search_query = request.GET.get('q', '').strip()

    orders_qs = (
        Order.objects.select_related('delivery_partner')
        .prefetch_related('items')
        .order_by('-created_at')
    )

    if status_filter and status_filter != 'All':
        orders_qs = orders_qs.filter(status=status_filter)

    today = date.today()
    if date_filter == 'today':
        orders_qs = orders_qs.filter(delivery_date=today)
    elif date_filter == 'tomorrow':
        orders_qs = orders_qs.filter(delivery_date=today + timedelta(days=1))
    elif date_filter:
        orders_qs = orders_qs.filter(delivery_date=date_filter)

    if search_query:
        clean_id = search_query.lstrip('#')
        q_obj = (
            Q(full_name__icontains=search_query)
            | Q(mobile_no__icontains=search_query)
            | Q(address__icontains=search_query)
        )
        if clean_id.isdigit():
            q_obj |= Q(id=int(clean_id))
        orders_qs = orders_qs.filter(q_obj)

    return orders_qs


@user_passes_test(_is_staff_user, login_url='login')
def orders_dashboard(request):
    status_filter = request.GET.get('status', '').strip()
    date_filter = request.GET.get('date', '').strip()
    search_query = request.GET.get('q', '').strip()
    selected_id = request.GET.get('order_id', '').strip()

    today = date.today()
    orders_list = list(_get_filtered_orders_queryset(request))

    selected_order = None
    if selected_id.isdigit():
        selected_order = next((o for o in orders_list if o.id == int(selected_id)), None)
        if not selected_order:
            selected_order = (
                Order.objects.select_related('delivery_partner')
                .prefetch_related('items')
                .filter(id=int(selected_id))
                .first()
            )
    if not selected_order and orders_list:
        selected_order = orders_list[0]

    delivery_partners = User.objects.filter(is_active=True).order_by('first_name', 'username')

    all_orders = Order.objects.all()
    counts = {
        'all': all_orders.count(),
        'pending': all_orders.filter(status='Pending').count(),
        'confirmed': all_orders.filter(status='Confirmed').count(),
        'out_for_delivery': all_orders.filter(status='Out for Delivery').count(),
        'delivered': all_orders.filter(status='Delivered').count(),
        'cancelled': all_orders.filter(status='Cancelled').count(),
    }

    non_cancelled = [o for o in orders_list if o.status != 'Cancelled']
    delivered_orders = [o for o in orders_list if o.status == 'Delivered']
    summary = {
        'filtered_count': len(orders_list),
        'active_count': len(non_cancelled),
        'delivered_count': len(delivered_orders),
        'active_amount': sum(o.total_amount for o in non_cancelled),
        'delivered_amount': sum(o.total_amount for o in delivered_orders),
    }

    context = {
        'orders': orders_list,
        'selected_order': selected_order,
        'delivery_partners': delivery_partners,
        'status_filter': status_filter or 'All',
        'date_filter': date_filter,
        'search_query': search_query,
        'today_str': today.isoformat(),
        'tomorrow_str': (today + timedelta(days=1)).isoformat(),
        'counts': counts,
        'summary': summary,
        'status_choices': [c[0] for c in Order.STATUS_CHOICES],
    }
    return render(request, 'store/orders_dashboard.html', context)


@user_passes_test(_is_staff_user, login_url='login')
def export_orders_excel(request):
    orders_list = list(_get_filtered_orders_queryset(request))

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Orders Summary"

    headers = [
        'Order ID',
        'Created At (IST)',
        'Status',
        'Delivery Date',
        'Delivery Time',
        'Delivery Partner',
        'Customer Name',
        'Mobile No',
        'Address',
        'Product Name',
        'Pack Label',
        'Qty',
        'Unit Price (₹)',
        'Item Subtotal (₹)',
        'Order Total (₹)',
    ]
    ws.append(headers)

    ist_tz = ZoneInfo('Asia/Kolkata')
    for order in orders_list:
        created_ist = timezone.localtime(order.created_at, ist_tz).strftime('%d-%b-%Y %I:%M %p')
        partner_name = (
            order.delivery_partner.get_full_name()
            or order.delivery_partner.username
            if order.delivery_partner
            else 'Unassigned'
        )
        items = list(order.items.all())

        if items:
            for idx, it in enumerate(items):
                ws.append([
                    order.id,
                    created_ist,
                    order.status,
                    order.delivery_date.isoformat() if order.delivery_date else '',
                    order.delivery_time or '',
                    partner_name,
                    order.full_name,
                    order.mobile_no,
                    order.address,
                    it.product_name,
                    it.variant_label,
                    it.qty,
                    it.unit_price,
                    it.subtotal,
                    order.total_amount if idx == 0 else '',
                ])
        else:
            ws.append([
                order.id,
                created_ist,
                order.status,
                order.delivery_date.isoformat() if order.delivery_date else '',
                order.delivery_time or '',
                partner_name,
                order.full_name,
                order.mobile_no,
                order.address,
                '',
                '',
                0,
                0,
                0,
                order.total_amount,
            ])

    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    filename = f"quickmart_orders_{date.today().isoformat()}.xlsx"
    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = f'attachment; filename="{filename}"'
    return response


@user_passes_test(_is_staff_user, login_url='login')
def update_order_schedule(request, order_id):
    if request.method != 'POST':
        return redirect('orders_dashboard')

    order = get_object_or_404(Order, id=order_id)
    previous_status = order.status

    new_status = request.POST.get('status', '').strip()
    delivery_date_str = request.POST.get('delivery_date', '').strip()
    delivery_time = request.POST.get('delivery_time', '').strip()
    partner_id = request.POST.get('delivery_partner', '').strip()

    valid_statuses = {c[0] for c in Order.STATUS_CHOICES}
    if new_status in valid_statuses:
        order.status = new_status

    if delivery_date_str:
        try:
            order.delivery_date = date.fromisoformat(delivery_date_str)
        except ValueError:
            messages.error(request, 'Delivery date ka format sahi nahi hai.')
            return redirect(f"/dashboard/orders/?order_id={order.id}")
    else:
        order.delivery_date = None

    order.delivery_time = delivery_time

    if partner_id.isdigit():
        order.delivery_partner = User.objects.filter(id=int(partner_id), is_active=True).first()
    else:
        order.delivery_partner = None

    order.save()

    if previous_status != order.status and order.status in {'Confirmed', 'Out for Delivery', 'Delivered'}:
        order_snap = _build_order_email_snapshot(order)
        _run_in_background(_send_order_status_email_from_snapshot, order_snap, event_type=order.status)

    messages.success(request, f"Order #{order.id} update ho gaya ({order.status}).")

    redirect_url = request.META.get('HTTP_REFERER')
    if redirect_url:
        return redirect(redirect_url)
    return redirect(f"/dashboard/orders/?order_id={order.id}")


@login_required(login_url='login')
def delivery_portal(request):
    status_filter = request.GET.get('status', 'active').strip()

    assigned_qs = (
        Order.objects.filter(delivery_partner=request.user)
        .prefetch_related('items')
        .order_by('delivery_date', '-created_at')
    )

    if status_filter == 'delivered':
        orders_qs = assigned_qs.filter(status='Delivered')
    elif status_filter == 'all':
        orders_qs = assigned_qs
    else:
        status_filter = 'active'
        orders_qs = assigned_qs.exclude(status__in=['Delivered', 'Cancelled'])

    context = {
        'orders': list(orders_qs),
        'status_filter': status_filter,
        'active_count': assigned_qs.exclude(status__in=['Delivered', 'Cancelled']).count(),
        'delivered_count': assigned_qs.filter(status='Delivered').count(),
        'all_count': assigned_qs.count(),
    }
    return render(request, 'store/delivery_portal.html', context)


@login_required(login_url='login')
def delivery_update_status(request, order_id):
    if request.method != 'POST':
        return redirect('delivery_portal')

    order = get_object_or_404(Order, id=order_id, delivery_partner=request.user)
    previous_status = order.status
    new_status = request.POST.get('status', '').strip()

    if new_status in {'Out for Delivery', 'Delivered'}:
        order.status = new_status
        order.save()
        if previous_status != order.status:
            order_snap = _build_order_email_snapshot(order)
            _run_in_background(_send_order_status_email_from_snapshot, order_snap, event_type=new_status)
        if new_status == 'Delivered':
            messages.success(request, f"Order #{order.id} Delivered mark ho gaya!")
        else:
            messages.success(request, f"Order #{order.id} Out for Delivery mark ho gaya.")
    else:
        messages.error(request, 'Invalid status action.')

    redirect_url = request.META.get('HTTP_REFERER')
    if redirect_url:
        return redirect(redirect_url)
    return redirect('delivery_portal')


@staff_member_required(login_url='login')
def product_manager_dashboard(request):
    store_setting = _get_store_setting()

    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'update_banner_settings':
            show_strip = request.POST.get('show_promo_strip') == 'on'
            raw_seconds = (request.POST.get('banner_interval_seconds') or '').strip()
            try:
                sec = int(raw_seconds)
            except ValueError:
                sec = store_setting.banner_interval_seconds or 4
            sec = max(1, min(60, sec))

            store_setting.show_promo_strip = show_strip
            store_setting.banner_interval_seconds = sec
            store_setting.save()

            status_label = "ON" if show_strip else "OFF"
            messages.success(request, f"Banner Strip {status_label} kar diya gaya (Interval: {sec} second).")
            return redirect('product_manager_dashboard')

        elif action == 'add_banner':
            title = (request.POST.get('title') or '').strip()
            subtitle = (request.POST.get('subtitle') or '').strip()
            link_url = (request.POST.get('link_url') or '').strip()
            sort_raw = (request.POST.get('sort_order') or '').strip()
            is_active = request.POST.get('is_active') == 'on'
            image = request.FILES.get('image')

            if not (title or subtitle or image):
                messages.error(request, "Kripya kam se kam ek Banner Image ya Title/Subtitle dein.")
                return redirect('product_manager_dashboard')

            sort_order = int(sort_raw) if sort_raw.isdigit() else PromoBanner.objects.count()
            banner = PromoBanner.objects.create(
                title=title,
                subtitle=subtitle,
                image=image,
                link_url=link_url,
                is_active=is_active,
                sort_order=sort_order,
            )
            display_label = banner.title or banner.subtitle or f"Banner #{banner.id}"
            messages.success(request, f"Banner '{display_label}' add ho gaya.")
            return redirect('product_manager_dashboard')

        elif action == 'update_banner_image':
            banner = get_object_or_404(PromoBanner, id=request.POST.get('banner_id'))
            new_image = request.FILES.get('image')
            if not new_image:
                messages.error(request, "Kripya nayi banner photo select karein.")
                return redirect('product_manager_dashboard')

            old_name = banner.image.name if banner.image else ''
            old_storage = banner.image.storage if banner.image else None

            banner.image = new_image
            banner.save(update_fields=['image'])

            if old_name and old_name != banner.image.name:
                _delete_file_if_unused(old_name, old_storage, exclude_banner_id=banner.id)

            display_label = banner.title or banner.subtitle or f"Banner #{banner.id}"
            messages.success(request, f"Banner '{display_label}' ki photo update ho gayi.")
            return redirect('product_manager_dashboard')

        elif action == 'toggle_banner':
            banner = get_object_or_404(PromoBanner, id=request.POST.get('banner_id'))
            banner.is_active = not banner.is_active
            banner.save(update_fields=['is_active'])
            state_txt = "Active" if banner.is_active else "Hidden"
            display_label = banner.title or banner.subtitle or f"Banner #{banner.id}"
            messages.success(request, f"Banner '{display_label}' ab {state_txt} hai.")
            return redirect('product_manager_dashboard')

        elif action == 'delete_banner':
            banner = get_object_or_404(PromoBanner, id=request.POST.get('banner_id'))
            old_name = banner.image.name if banner.image else ''
            old_storage = banner.image.storage if banner.image else None
            banner_id = banner.id
            display_label = banner.title or banner.subtitle or f"Banner #{banner.id}"
            banner.delete()
            _delete_file_if_unused(old_name, old_storage, exclude_banner_id=banner_id)
            messages.success(request, f"Banner '{display_label}' delete kar diya gaya.")
            return redirect('product_manager_dashboard')

        elif action == 'add_category':
            name = (request.POST.get('name') or '').strip()
            raw_slug = (request.POST.get('slug') or '').strip()
            sort_raw = (request.POST.get('sort_order') or '').strip()
            image = request.FILES.get('image')

            if not name:
                messages.error(request, "Category ka naam bharna zaroori hai.")
                return redirect('product_manager_dashboard')

            base_slug = slugify(raw_slug) if raw_slug else slugify(name)
            if not base_slug:
                base_slug = f"category-{Category.objects.count() + 1}"

            if Category.objects.filter(name__iexact=name).exists():
                messages.error(request, f"Category '{name}' pehle se maujood hai.")
                return redirect('product_manager_dashboard')

            if Category.objects.filter(slug__iexact=base_slug).exists():
                messages.error(request, f"Slug '{base_slug}' pehle se istemal ho raha hai. Alag slug dein.")
                return redirect('product_manager_dashboard')

            sort_order = int(sort_raw) if sort_raw.isdigit() else Category.objects.count()
            Category.objects.create(
                name=name,
                slug=base_slug,
                image=image,
                sort_order=sort_order,
            )
            messages.success(request, f"Category '{name}' add ho gayi.")
            return redirect('product_manager_dashboard')

        elif action == 'update_category':
            cat = get_object_or_404(Category, id=request.POST.get('category_id'))
            name = (request.POST.get('name') or '').strip()
            raw_slug = (request.POST.get('slug') or '').strip()
            sort_raw = (request.POST.get('sort_order') or '').strip()
            new_image = request.FILES.get('image')

            if not name:
                messages.error(request, "Category ka naam khaali nahi ho sakta.")
                return redirect('product_manager_dashboard')

            new_slug = slugify(raw_slug) if raw_slug else (cat.slug or slugify(name))
            if not new_slug:
                new_slug = f"category-{cat.id}"

            if Category.objects.filter(name__iexact=name).exclude(id=cat.id).exists():
                messages.error(request, f"'{name}' naam ki doosri category pehle se hai.")
                return redirect('product_manager_dashboard')

            if Category.objects.filter(slug__iexact=new_slug).exclude(id=cat.id).exists():
                messages.error(request, f"Slug '{new_slug}' pehle se kisi aur category mein hai.")
                return redirect('product_manager_dashboard')

            cat.name = name
            cat.slug = new_slug
            if sort_raw.isdigit():
                cat.sort_order = int(sort_raw)

            update_fields = ['name', 'slug', 'sort_order']
            if new_image:
                old_name = cat.image.name if cat.image else ''
                old_storage = cat.image.storage if cat.image else None
                cat.image = new_image
                update_fields.append('image')
                cat.save(update_fields=update_fields)
                if old_name and old_name != cat.image.name:
                    try:
                        if old_storage and old_storage.exists(old_name):
                            old_storage.delete(old_name)
                    except Exception:
                        pass
            else:
                cat.save(update_fields=update_fields)

            messages.success(request, f"Category '{cat.name}' update ho gayi.")
            return redirect('product_manager_dashboard')

        elif action == 'delete_category':
            cat = get_object_or_404(Category, id=request.POST.get('category_id'))
            if cat.products.exists():
                messages.error(
                    request,
                    f"Category '{cat.name}' mein {cat.products.count()} product(s) hain. Pehle un products ko kisi aur category mein move ya delete karein."
                )
                return redirect('product_manager_dashboard')

            old_name = cat.image.name if cat.image else ''
            old_storage = cat.image.storage if cat.image else None
            cat_name = cat.name
            cat.delete()
            if old_name:
                try:
                    if old_storage and old_storage.exists(old_name):
                        old_storage.delete(old_name)
                except Exception:
                    pass
            messages.success(request, f"Category '{cat_name}' delete kar di gayi.")
            return redirect('product_manager_dashboard')

        elif action == 'add_product':
            cat_id = request.POST.get('category')
            name = (request.POST.get('name') or '').strip()
            label = (request.POST.get('label') or '').strip()
            price_raw = (request.POST.get('price') or '').strip()
            mrp_raw = (request.POST.get('mrp') or '').strip()
            details = (request.POST.get('details') or '').strip()
            is_available = request.POST.get('is_available') == 'on'
            image = request.FILES.get('image')
            gallery_files = request.FILES.getlist('gallery_images')

            if not (cat_id and name and label and price_raw.isdigit()):
                messages.error(request, "Category, Product Name, Pack Label aur valid Price bharna zaroori hai.")
                return redirect('product_manager_dashboard')

            category = get_object_or_404(Category, id=cat_id)
            product = Product.objects.create(
                category=category,
                name=name,
                image=image,
                details=details,
                is_available=is_available,
            )
            ProductVariant.objects.create(
                product=product,
                label=label,
                price=int(price_raw),
                mrp=int(mrp_raw) if mrp_raw.isdigit() else None,
            )
            for idx, gf in enumerate(gallery_files):
                ProductImage.objects.create(product=product, image=gf, sort_order=idx)

            messages.success(request, f"'{product.name}' ({label}) add ho gaya.")
            return redirect('product_manager_dashboard')

        elif action == 'update_product_image':
            prod = get_object_or_404(Product, id=request.POST.get('product_id'))
            new_image = request.FILES.get('image')

            if not new_image:
                messages.error(request, "Kripya nayi photo select karein.")
                return redirect('product_manager_dashboard')

            old_name = prod.image.name if prod.image else ''
            old_storage = prod.image.storage if prod.image else None

            prod.image = new_image
            prod.save(update_fields=['image'])

            if old_name and old_name != prod.image.name:
                _delete_file_if_unused(old_name, old_storage, exclude_product_id=prod.id)

            messages.success(request, f"'{prod.name}' ki image update ho gayi aur purani file hata di gayi.")
            return redirect('product_manager_dashboard')

        elif action == 'update_product_details':
            prod = get_object_or_404(Product, id=request.POST.get('product_id'))
            prod.details = (request.POST.get('details') or '').strip()
            prod.save(update_fields=['details'])
            messages.success(request, f"'{prod.name}' ki details update ho gayi.")
            return redirect('product_manager_dashboard')

        elif action == 'add_gallery_images':
            prod = get_object_or_404(Product, id=request.POST.get('product_id'))
            files = request.FILES.getlist('gallery_images')
            if not files:
                messages.error(request, "Kripya kam se kam ek gallery photo select karein.")
                return redirect('product_manager_dashboard')

            existing_count = prod.gallery_images.count()
            for idx, f in enumerate(files):
                ProductImage.objects.create(product=prod, image=f, sort_order=existing_count + idx)

            messages.success(request, f"'{prod.name}' ki gallery mein {len(files)} photo add ho gayi.")
            return redirect('product_manager_dashboard')

        elif action == 'delete_gallery_image':
            g_img = get_object_or_404(ProductImage, id=request.POST.get('gallery_id'))
            old_name = g_img.image.name if g_img.image else ''
            old_storage = g_img.image.storage if g_img.image else None
            g_img_id = g_img.id
            g_img.delete()
            _delete_file_if_unused(old_name, old_storage, exclude_gallery_id=g_img_id)
            messages.success(request, "Gallery photo hata di gayi.")
            return redirect('product_manager_dashboard')

        elif action == 'toggle_stock':
            prod = get_object_or_404(Product, id=request.POST.get('product_id'))
            prod.is_available = not prod.is_available
            prod.save(update_fields=['is_available'])
            status_text = "In Stock" if prod.is_available else "Out of Stock"
            messages.success(request, f"'{prod.name}' ab {status_text} hai.")
            return redirect('product_manager_dashboard')

        elif action == 'update_variant':
            variant = get_object_or_404(ProductVariant, id=request.POST.get('variant_id'))
            label = (request.POST.get('label') or '').strip()
            price_raw = (request.POST.get('price') or '').strip()
            mrp_raw = (request.POST.get('mrp') or '').strip()

            if not (label and price_raw.isdigit()):
                messages.error(request, "Valid pack label aur price daalein.")
                return redirect('product_manager_dashboard')

            variant.label = label
            variant.price = int(price_raw)
            variant.mrp = int(mrp_raw) if mrp_raw.isdigit() else None
            variant.save()
            messages.success(request, f"{variant.product.name} ({variant.label}) ka rate ₹{variant.price} update ho gaya.")
            return redirect('product_manager_dashboard')

        elif action == 'add_variant':
            prod = get_object_or_404(Product, id=request.POST.get('product_id'))
            label = (request.POST.get('label') or '').strip()
            price_raw = (request.POST.get('price') or '').strip()
            mrp_raw = (request.POST.get('mrp') or '').strip()

            if not (label and price_raw.isdigit()):
                messages.error(request, "Naye pack ke liye valid label aur price daalein.")
                return redirect('product_manager_dashboard')

            ProductVariant.objects.create(
                product=prod,
                label=label,
                price=int(price_raw),
                mrp=int(mrp_raw) if mrp_raw.isdigit() else None,
            )
            messages.success(request, f"{prod.name} mein '{label}' pack add ho gaya.")
            return redirect('product_manager_dashboard')

    categories = Category.objects.all()
    categories_with_counts = list(
        Category.objects.annotate(product_count=Count('products', distinct=True)).order_by('sort_order', 'id')
    )
    products = (
        Product.objects.select_related('category')
        .prefetch_related('variants', 'gallery_images')
        .annotate(variant_count=Count('variants', distinct=True))
        .order_by('category__sort_order', 'name')
    )

    selected_cat = request.GET.get('category', '').strip()
    stock_filter = request.GET.get('stock', '').strip()
    q = request.GET.get('q', '').strip()

    if selected_cat.isdigit():
        products = products.filter(category_id=int(selected_cat))
    if stock_filter == 'in':
        products = products.filter(is_available=True)
    elif stock_filter == 'out':
        products = products.filter(is_available=False)
    elif stock_filter == 'no_variant':
        products = products.filter(variant_count=0)
    if q:
        products = products.filter(Q(name__icontains=q) | Q(variants__label__icontains=q)).distinct()

    all_products = Product.objects.select_related('category').annotate(
        variant_count=Count('variants', distinct=True)
    )
    out_of_stock_products = list(
        all_products.filter(is_available=False).order_by('category__sort_order', 'name')
    )
    no_variant_products = list(
        all_products.filter(variant_count=0).order_by('category__sort_order', 'name')
    )

    stats = {
        'total_products': all_products.count(),
        'in_stock': all_products.filter(is_available=True).count(),
        'out_of_stock': len(out_of_stock_products),
        'no_variant': len(no_variant_products),
        'total_variants': ProductVariant.objects.count(),
    }
    upload_report = request.session.pop('excel_upload_report', None)
    promo_banners = list(PromoBanner.objects.all())

    return render(request, 'store/product_manager.html', {
        'categories': categories,
        'categories_with_counts': categories_with_counts,
        'products': products,
        'stats': stats,
        'out_of_stock_products': out_of_stock_products,
        'no_variant_products': no_variant_products,
        'selected_cat': selected_cat,
        'stock_filter': stock_filter,
        'search_query': q,
        'upload_report': upload_report,
        'store_setting': store_setting,
        'promo_banners': promo_banners,
    })


@staff_member_required(login_url='login')
def download_rate_template(request):
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "QuickMart Rates"

    headers = ['product_name', 'variant_label', 'price', 'mrp', 'is_available']
    ws.append(headers)

    variants = ProductVariant.objects.select_related('product', 'product__category').order_by(
        'product__category__sort_order', 'product__name', 'id'
    )
    if variants.exists():
        for v in variants:
            ws.append([
                v.product.name,
                v.label,
                v.price,
                v.mrp if v.mrp is not None else '',
                'Yes' if v.product.is_available else 'No',
            ])
    else:
        ws.append(['Desi Tomato (Tamatar)', '500g', 18, 22, 'Yes'])
        ws.append(['Onion (Pyaz)', '1Kg', 26, 30, 'Yes'])

    buffer = BytesIO()
    wb.save(buffer)
    buffer.seek(0)

    response = HttpResponse(
        buffer.getvalue(),
        content_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    )
    response['Content-Disposition'] = 'attachment; filename="quickmart_rate_sheet.xlsx"'
    return response


@staff_member_required(login_url='login')
def upload_rate_excel(request):
    if request.method != 'POST':
        return redirect('product_manager_dashboard')

    excel_file = request.FILES.get('rate_file')
    if not excel_file or not excel_file.name.lower().endswith('.xlsx'):
        messages.error(request, "Kripya valid .xlsx Excel file hi upload karein.")
        return redirect('product_manager_dashboard')

    try:
        wb = openpyxl.load_workbook(excel_file, data_only=True)
        ws = wb.active
    except Exception:
        messages.error(request, "Excel file read nahi ho payi. File format check karein.")
        return redirect('product_manager_dashboard')

    rows = list(ws.iter_rows(values_only=True))
    if len(rows) < 2:
        messages.error(request, "Excel sheet mein header ke baad koi data row nahi mili.")
        return redirect('product_manager_dashboard')

    header_map = {}
    for idx, col in enumerate(rows[0]):
        if col is not None:
            header_map[str(col).strip().lower()] = idx

    required_cols = {'product_name', 'variant_label', 'price'}
    if not required_cols.issubset(header_map.keys()):
        messages.error(
            request,
            "Excel headers mein 'product_name', 'variant_label', aur 'price' hona zaroori hai."
        )
        return redirect('product_manager_dashboard')

    updated_count = 0
    skipped_rows = []

    for row_num, row in enumerate(rows[1:], start=2):
        raw_name = row[header_map['product_name']] if header_map['product_name'] < len(row) else None
        raw_label = row[header_map['variant_label']] if header_map['variant_label'] < len(row) else None
        raw_price = row[header_map['price']] if header_map['price'] < len(row) else None

        if raw_name is None and raw_label is None and raw_price is None:
            continue

        prod_name = str(raw_name or '').strip()
        var_label = str(raw_label or '').strip()

        if not prod_name or not var_label:
            skipped_rows.append(f"Row {row_num}: product_name ya variant_label khaali hai.")
            continue

        try:
            new_price = int(round(float(raw_price)))
            if new_price < 0:
                raise ValueError
        except (TypeError, ValueError):
            skipped_rows.append(f"Row {row_num} ({prod_name} - {var_label}): invalid price '{raw_price}'.")
            continue

        matched_products = Product.objects.filter(name__iexact=prod_name)
        if not matched_products.exists():
            skipped_rows.append(f"Row {row_num}: Product '{prod_name}' nahi mila.")
            continue
        if matched_products.count() > 1:
            skipped_rows.append(f"Row {row_num}: '{prod_name}' naam ke 1 se zyada products hain (skip kiya gaya).")
            continue

        product = matched_products.first()

        variants = list(product.variants.all())
        target_variant = next(
            (v for v in variants if v.label.strip().lower() == var_label.lower()),
            None,
        )
        if not target_variant:
            normalized_target = var_label.replace(' ', '').lower()
            target_variant = next(
                (v for v in variants if v.label.replace(' ', '').lower() == normalized_target),
                None,
            )

        if not target_variant:
            skipped_rows.append(f"Row {row_num}: '{prod_name}' ka pack '{var_label}' nahi mila.")
            continue

        target_variant.price = new_price

        if 'mrp' in header_map and header_map['mrp'] < len(row):
            raw_mrp = row[header_map['mrp']]
            if raw_mrp is not None and str(raw_mrp).strip() != '':
                try:
                    new_mrp = int(round(float(raw_mrp)))
                    if new_mrp >= 0:
                        target_variant.mrp = new_mrp
                except (TypeError, ValueError):
                    pass

        target_variant.save()

        if 'is_available' in header_map and header_map['is_available'] < len(row):
            raw_avail = row[header_map['is_available']]
            if raw_avail is not None and str(raw_avail).strip() != '':
                val = str(raw_avail).strip().lower()
                if val in ('yes', 'true', '1', 'in stock', 'available'):
                    if not product.is_available:
                        product.is_available = True
                        product.save(update_fields=['is_available'])
                elif val in ('no', 'false', '0', 'out of stock', 'unavailable'):
                    if product.is_available:
                        product.is_available = False
                        product.save(update_fields=['is_available'])

        updated_count += 1

    request.session['excel_upload_report'] = {
        'updated_count': updated_count,
        'skipped_rows': skipped_rows,
    }
    messages.success(request, f"Excel Rate Update complete: {updated_count} variant(s) update hue.")
    return redirect('product_manager_dashboard')


def helpline_view(request):
    cart = request.session.get('cart', {})
    _, total_items, total_amount, _ = _get_cart_summary(cart)

    support_info = {
        'phone_display': '+91 95367 93338',
        'phone_tel': '919536793338',
        'whatsapp_number': '919536793338',
        'email': 'support@quickmart.local',
        'timings': 'Daily, 7:00 AM – 10:00 PM',
        'service_area': 'Local Delivery Zone',
    }
    return render(request, 'store/helpline.html', {
        'support': support_info,
        'total_items': total_items,
        'total_amount': total_amount,
    })


def product_detail(request, product_id):
    product = get_object_or_404(
        Product.objects.select_related('category').prefetch_related('variants', 'gallery_images'),
        id=product_id,
    )
    is_out_of_stock = not product.is_available
    variant_list = list(product.variants.all())
    has_pack_param = 'pack' in request.GET
    selected_pack_id = request.GET.get('pack', '').strip()

    if selected_pack_id.lower() == 'none':
        active_variant = None
    elif selected_pack_id and variant_list:
        active_variant = next((v for v in variant_list if str(v.id) == selected_pack_id), None)
        if active_variant is None and not has_pack_param:
            active_variant = variant_list[0]
    else:
        active_variant = variant_list[0] if (variant_list and not has_pack_param) else None

    gallery_urls = []
    if product.image:
        gallery_urls.append(product.image.url)
    for g in product.gallery_images.all():
        if g.image:
            gallery_urls.append(g.image.url)

    similar_products = list(
        Product.objects.filter(is_available=True, category=product.category)
        .exclude(id=product.id)
        .prefetch_related('variants')[:6]
    )

    cart = request.session.get('cart', {})
    _, total_items, total_amount, total_savings = _get_cart_summary(cart)

    return render(request, 'store/product_detail.html', {
        'product': product,
        'is_out_of_stock': is_out_of_stock,
        'variants': variant_list,
        'active_variant': active_variant,
        'gallery_urls': gallery_urls,
        'similar_products': similar_products,
        'cart': cart,
        'total_items': total_items,
        'total_amount': total_amount,
        'total_savings': total_savings,
    })


@login_required(login_url='login')
def reorder_view(request, order_id):
    if request.method != 'POST':
        return redirect('my_orders')

    order = get_object_or_404(
        Order.objects.prefetch_related('items__variant__product'),
        id=order_id,
        user=request.user,
    )

    cart = request.session.get('cart', {})
    added_count = 0
    skipped_items = []

    for row in order.items.all():
        variant = row.variant
        if variant and variant.product.is_available:
            vid = str(variant.id)
            cart[vid] = cart.get(vid, 0) + row.qty
            added_count += 1
        else:
            skipped_items.append(row.product_name)

    request.session['cart'] = cart

    if added_count > 0:
        msg = f"Order #{order.id} ke {added_count} item(s) cart mein add ho gaye."
        if skipped_items:
            msg += f" ({', '.join(skipped_items)} abhi available nahi hai.)"
        messages.success(request, msg)
        return redirect('cart_detail')

    messages.error(request, f"Order #{order.id} ke items abhi available nahi hain.")
    return redirect('my_orders')


@login_required(login_url='login')
def profile_view(request):
    profile, _ = CustomerProfile.objects.get_or_create(
        user=request.user,
        defaults={
            'full_name': request.user.get_full_name() or request.user.first_name or request.user.username,
            'mobile_no': request.user.username,
        },
    )

    if request.method == 'POST':
        full_name = (request.POST.get('full_name') or '').strip()
        email = (request.POST.get('email') or '').strip().lower()
        address = (request.POST.get('address') or '').strip()

        if not full_name:
            messages.error(request, 'Naam khaali nahi chhod sakte. Kripya apna naam darj karein.')
            return render(request, 'store/profile.html', {'profile': profile})

        if email and User.objects.filter(email__iexact=email).exclude(id=request.user.id).exists():
            messages.error(request, 'Yeh Gmail ID pehle se kisi aur account se judi hai.')
            return render(request, 'store/profile.html', {'profile': profile})

        profile.full_name = full_name
        profile.address = address
        profile.save(update_fields=['full_name', 'address'])

        request.user.first_name = full_name.split()[0]
        request.user.email = email
        request.user.save(update_fields=['first_name', 'email'])

        messages.success(request, 'Aapki profile aur naam update ho gaya hai!')
        return redirect('customer_profile')

    return render(request, 'store/profile.html', {'profile': profile})


@user_passes_test(_is_staff_user, login_url='login')
def orders_check_new(request):
    latest_order = Order.objects.order_by('-id').first()
    all_orders = Order.objects.all()

    data = {
        'latest_order_id': latest_order.id if latest_order else 0,
        'latest_customer': latest_order.full_name if latest_order else '',
        'latest_mobile': latest_order.mobile_no if latest_order else '',
        'latest_amount': latest_order.total_amount if latest_order else 0,
        'all_count': all_orders.count(),
        'pending_count': all_orders.filter(status='Pending').count(),
    }
    return JsonResponse(data)