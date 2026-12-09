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
]