from datetime import date, timedelta
from io import BytesIO
import os
import random
import time

import openpyxl
from django.conf import settings
from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.contrib.auth import authenticate, login, logout
from django.contrib.auth.decorators import login_required, user_passes_test
from django.contrib.auth.models import User
from django.core.mail import send_mail
from django.db.models import Count, Q
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.http import url_has_allowed_host_and_scheme

from .models import (
    Category,
    CustomerProfile,
    Order,
    OrderItem,
    Product,
    ProductImage,
    ProductVariant,
)

FREE_DELIVERY_THRESHOLD = 99
DEFAULT_DELIVERY_FEE = 15


def _delete_file_if_unused(file_name, storage=None, exclude_product_id=None, exclude_gallery_id=None):
    if not file_name:
        return

    prod_qs = Product.objects.filter(image=file_name)
    if exclude_product_id is not None:
        prod_qs = prod_qs.exclude(id=exclude_product_id)

    gal_qs = ProductImage.objects.filter(image=file_name)
    if exclude_gallery_id is not None:
        gal_qs = gal_qs.exclude(id=exclude_gallery_id)

    if prod_qs.exists() or gal_qs.exists():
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

    customer_first_name = ''
    if request.user.is_authenticated:
        profile = CustomerProfile.objects.filter(user=request.user).first()
        full_name = (
            profile.full_name
            if profile and profile.full_name
            else (request.user.first_name or request.user.username)
        ).strip()
        customer_first_name = full_name.split()[0] if full_name else request.user.username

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
            'expires_at': time.time() + 600,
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


def _is_staff_user(user):
    return user.is_active and user.is_staff


@user_passes_test(_is_staff_user, login_url='login')
def orders_dashboard(request):
    status_filter = request.GET.get('status', '').strip()
    date_filter = request.GET.get('date', '').strip()
    search_query = request.GET.get('q', '').strip()
    selected_id = request.GET.get('order_id', '').strip()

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

    orders_list = list(orders_qs)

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
        'status_choices': [c[0] for c in Order.STATUS_CHOICES],
    }
    return render(request, 'store/orders_dashboard.html', context)


@user_passes_test(_is_staff_user, login_url='login')
def update_order_schedule(request, order_id):
    if request.method != 'POST':
        return redirect('orders_dashboard')

    order = get_object_or_404(Order, id=order_id)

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
    new_status = request.POST.get('status', '').strip()

    if new_status in {'Out for Delivery', 'Delivered'}:
        order.status = new_status
        order.save()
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
    if request.method == 'POST':
        action = request.POST.get('action')

        if action == 'add_product':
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

    return render(request, 'store/product_manager.html', {
        'categories': categories,
        'products': products,
        'stats': stats,
        'out_of_stock_products': out_of_stock_products,
        'no_variant_products': no_variant_products,
        'selected_cat': selected_cat,
        'stock_filter': stock_filter,
        'search_query': q,
        'upload_report': upload_report,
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
        is_available=True,
    )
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