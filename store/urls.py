from django.urls import path
from . import views

urlpatterns = [
    path('', views.store_home, name='store_home'),
    path('category/<slug:category_slug>/', views.store_home, name='category_products'),
    path('cart/<int:variant_id>/<str:action>/', views.update_cart, name='update_cart'),
    path('cart/', views.cart_detail, name='cart_detail'),
    path('order/place/', views.place_order, name='place_order'),
    path('orders/', views.my_orders, name='my_orders'),
    path('orders/<int:order_id>/cancel/', views.cancel_order, name='cancel_order'),

    path('signup/', views.signup_view, name='signup'),
    path('login/', views.login_view, name='login'),
    path('logout/', views.logout_view, name='logout'),
    path('forgot-password/', views.forgot_password_view, name='forgot_password'),
    path('verify-otp/', views.verify_reset_otp_view, name='verify_reset_otp'),
    path('dashboard/orders/', views.orders_dashboard, name='orders_dashboard'),
    path('dashboard/orders/<int:order_id>/update/', views.update_order_schedule, name='update_order_schedule'),
    path('delivery/', views.delivery_portal, name='delivery_portal'),
    path('delivery/<int:order_id>/status/', views.delivery_update_status, name='delivery_update_status'),
    path('dashboard/products/', views.product_manager_dashboard, name='product_manager_dashboard'),
    path('dashboard/products/rate-template/', views.download_rate_template, name='download_rate_template'),
    path('dashboard/products/upload-rates/', views.upload_rate_excel, name='upload_rate_excel'),
    path('helpline/', views.helpline_view, name='helpline'),
    path('product/<int:product_id>/', views.product_detail, name='product_detail'),
    path('reorder/<int:order_id>/', views.reorder_view, name='reorder_order'),
    path('profile/', views.profile_view, name='customer_profile'),
    path('dashboard/orders/check-new/', views.orders_check_new, name='orders_check_new'),
    path('dashboard/orders/export/', views.export_orders_excel, name='export_orders_excel'),

]