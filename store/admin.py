from django.contrib import admin, messages
from django.utils import timezone
from django.utils.html import format_html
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


class ProductVariantInline(admin.TabularInline):
    model = ProductVariant
    extra = 2


class ProductImageInline(admin.TabularInline):
    model = ProductImage
    extra = 2


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    readonly_fields = ('product_name', 'variant_label', 'unit_price', 'qty', 'subtotal')
    can_delete = False


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'slug', 'sort_order')
    list_editable = ('sort_order',)
    prepopulated_fields = {'slug': ('name',)}


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ('name', 'category', 'is_available')
    list_filter = ('category', 'is_available')
    search_fields = ('name',)
    fields = ('category', 'name', 'image', 'details', 'is_available')
    inlines = [ProductVariantInline, ProductImageInline]


@admin.register(CustomerProfile)
class CustomerProfileAdmin(admin.ModelAdmin):
    list_display = ('full_name', 'mobile_no', 'user')
    search_fields = ('full_name', 'mobile_no')


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'full_name',
        'mobile_no',
        'total_amount',
        'status',
        'delivery_date',
        'delivery_time',
        'delivery_partner',
        'created_at',
    )
    list_filter = ('status', 'delivery_date', 'delivery_partner', 'created_at')
    search_fields = ('full_name', 'mobile_no', 'address')
    inlines = [OrderItemInline]
    actions = ['mark_confirmed', 'mark_out_for_delivery', 'mark_delivered']

    def _update_order_status(self, request, queryset, new_status, label):
        active_orders = queryset.exclude(status='Cancelled')
        skipped_count = queryset.filter(status='Cancelled').count()
        updated_count = 0

        for order in active_orders:
            order.status = new_status
            if new_status == 'Delivered' and order.delivered_at is None:
                order.delivered_at = timezone.now()
            elif new_status != 'Delivered':
                order.delivered_at = None
            order.save()
            updated_count += 1

        if updated_count:
            self.message_user(
                request,
                f"{updated_count} order(s) '{label}' mark ho gaye.",
                messages.SUCCESS,
            )
        if skipped_count:
            self.message_user(
                request,
                f"{skipped_count} cancelled order(s) skip kiye gaye.",
                messages.WARNING,
            )

    @admin.action(description='Mark selected orders as Confirmed')
    def mark_confirmed(self, request, queryset):
        self._update_order_status(request, queryset, 'Confirmed', 'Confirmed')

    @admin.action(description='Mark selected orders as Out for Delivery')
    def mark_out_for_delivery(self, request, queryset):
        self._update_order_status(request, queryset, 'Out for Delivery', 'Out for Delivery')

    @admin.action(description='Mark selected orders as Delivered')
    def mark_delivered(self, request, queryset):
        self._update_order_status(request, queryset, 'Delivered', 'Delivered')


@admin.register(StoreSetting)
class StoreSettingAdmin(admin.ModelAdmin):
    list_display = (
        'id',
        'all_category_preview',
        'show_promo_strip',
        'banner_interval_seconds',
        'updated_at',
    )
    list_editable = ('show_promo_strip', 'banner_interval_seconds')
    fields = ('show_promo_strip', 'banner_interval_seconds', 'all_category_image')

    def all_category_preview(self, obj):
        if obj and getattr(obj, 'all_category_image', None):
            return format_html(
                '<img src="{}" style="height:36px;width:36px;object-fit:contain;border-radius:6px;background:#fff;border:1px solid #e5e7eb;" />',
                obj.all_category_image.url,
            )
        return '—'

    all_category_preview.short_description = 'All Icon'


@admin.register(PromoBanner)
class PromoBannerAdmin(admin.ModelAdmin):
    list_display = ('title', 'subtitle', 'is_active', 'sort_order')
    list_editable = ('is_active', 'sort_order')
    list_filter = ('is_active',)
    search_fields = ('title', 'subtitle')
