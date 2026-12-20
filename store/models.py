import os

from django.contrib.auth.models import User
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import models
from django.db.models.signals import post_delete
from django.dispatch import receiver
from django.utils import timezone


class Category(models.Model):
    name = models.CharField(max_length=100)
    slug = models.SlugField(unique=True)
    image = models.ImageField(upload_to='categories/', blank=True, null=True)
    sort_order = models.PositiveIntegerField(default=0, db_index=True)

    class Meta:
        verbose_name_plural = 'Categories'
        ordering = ['sort_order', 'id']

    def __str__(self):
        return self.name


class Product(models.Model):
    category = models.ForeignKey(
        Category,
        on_delete=models.CASCADE,
        related_name='products'
    )
    name = models.CharField(max_length=150)
    image = models.ImageField(upload_to='products/', blank=True, null=True)
    details = models.TextField(
        blank=True,
        help_text="Product ki quality, freshness, storage ya pack details likhein."
    )
    is_available = models.BooleanField(default=True)

    def default_variant(self):
        return self.variants.first()

    def __str__(self):
        return self.name


class ProductImage(models.Model):
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='gallery_images'
    )
    image = models.ImageField(upload_to='products/gallery/')
    sort_order = models.PositiveIntegerField(default=0, db_index=True)

    class Meta:
        ordering = ['sort_order', 'id']

    def __str__(self):
        return f"{self.product.name} - Gallery #{self.id}"


class ProductVariant(models.Model):
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name='variants'
    )
    label = models.CharField(max_length=50)  # jaise '500 g', '1 kg', '2 x 500 g'
    price = models.PositiveIntegerField()
    mrp = models.PositiveIntegerField(blank=True, null=True)

    def discount_percent(self):
        if self.mrp and self.mrp > self.price:
            return round(((self.mrp - self.price) / self.mrp) * 100)
        return 0

    def __str__(self):
        return f"{self.product.name} - {self.label} (₹{self.price})"


class CustomerProfile(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    full_name = models.CharField(max_length=120)
    mobile_no = models.CharField(max_length=15, unique=True)
    address = models.TextField(blank=True)

    def __str__(self):
        return f"{self.full_name} ({self.mobile_no})"


class Order(models.Model):
    STATUS_CHOICES = [
        ('Pending', 'Pending'),
        ('Confirmed', 'Confirmed'),
        ('Out for Delivery', 'Out for Delivery'),
        ('Delivered', 'Delivered'),
        ('Cancelled', 'Cancelled'),
    ]

    user = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name='orders'
    )
    full_name = models.CharField(max_length=120)
    mobile_no = models.CharField(max_length=15)
    address = models.TextField()
    item_total = models.PositiveIntegerField()
    delivery_fee = models.PositiveIntegerField(default=0)
    total_amount = models.PositiveIntegerField()
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default='Pending')

    # Order Dashboard & Delivery Portal fields
    delivery_date = models.DateField(blank=True, null=True)
    delivery_time = models.CharField(max_length=80, blank=True, default='')
    delivery_partner = models.ForeignKey(
        User,
        on_delete=models.SET_NULL,
        blank=True,
        null=True,
        related_name='assigned_deliveries'
    )
    delivered_at = models.DateTimeField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def save(self, *args, **kwargs):
        if self.status == 'Delivered' and self.delivered_at is None:
            self.delivered_at = timezone.now()
        elif self.status != 'Delivered':
            self.delivered_at = None
        super().save(*args, **kwargs)

    def __str__(self):
        return f"Order #{self.id} - {self.full_name} (₹{self.total_amount})"


class OrderItem(models.Model):
    order = models.ForeignKey(
        Order,
        on_delete=models.CASCADE,
        related_name='items'
    )
    variant = models.ForeignKey(
        ProductVariant,
        on_delete=models.SET_NULL,
        blank=True,
        null=True
    )
    product_name = models.CharField(max_length=150)
    variant_label = models.CharField(max_length=50)
    unit_price = models.PositiveIntegerField()
    qty = models.PositiveIntegerField()
    subtotal = models.PositiveIntegerField()

    def __str__(self):
        return f"{self.product_name} ({self.variant_label}) x {self.qty}"


class StoreSetting(models.Model):
    show_promo_strip = models.BooleanField(
        default=True,
        help_text="Home page par banner strip chalane ya hatane ke liye tick/untick karein."
    )
    banner_interval_seconds = models.PositiveIntegerField(
        default=4,
        validators=[MinValueValidator(1), MaxValueValidator(60)],
        help_text="Kitne second baad agla banner badle (1 se 60 second)."
    )
    all_category_image = models.ImageField(
        upload_to='categories/',
        blank=True,
        null=True,
        help_text="Optional: sidebar mein 'All' category ke liye icon/photo."
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name = 'Store Banner Setting'
        verbose_name_plural = 'Store Banner Settings'

    def __str__(self):
        state = "ON" if self.show_promo_strip else "OFF"
        return f"Banner Strip: {state} ({self.banner_interval_seconds}s)"


class PromoBanner(models.Model):
    title = models.CharField(
        max_length=120,
        blank=True,
        help_text="Optional: agar image ke upar pehle se text likha hai toh khaali chhod sakte hain."
    )
    subtitle = models.CharField(max_length=220, blank=True)
    image = models.ImageField(upload_to='banners/', blank=True, null=True)
    link_url = models.CharField(
        max_length=255,
        blank=True,
        help_text="Optional: click karne par kis page/category par jaye (e.g. /category/fresh-vegetables/)"
    )
    is_active = models.BooleanField(default=True)
    sort_order = models.PositiveIntegerField(default=0, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['sort_order', 'id']

    def __str__(self):
        label = self.title or (os.path.basename(self.image.name) if self.image else f"Banner #{self.id}")
        return f"{label} ({'Active' if self.is_active else 'Hidden'})"


@receiver(post_delete, sender=Product)
def cleanup_product_image_on_delete(sender, instance, **kwargs):
    if instance.image and instance.image.name:
        file_name = instance.image.name
        if (
            not Product.objects.filter(image=file_name).exists()
            and not ProductImage.objects.filter(image=file_name).exists()
        ):
            instance.image.delete(save=False)


@receiver(post_delete, sender=ProductImage)
def cleanup_gallery_image_on_delete(sender, instance, **kwargs):
    if instance.image and instance.image.name:
        file_name = instance.image.name
        if (
            not Product.objects.filter(image=file_name).exists()
            and not ProductImage.objects.filter(image=file_name).exists()
        ):
            instance.image.delete(save=False)


@receiver(post_delete, sender=PromoBanner)
def cleanup_banner_image_on_delete(sender, instance, **kwargs):
    if instance.image and instance.image.name:
        file_name = instance.image.name
        if not PromoBanner.objects.filter(image=file_name).exists():
            instance.image.delete(save=False)


@receiver(post_delete, sender=StoreSetting)
def cleanup_store_setting_image_on_delete(sender, instance, **kwargs):
    if instance.all_category_image and instance.all_category_image.name:
        file_name = instance.all_category_image.name
        if (
            not StoreSetting.objects.filter(all_category_image=file_name).exists()
            and not Category.objects.filter(image=file_name).exists()
        ):
            instance.all_category_image.delete(save=False)