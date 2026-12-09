import random
import time

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import User
from django.core.mail import send_mail
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme

from .models import Category, CustomerProfile, Order, OrderItem, Product, ProductVariant

FREE_DELIVERY_THRESHOLD = 99
DEFAULT_DELIVERY_FEE = 15


def _calculate_delivery(item_total):
    if item_total <= 0:
        return 0, 0
    if FREE_DELIVERY_THRESHOLD <= 0 or item_total >= FREE_DELIVERY_THRESHOLD:
        return 0, 0
    amount_short = FREE_DELIVERY_THRESHOLD - item_total
    return DEFAULT_DELIVERY_FEE, amount_short


def _get_cart_summary(cart):
    variants = ProductVariant.objects.select_related('product').filter(id__in=cart.keys())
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

    context = {
        'categories': categories,
        'selected_category': selected_category,
        'product_cards': product_cards,
        'search_query': search_query,
        'cart': cart,
        'total_items': total_items,
        'total_amount': total_amount,
        'total_savings': total_savings,
    }
    return render(request, 'store/home.html', context)


def update_cart(request, variant_id, action):
    cart = request.session.get('cart', {})
    vid = str(variant_id)

    if action == 'add':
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

        if not full_name or not mobile_no or not password:
            messages.error(request, 'Sabhi fields (Name, Mobile, Password) bharna zaroori hai.')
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

    if request.method == 'POST':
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
            'expires_at': time.time() + 600,  # 10 minutes
        }

        try:
            send_mail(
                subject='QuickMart - Password Reset OTP',
                message=(
                    f"Namaste {user.first_name or user.username},\n\n"
                    f"Aapka QuickMart password reset OTP hai: {otp}\n"
                    f"Yeh OTP 10 minute tak valid hai. Kisi ke saath share na karein.\n\n"
                    f"- QuickMart Team"
                ),
                from_email=settings.DEFAULT_FROM_EMAIL,
                recipient_list=[user.email],
                fail_silently=False,
            )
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
            messages.error(request, 'Galat OTP darj kiya gaya hai.')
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
        messages.success(request, 'Password successfully reset ho gaya! Ab naye password se Login karein.')
        return redirect('login')

    return render(request, 'store/verify_reset_otp.html', {'email': otp_data.get('email')})


def cart_detail(request):
    cart = request.session.get('cart', {})
    items, total_items, item_total, total_savings = _get_cart_summary(cart)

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

    cart = request.session.get('cart', {})
    items, total_items, item_total, _ = _get_cart_summary(cart)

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