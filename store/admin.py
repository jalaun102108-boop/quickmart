from django.contrib import admin, messages
from .models import Category, CustomerProfile, Order, OrderItem, Product, ProductVariant


class ProductVariantInline(admin.TabularInline):
    model = ProductVariant
    extra = 2


class OrderItemInline(admin.TabularInline):
    model = OrderItem
    extra = 0
    readonly_fields = ('product_name', 'variant_label', 'unit_price', 'qty', 'subtotal')
    can_delete = False


@admin.register(Category)
class CategoryAdmin(admin.ModelAdmin):
    list_display = ('name', 'slug')
    prepopulated_fields = {'slug': ('name',)}


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ('name', 'category', 'is_available')
    list_filter = ('category', 'is_available')
    inlines = [ProductVariantInline]


@admin.register(CustomerProfile)
class CustomerProfileAdmin(admin.ModelAdmin):
    list_display = ('full_name', 'mobile_no', 'user')
    search_fields = ('full_name', 'mobile_no')


@admin.register(Order)
class OrderAdmin(admin.ModelAdmin):
    list_display = ('id', 'full_name', 'mobile_no', 'total_amount', 'status', 'created_at')
    list_filter = ('status', 'created_at')
    search_fields = ('full_name', 'mobile_no', 'address')
    inlines = [OrderItemInline]
    actions = ['mark_confirmed', 'mark_out_for_delivery', 'mark_delivered']

    def _update_order_status(self, request, queryset, new_status, label):
        active_orders = queryset.exclude(status='Cancelled')
        skipped_count = queryset.filter(status='Cancelled').count()
        updated_count = active_orders.update(status=new_status)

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