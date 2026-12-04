from django.contrib.auth.decorators import login_required

@login_required
def return_product(request):
    context = {}
    if request.method == 'POST':
        barcode = request.POST.get('barcode')
        unit_type = request.POST.get('unit_type', 'BOX')  # Read unit_type from POST data
        if not barcode:
            context['error'] = 'Barcode is required.'
            return render(request, 'pharmacy/return_product.html', context)
        # Find the most recent sale item with this barcode and unit_type
        try:
            medicine = Medicine.objects.get(barcode_number=barcode)
        except Medicine.DoesNotExist:
            context['error'] = 'No medicine found with this barcode.'
            return render(request, 'pharmacy/return_product.html', context)

        sale_item = SaleItem.objects.filter(medicine=medicine, sale__is_completed=True, unit_type=unit_type).order_by('-sale__created_at').first()
        if not sale_item:
            context['error'] = 'No completed sale found for this product and unit type.'
            return render(request, 'pharmacy/return_product.html', context)

        # Add back to stock (StockEntry)
        stock_entry, created = StockEntry.objects.get_or_create(
            medicine=medicine,
            expiration_date=sale_item.expiry_date,
            defaults={'quantity': 0}
        )
        if sale_item.unit_type == 'STRIP':
            # Add strips back to strips_remaining
            if stock_entry.strips_remaining is None:
                stock_entry.strips_remaining = stock_entry.quantity * medicine.strips_per_box
            stock_entry.strips_remaining += sale_item.quantity
            # Update box quantity based on strips
            stock_entry.quantity = stock_entry.strips_remaining // medicine.strips_per_box
        else:
            # Add boxes back
            stock_entry.quantity += sale_item.quantity
            # Also update strips_remaining
            if stock_entry.strips_remaining is None:
                stock_entry.strips_remaining = stock_entry.quantity * medicine.strips_per_box
            stock_entry.strips_remaining += sale_item.quantity * medicine.strips_per_box
        stock_entry.save()
        medicine.update_stock()

        # Save reference to parent sale before deleting item
        parent_sale = sale_item.sale
        # Remove the sale item (or mark as returned)
        sale_item.delete()

        # Recalculate sale total, and if no items left, set as not completed and zero amount
        if parent_sale.items.exists():
            parent_sale.calculate_total()
        else:
            parent_sale.total_amount = 0
            parent_sale.is_completed = False
            parent_sale.save()

        context['success'] = f"Product '{medicine.name}' returned successfully. Stock and sales updated."
    return render(request, 'pharmacy/return_product.html', context)
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse
from django.contrib.auth.decorators import login_required
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib import messages
from django.conf import settings
from django.urls import reverse
import os
import subprocess
import logging

# Set up logging
logger = logging.getLogger(__name__)

from django.urls import reverse_lazy
from django.views.generic import ListView, DetailView, CreateView, UpdateView, DeleteView, View, TemplateView
from django.contrib.auth.mixins import LoginRequiredMixin
from django.db.models import F, Sum, Count, Avg, Max, Q, Case, When, DecimalField, Value, IntegerField
from django.db.models.functions import ExtractMonth, TruncDate, TruncMonth
from django.utils import timezone
from django.db import transaction
from django.http import JsonResponse, HttpResponse
from django.views.decorators.http import require_POST, require_http_methods
from .models import Medicine, StockEntry, Sale, SaleItem, Supplier, Purchase, Customer, Prescription, SearchHistory, ProfitAnalytics
from .forms import (
    MedicineForm, SupplierForm, PurchaseForm, PurchaseItemForm, 
    CustomerForm, CustomerSearchForm, PrescriptionForm, PrescriptionItemFormSet,
    CustomUserCreationForm, UserProfileForm, ChangePasswordForm
)
from django.contrib.auth.forms import UserCreationForm
from .mixins import RoleRequiredMixin
import csv
from datetime import datetime, timedelta
from django.core.exceptions import ValidationError
from decimal import Decimal, InvalidOperation
import statistics
import json


def select_stock_entry_for_expiration(medicine, exp_date, unit_type='BOX', needed_qty=1):
    """
    Return a StockEntry for given medicine+expiration that has available stock.
    Prefers entries with has_stock (quantity>0 or strips_remaining>0) and
    returns the first entry that can fulfill needed_qty for the requested unit.
    """
    entries = StockEntry.objects.filter(
        medicine=medicine,
        expiration_date=exp_date
    ).annotate(
        has_stock=Case(
            When(Q(quantity__gt=0) | Q(strips_remaining__gt=0), then=Value(1)),
            default=Value(0),
            output_field=IntegerField()
        )
    ).order_by('-has_stock', '-created_at')

    for entry in entries:
        if unit_type == 'STRIP':
            available = entry.strips_remaining if entry.strips_remaining is not None else entry.quantity * medicine.strips_per_box
            if available >= needed_qty:
                return entry
        else:
            if entry.quantity >= needed_qty:
                return entry
    return None

# List all medicines
class MedicineListView(ListView):
    model = Medicine
    template_name = 'pharmacy/medicine_list.html'
    context_object_name = 'medicines'
    paginate_by = 12

# Show medicine details
class MedicineDetailView(DetailView):
    model = Medicine
    template_name = 'pharmacy/medicine_detail.html'

# Add new medicine
class MedicineCreateView(LoginRequiredMixin, CreateView):
    model = Medicine
    template_name = 'pharmacy/medicine_form.html'
    form_class = MedicineForm
    success_url = reverse_lazy('pharmacy:medicine_list')

    def get_initial(self):
        initial = super().get_initial()
        # Pre-fill barcode from URL parameter if it exists
        barcode = self.request.GET.get('barcode')
        if barcode:
            initial['barcode_number'] = barcode
        return initial

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, 'Medicine added successfully! Please add initial stock.')
        return redirect('pharmacy:update_stock', barcode=self.object.barcode_number)

# Edit medicine
class MedicineUpdateView(LoginRequiredMixin, UpdateView):
    model = Medicine
    template_name = 'pharmacy/medicine_form.html'
    form_class = MedicineForm
    success_url = reverse_lazy('pharmacy:medicine_list')

    def form_valid(self, form):
        messages.success(self.request, 'Medicine updated successfully!')
        return super().form_valid(form)

# Delete medicine
class MedicineDeleteView(LoginRequiredMixin, DeleteView):
    model = Medicine
    template_name = 'pharmacy/medicine_confirm_delete.html'
    success_url = reverse_lazy('pharmacy:medicine_list')

    def delete(self, request, *args, **kwargs):
        messages.success(request, 'Medicine deleted successfully!')
        return super().delete(request, *args, **kwargs)

def home(request):
    return render(request, 'pharmacy/home.html', {
        'title': 'Welcome to Elersraa Pharmacy',
    })

# Add this class to your existing views
class SignUpView(CreateView):
    form_class = CustomUserCreationForm
    success_url = reverse_lazy('login')
    template_name = 'pharmacy/signup.html'

    def form_valid(self, form):
        response = super().form_valid(form)
        messages.success(self.request, 'Account created successfully! Please login.')
        return response

# Add these new views
@login_required
def stock_management(request):
    return render(request, 'pharmacy/stock_management.html')

@require_POST
@login_required
def update_stock(request):
    from django.db.models import Sum, F

    # Add debug prints
    print("Received POST request")
    print("POST data:", request.POST)
    
    try:
        barcode = request.POST.get('barcode')
        quantity = int(request.POST.get('quantity', 1))
        expiration_date = request.POST.get('expiration_date')
        
        print(f"Processing: barcode={barcode}, quantity={quantity}, expiration_date={expiration_date}")
        
        if not barcode:
            return JsonResponse({
                'success': False,
                'error': 'Barcode is required'
            }, status=400)

        try:
            medicine = Medicine.objects.get(barcode_number=barcode)
            print(f"Found medicine: {medicine.name}")
            
            # Create or merge stock entry for same medicine+expiration_date
            stock_entry, created = StockEntry.objects.get_or_create(
                medicine=medicine,
                expiration_date=expiration_date,
                defaults={'quantity': quantity, 'strips_remaining': quantity * medicine.strips_per_box}
            )
            if not created:
                # Merge into existing entry: increment quantity and strips_remaining
                stock_entry.quantity = (stock_entry.quantity or 0) + quantity
                if stock_entry.strips_remaining is None:
                    stock_entry.strips_remaining = stock_entry.quantity * medicine.strips_per_box
                else:
                    stock_entry.strips_remaining = (stock_entry.strips_remaining or 0) + (quantity * medicine.strips_per_box)
                stock_entry.save()
                print(f"Merged into existing stock entry: {stock_entry}")
            else:
                print(f"Created stock entry: {stock_entry}")
            
            # Update stock based on non-expired entries
            new_stock = medicine.update_stock()
            print(f"Updated stock to: {new_stock}")
            
            return JsonResponse({
                'success': True,
                'medicine': {
                    'name': medicine.name,
                    'new_stock': medicine.stock,
                    'price': str(medicine.price),
                    'expiration_date': expiration_date
                }
            })
        except Medicine.DoesNotExist:
            print(f"Medicine not found for barcode: {barcode}")
            return JsonResponse({
                'success': False,
                'error': 'Medicine not found',
                'redirect_url': reverse('pharmacy:medicine_add') + f'?barcode={barcode}'
            }, status=404)
            
    except Exception as e:
        print(f"Error occurred: {str(e)}")
        return JsonResponse({
            'success': False,
            'error': str(e)
        }, status=500)

@login_required
def stock_view(request):
    today = timezone.now().date()
    
    # Get all medicines with their stock entries
    medicines = Medicine.objects.prefetch_related(
        'stock_entries'
    ).all()
    
    # Prepare stock data
    stock_data = []
    for medicine in medicines:
        # Get all stock entries for this medicine
        stock_entries = medicine.stock_entries.all()
        
        # Ensure stock is up to date
        medicine.update_stock()
        
        # Calculate expired and near-expiry stock
        expired_stock = stock_entries.filter(
            expiration_date__lt=today
        ).aggregate(
            total=Sum('quantity')
        )['total'] or 0
        
        near_expiry_stock = stock_entries.filter(
            expiration_date__range=[today, today + timezone.timedelta(days=30)]
        ).aggregate(
            total=Sum('quantity')
        )['total'] or 0
        
        stock_data.append({
            'medicine': medicine,
            'total_stock': medicine.stock,
            'expired_stock': expired_stock,
            'near_expiry_stock': near_expiry_stock,
            'stock_entries': stock_entries,
        })
    
    context = {
        'stock_data': stock_data,
        'today': today,
    }
    return render(request, 'pharmacy/stock_view.html', context)

@login_required
def update_existing_stock(request, barcode):
    medicine = get_object_or_404(Medicine, barcode_number=barcode)
    today = timezone.now().date()
    
    if request.method == 'POST':
        quantity = int(request.POST.get('quantity', 0))
        expiration_date = request.POST.get('expiration_date')
        
        if quantity and expiration_date:
            try:
                exp_date = timezone.datetime.strptime(expiration_date, '%Y-%m-%d').date()
                
                # Validate expiration date
                if exp_date <= today:
                    messages.error(request, 'Expiration date must be in the future')
                    return redirect('pharmacy:update_existing_stock', barcode=barcode)
                
                # Create or merge stock entry for this medicine+expiration
                stock_entry, created = StockEntry.objects.get_or_create(
                    medicine=medicine,
                    expiration_date=exp_date,
                    defaults={'quantity': quantity, 'strips_remaining': quantity * medicine.strips_per_box}
                )
                if not created:
                    stock_entry.quantity = (stock_entry.quantity or 0) + quantity
                    if stock_entry.strips_remaining is None:
                        stock_entry.strips_remaining = stock_entry.quantity * medicine.strips_per_box
                    else:
                        stock_entry.strips_remaining = (stock_entry.strips_remaining or 0) + (quantity * medicine.strips_per_box)
                    stock_entry.save()
                
                # Update stock based on non-expired entries
                new_stock = medicine.update_stock()
                
                messages.success(request, f'Updated stock for {medicine.name}. New total: {new_stock}')
                return redirect('pharmacy:stock_view')
                
            except ValueError:
                messages.error(request, 'Invalid expiration date format')
    
    context = {
        'medicine': medicine,
        'stock_entries': medicine.stock_entries.all().order_by('expiration_date'),
        'today': today,
        'strips_in_stock': medicine.strips_in_stock,
    }
    return render(request, 'pharmacy/update_existing_stock.html', context)

@login_required
def check_barcode(request, barcode=None):
    # Get barcode from query parameters if not in URL
    barcode = barcode or request.GET.get('barcode')
    
    if not barcode:
        messages.error(request, 'Please provide a barcode')
        return redirect('pharmacy:stock_scan')
        
    try:
        medicine = Medicine.objects.filter(barcode_number=barcode).first()
        
        if medicine:
            # Medicine exists - redirect to update stock
            return redirect('pharmacy:update_stock', barcode=barcode)
        else:
            # Medicine doesn't exist - redirect to add new
            return redirect(f"{reverse('pharmacy:medicine_add')}?barcode={barcode}")
            
    except Exception as e:
        messages.error(request, f'Error: {str(e)}')
        return redirect('pharmacy:stock_scan')

@login_required
def stock_scan(request):
    return render(request, 'pharmacy/stock_scan.html')

@login_required
def update_stock(request, barcode):
    medicine = get_object_or_404(Medicine, barcode_number=barcode)
    today = timezone.now().date()
    
    if request.method == 'POST':
        quantities = request.POST.getlist('quantity[]')
        expiration_dates = request.POST.getlist('expiration_date[]')
        
        if not all(expiration_dates):
            messages.error(request, 'Expiration date is required for all entries')
            return redirect('pharmacy:update_stock', barcode=barcode)

        if quantities and expiration_dates and len(quantities) == len(expiration_dates):
            total_added = 0
            
            # Validate and create stock entries
            for quantity, expiration_date in zip(quantities, expiration_dates):
                try:
                    quantity = int(quantity)
                    exp_date = timezone.datetime.strptime(expiration_date, '%Y-%m-%d').date()
                    
                    # Validate expiration date
                    if exp_date <= today:
                        messages.error(request, 'Expiration date must be in the future')
                        return redirect('pharmacy:update_stock', barcode=barcode)

                    # Only create/merge stock entries when quantity > 0
                    if quantity > 0:
                        stock_entry, created = StockEntry.objects.get_or_create(
                            medicine=medicine,
                            expiration_date=exp_date,
                            defaults={'quantity': quantity, 'strips_remaining': quantity * medicine.strips_per_box}
                        )
                        if not created:
                            stock_entry.quantity = (stock_entry.quantity or 0) + quantity
                            if stock_entry.strips_remaining is None:
                                stock_entry.strips_remaining = stock_entry.quantity * medicine.strips_per_box
                            else:
                                stock_entry.strips_remaining = (stock_entry.strips_remaining or 0) + (quantity * medicine.strips_per_box)
                        stock_entry.save()
                        total_added += quantity
                except (ValueError, TypeError):
                    messages.error(request, 'Invalid quantity or expiration date format')
                    return redirect('pharmacy:update_stock', barcode=barcode)
            
            # Update stock based on non-expired entries
            new_stock = medicine.update_stock()
            
            messages.success(
                request, 
                f'Added {total_added} units to {medicine.name} with different expiration dates. New total: {new_stock}'
            )
            return redirect(
                reverse('pharmacy:update_stock', kwargs={'barcode': barcode})
                + f'?auto_print=1&copies={total_added}'
            )
        else:
            messages.error(request, 'Please provide valid quantities and expiration dates for all entries')
    
    context = {
        'medicine': medicine,
        'stock_entries': medicine.stock_entries.all().order_by('-created_at'),
        'total_stock': medicine.stock,
        'today': today,
    }
    return render(request, 'pharmacy/update_stock.html', context)

@login_required
def pos_view(request):
    """View for the Point of Sale (POS) system"""
    if request.method == 'POST':
        if request.POST.get('action') == 'cancel':
            # Clear the cart and customer
            request.session['cart'] = []
            request.session['selected_customer_id'] = None
            request.session.modified = True
            messages.success(request, 'Sale cancelled successfully')
            return redirect('pharmacy:pos')
        elif request.POST.get('customer_id') is not None:
            # AJAX customer selection
            customer_id = request.POST.get('customer_id')
            if customer_id:
                try:
                    # Validate customer exists
                    customer = Customer.objects.get(id=customer_id)
                    request.session['selected_customer_id'] = customer_id
                    
                    # Update cart prices with new customer
                    cart = request.session.get('cart', [])
                    updated_cart = []
                    for item in cart:
                        medicine = Medicine.objects.get(id=item['medicine_id'])
                        original_price = medicine.get_strip_price() if item['unit_type'] == 'STRIP' else medicine.price
                        
                        # Calculate discounted price based on customer type
                        if customer.customer_type == 'FAMILY':
                            # Calculate minimum profitable price
                            discounted_price = medicine.purchase_price * Decimal('1.10')  # Cost + 10%
                            if item['unit_type'] == 'STRIP':
                                discounted_price = discounted_price / medicine.strips_per_box
                        else:
                            discount = customer.discount_percentage / 100
                            discounted_price = original_price * (1 - discount)
                            # Ensure price doesn't go below cost + 10%
                            min_price = medicine.purchase_price * Decimal('1.10')
                            if item['unit_type'] == 'STRIP':
                                min_price = min_price / medicine.strips_per_box
                            if discounted_price < min_price:
                                discounted_price = min_price
                        
                        item['original_price'] = float(original_price)
                        item['discounted_price'] = float(discounted_price)
                        item['total'] = float(discounted_price * item['quantity'])
                        updated_cart.append(item)
                    
                    request.session['cart'] = updated_cart
                    request.session.modified = True
                    
                except Customer.DoesNotExist:
                    pass
            else:
                # Clear customer selection
                request.session['selected_customer_id'] = None
                request.session.modified = True
            return JsonResponse({'status': 'ok'})
    
    # Get cart from session
    cart = request.session.get('cart', [])
    
    # Calculate totals
    original_total = sum(float(item['original_price'] * item['quantity']) for item in cart)
    cart_total = sum(float(item['total']) for item in cart)
    
    # Get customer from session
    customer_id = request.session.get('selected_customer_id')
    customer = None
    if customer_id:
        try:
            customer = Customer.objects.get(id=customer_id)
        except Customer.DoesNotExist:
            request.session['selected_customer_id'] = None
            
    # Expiry alert (default 90 days) - show only to staff to minimize noise
    expiry_alert_days = getattr(settings, 'EXPIRY_ALERT_DAYS', 90)
    expiring_count = 0
    expiring_items = []  # top 3 soonest
    if request.user.is_staff:
        today = timezone.now().date()
        soon = today + timezone.timedelta(days=expiry_alert_days)
        # Count distinct medicines with non-zero stock that expire soon
        expiring_count = StockEntry.objects.filter(
            expiration_date__range=[today, soon],
            quantity__gt=0
        ).values_list('medicine', flat=True).distinct().count()
        # Get up to top 3 soonest stock entries (select_related to avoid extra queries)
        qs = StockEntry.objects.filter(
            expiration_date__range=[today, soon],
            quantity__gt=0
        ).select_related('medicine').order_by('expiration_date')[:3]
        for entry in qs:
            days_left = (entry.expiration_date - today).days
            expiring_items.append({
                'name': entry.medicine.name,
                'expiration_date': entry.expiration_date,
                'days_left': days_left,
            })

    context = {
        'cart': cart,
        'original_total': original_total,
        'cart_total': cart_total,
        'selected_customer': customer,
        'expiring_count': expiring_count,
        'expiry_alert_days': expiry_alert_days,
        'expiring_items': expiring_items,
    }
    
    return render(request, 'pharmacy/pos.html', context)    

@login_required
def pos_remove_item(request, item_id):
    if request.method == 'POST':
        cart = request.session.get('cart', [])
        try:
            if 0 <= item_id < len(cart):
                cart.pop(item_id)
                request.session['cart'] = cart
                request.session.modified = True
                messages.success(request, 'Item removed from cart')
            else:
                messages.error(request, 'Invalid item')
        except Exception as e:
            messages.error(request, f'Error removing item: {str(e)}')
    return redirect('pharmacy:pos')

@login_required
@require_POST
def pos_update_item(request, item_id):
    """Update quantity and unit type for an existing cart item."""
    cart = request.session.get('cart', [])

    if not 0 <= item_id < len(cart):
        messages.error(request, 'Invalid cart item')
        return redirect('pharmacy:pos')

    try:
        quantity = int(request.POST.get('quantity', 1))
        unit_type = request.POST.get('unit_type', 'BOX').upper()
        if quantity < 1:
            messages.error(request, 'Quantity must be at least 1')
            return redirect('pharmacy:pos')
        if unit_type not in ('BOX', 'STRIP'):
            messages.error(request, 'Invalid unit type')
            return redirect('pharmacy:pos')

        item = cart[item_id]
        medicine = Medicine.objects.get(id=item['medicine_id'])

        if unit_type == 'STRIP' and not medicine.can_sell_strips:
            messages.error(request, f'Cannot sell {medicine.name} by strip')
            return redirect('pharmacy:pos')

        expiration_date = item.get('expiration_date')
        if not expiration_date:
            messages.error(request, 'Expiration date missing for this cart item')
            return redirect('pharmacy:pos')

        if isinstance(expiration_date, str):
            try:
                exp_date_obj = timezone.datetime.strptime(expiration_date, '%Y-%m-%d').date()
            except Exception:
                exp_date_obj = timezone.datetime.strptime(expiration_date, '%d/%m/%Y').date()
        else:
            exp_date_obj = expiration_date

        stock_entry = select_stock_entry_for_expiration(medicine, exp_date_obj, unit_type, quantity)
        if not stock_entry:
            messages.error(request, f'Not enough stock for {medicine.name} in the selected unit')
            return redirect('pharmacy:pos')

        reserved_quantity = 0
        for other_index, other_item in enumerate(cart):
            if other_index == item_id:
                continue
            if other_item.get('medicine_id') != medicine.id:
                continue
            if str(other_item.get('expiration_date')) != str(expiration_date):
                continue
            if other_item.get('unit_type') == unit_type:
                reserved_quantity += int(other_item.get('quantity', 0))

        if unit_type == 'STRIP':
            available_quantity = stock_entry.strips_remaining
            if available_quantity is None:
                available_quantity = stock_entry.quantity * medicine.strips_per_box
        else:
            available_quantity = stock_entry.quantity

        if quantity + reserved_quantity > available_quantity:
            messages.error(request, f'Not enough stock for {medicine.name}; another cart item already reserves some of it')
            return redirect('pharmacy:pos')

        original_price = medicine.get_strip_price() if unit_type == 'STRIP' else medicine.price

        customer = None
        customer_id = request.session.get('selected_customer_id')
        if customer_id:
            try:
                customer = Customer.objects.get(id=customer_id)
            except Customer.DoesNotExist:
                customer = None

        min_profitable_price = medicine.purchase_price * Decimal('1.10')
        if unit_type == 'STRIP':
            min_profitable_price = min_profitable_price / medicine.strips_per_box

        if customer:
            if customer.customer_type == 'FAMILY':
                discounted_price = min_profitable_price
            else:
                discount = customer.discount_percentage / 100
                discounted_price = original_price * (1 - discount)
                if discounted_price < min_profitable_price:
                    discounted_price = min_profitable_price
        else:
            discounted_price = original_price

        item['quantity'] = quantity
        item['unit_type'] = unit_type
        item['original_price'] = float(original_price)
        item['discounted_price'] = float(discounted_price)
        item['total'] = float(discounted_price * quantity)

        cart[item_id] = item
        request.session['cart'] = cart
        request.session.modified = True
        messages.success(request, f'Updated {medicine.name} in cart')
    except (Medicine.DoesNotExist, ValueError, ValidationError):
        messages.error(request, 'Could not update cart item')

    return redirect('pharmacy:pos')


@login_required
@require_POST
def pos_complete_sale(request):
    """Complete the sale and clear the cart"""
    try:
        cart = request.session.get('cart', [])
        if not cart:
            messages.error(request, 'Cart is empty')
            return redirect('pharmacy:pos')

        cart_updates_json = request.POST.get('cart_updates', '[]')
        try:
            cart_updates = json.loads(cart_updates_json)
        except Exception:
            cart_updates = []

        if cart_updates:
            customer_id = request.session.get('selected_customer_id')
            customer_for_prices = Customer.objects.filter(id=customer_id).first() if customer_id else None

            for update in cart_updates:
                try:
                    item_id = int(update['item_id'])
                    quantity = int(update['quantity'])
                    unit_type = str(update['unit_type']).upper()
                except Exception:
                    raise ValidationError('Invalid cart edit')

                if not 0 <= item_id < len(cart):
                    raise ValidationError('Invalid cart item')
                if quantity < 1:
                    raise ValidationError('Quantity must be at least 1')
                if unit_type not in ('BOX', 'STRIP'):
                    raise ValidationError('Invalid unit type')

                item = cart[item_id]
                medicine = Medicine.objects.get(id=item['medicine_id'])
                if unit_type == 'STRIP' and not medicine.can_sell_strips:
                    raise ValidationError(f'Cannot sell {medicine.name} by strip')

                expiration_date = item.get('expiration_date')
                if not expiration_date:
                    raise ValidationError(f'Expiration date missing for {medicine.name}')

                if isinstance(expiration_date, str):
                    try:
                        exp_date_obj = timezone.datetime.strptime(expiration_date, '%Y-%m-%d').date()
                    except Exception:
                        exp_date_obj = timezone.datetime.strptime(expiration_date, '%d/%m/%Y').date()
                else:
                    exp_date_obj = expiration_date

                stock_entry = select_stock_entry_for_expiration(medicine, exp_date_obj, unit_type, quantity)
                if not stock_entry:
                    raise ValidationError(f'Not enough stock for {medicine.name}')

                reserved_quantity = 0
                for other_index, other_item in enumerate(cart):
                    if other_index == item_id:
                        continue
                    if other_item.get('medicine_id') != medicine.id:
                        continue
                    if str(other_item.get('expiration_date')) != str(expiration_date):
                        continue
                    if other_item.get('unit_type') == unit_type:
                        reserved_quantity += int(other_item.get('quantity', 0))

                if unit_type == 'STRIP':
                    available_quantity = stock_entry.strips_remaining
                    if available_quantity is None:
                        available_quantity = stock_entry.quantity * medicine.strips_per_box
                else:
                    available_quantity = stock_entry.quantity

                if quantity + reserved_quantity > available_quantity:
                    raise ValidationError(f'Not enough stock for {medicine.name}; another cart item reserves some of it')

                original_price = medicine.get_strip_price() if unit_type == 'STRIP' else medicine.price
                min_profitable_price = medicine.purchase_price * Decimal('1.10')
                if unit_type == 'STRIP':
                    min_profitable_price = min_profitable_price / medicine.strips_per_box

                if customer_for_prices:
                    if customer_for_prices.customer_type == 'FAMILY':
                        discounted_price = min_profitable_price
                    else:
                        discount = customer_for_prices.discount_percentage / 100
                        discounted_price = original_price * (1 - discount)
                        if discounted_price < min_profitable_price:
                            discounted_price = min_profitable_price
                else:
                    discounted_price = original_price

                item['quantity'] = quantity
                item['unit_type'] = unit_type
                item['original_price'] = float(original_price)
                item['discounted_price'] = float(discounted_price)
                item['total'] = float(discounted_price * quantity)
                cart[item_id] = item

            request.session['cart'] = cart
            request.session.modified = True

        payment_method = request.POST.get('payment_method', 'CASH')
        customer_id = request.POST.get('customer_id')
        customer = Customer.objects.get(id=customer_id) if customer_id else None


        # Apply manual discount percentage if provided
        discount_percentage = 0
        try:
            discount_percentage = float(request.POST.get('discount_percentage', 0))
        except Exception:
            discount_percentage = 0

        subtotal = sum(float(item['total']) for item in cart)
        discount_amount = subtotal * (discount_percentage / 100)
        total_amount = subtotal - discount_amount

        cash_given = request.POST.get('cash_given')
        try:
            cash_given = float(cash_given) if cash_given not in [None, ''] else total_amount
        except Exception:
            cash_given = total_amount
        change_return = cash_given - total_amount
        if change_return < 0:
            change_return = 0.0

        from .models import StockEntry as _StockEntry

        with transaction.atomic():
            # Create sale record
            sale = Sale.objects.create(
                customer=customer,
                payment_method=payment_method,
                total_amount=total_amount,
                cash_given=round(cash_given, 2),
                change_return=round(change_return, 2),
                user=request.user,
                is_completed=True
            )

            # Create sale items and update stock
            completed_items = []
            for item in cart:
                medicine = Medicine.objects.get(id=item['medicine_id'])
                exp_date = item.get('expiration_date')
                if not exp_date:
                    raise ValidationError(f'Expiration date missing for {medicine.name} in cart.')
                # Parse date string if needed
                if isinstance(exp_date, str):
                    try:
                        exp_date_obj = timezone.datetime.strptime(exp_date, '%Y-%m-%d').date()
                    except Exception:
                        exp_date_obj = timezone.datetime.strptime(exp_date, '%d/%m/%Y').date()
                else:
                    exp_date_obj = exp_date

                # Use row-level lock to avoid race conditions when decrementing stock
                # and keep the whole sale creation process atomic.
                candidate = select_stock_entry_for_expiration(medicine, exp_date_obj, item['unit_type'], item['quantity'])
                if not candidate:
                    raise ValidationError(f'No stock entry with available quantity found for {medicine.name} with expiration {exp_date}')

                # Reload the candidate with select_for_update to lock the row
                stock_entry = _StockEntry.objects.select_for_update().get(id=candidate.id)

                if item['unit_type'] == 'STRIP':
                    if stock_entry.strips_remaining is None:
                        stock_entry.strips_remaining = stock_entry.quantity * medicine.strips_per_box
                    if item['quantity'] > stock_entry.strips_remaining:
                        raise ValidationError(f'Not enough strips for {medicine.name} (exp {exp_date})')
                    stock_entry.strips_remaining -= item['quantity']
                    stock_entry.quantity = stock_entry.strips_remaining // medicine.strips_per_box
                else:
                    if item['quantity'] > stock_entry.quantity:
                        raise ValidationError(f'Not enough boxes for {medicine.name} (exp {exp_date})')
                    stock_entry.quantity -= item['quantity']
                    if stock_entry.strips_remaining is None:
                        stock_entry.strips_remaining = stock_entry.quantity * medicine.strips_per_box
                    stock_entry.strips_remaining -= item['quantity'] * medicine.strips_per_box

                # Save locked row; model save() will clamp negatives if any
                stock_entry.save()

                # Recalculate medicine stock within the same transaction to keep consistency
                medicine.update_stock()

                sale_item = SaleItem.objects.create(
                    sale=sale,
                    medicine=medicine,
                    quantity=item['quantity'],
                    unit_type=item['unit_type'],
                    price=item['discounted_price'],
                    expiry_date=stock_entry.expiration_date
                )
                completed_items.append(sale_item)

        # Add loyalty points if customer exists
        points_added = 0
        if customer:
            points_added = customer.add_points(total_amount)
            messages.success(
                request, 
                f'Added {points_added} points to {customer.name}\'s account!'
            )

        # Clear the cart
        request.session['cart'] = []
        request.session.modified = True
        
        # Add receipt data to session for printing
        request.session['completed_sale'] = {
            'id': sale.id,
            'customer': customer.name if customer else None,
            'items': [
                {
                    'name': item.medicine.name,
                    'quantity': item.quantity,
                    'unit_type': item.get_unit_type_display(),
                    'price': float(item.price),
                    'total': float(item.subtotal)
                }
                for item in completed_items
            ],
            'total': float(total_amount),
            'original_total': float(subtotal),
            'discounts_applied': discount_percentage > 0,
            'discount_percentage': discount_percentage,
            'discount_amount': float(discount_amount),
            'cash_given': float(cash_given),
            'change_return': float(change_return),
            'customer_type': customer.get_customer_type_display() if customer else None,
            'discount_info': (
                f'Manual discount {discount_percentage}%' if discount_percentage > 0 else None
            ),
            'points_added': points_added,
            'created_at': timezone.localtime(timezone.now()).strftime('%Y-%m-%d %H:%M:%S')
        }
        
        messages.success(request, f'Sale completed successfully. Sale ID: {sale.id}')

        # Print the invoice straight to the thermal printer (same device as the
        # barcode labels, loaded with the continuous receipt roll instead of the
        # die-cut label roll). A printer failure must not undo the sale, which is
        # already committed to the database at this point. Skipped entirely when
        # the cashier picks "Complete Sale (No Print)" — e.g. the label roll is
        # still loaded, or the printer isn't connected right now.
        if request.POST.get('action') != 'no_print':
            try:
                print_invoice_thermal(sale, request.session['completed_sale']['items'], request.session['completed_sale'])
            except Exception as e:
                logger.error(f"Failed to print invoice for sale {sale.id}: {e}", exc_info=True)
                messages.warning(request, 'تم حفظ البيع لكن حدث خطأ أثناء طباعة الفاتورة تلقائياً')

    except ValidationError as e:
        messages.error(request, str(e))
        return redirect('pharmacy:pos')
    except Exception as e:
        messages.error(request, f'Error completing sale: {str(e)}')
        return redirect('pharmacy:pos')
    
    # Return to POS page without calling invoice print
    return redirect('pharmacy:pos')

@login_required
@login_required
def sales_history(request):
    """Display sales history with pagination and optimized queries."""
    from django.db.models import Sum, Count, Prefetch
    from django.core.paginator import Paginator
    
    # Optimized query with prefetch and aggregate
    sales_qs = Sale.objects.filter(
        is_completed=True
    ).prefetch_related('items').annotate(
        item_count=Count('items')
    ).order_by('-created_at')
    
    # Pagination: 20 items per page
    paginator = Paginator(sales_qs, 20)
    page_num = request.GET.get('page', 1)
    page_obj = paginator.get_page(page_num)
    
    # Calculate totals using database aggregation (not Python loop)
    totals = Sale.objects.filter(is_completed=True).aggregate(
        total_count=Count('id'),
        total_revenue=Sum('total_amount')
    )
    
    context = {
        'sales': page_obj.object_list,
        'page_obj': page_obj,
        'total_sales': totals['total_count'] or 0,
        'total_revenue': totals['total_revenue'] or 0,
    }
    return render(request, 'pharmacy/sales_history.html', context)

@login_required
def sale_detail(request, sale_id):
    sale = get_object_or_404(Sale, id=sale_id, is_completed=True)
    
    context = {
        'sale': sale,
        'items': sale.items.select_related('medicine').all(),
        'total': sale.total_amount,
    }
    return render(request, 'pharmacy/sale_detail.html', context)


@login_required
def sale_edit(request, sale_id):
    sale = get_object_or_404(Sale, id=sale_id, is_completed=True)
    existing_medicine_ids = set(sale.items.values_list('medicine_id', flat=True))
    if request.method == 'GET':
        return render(request, 'pharmacy/sale_edit.html', {
            'sale': sale,
            'items': sale.items.select_related('medicine').all(),
            'medicines': Medicine.objects.filter(
                Q(is_active=True) | Q(id__in=existing_medicine_ids)
            ).order_by('name'),
        })

    medicine_ids = request.POST.getlist('medicine_id')
    quantities = request.POST.getlist('quantity')
    unit_types = request.POST.getlist('unit_type')
    if not medicine_ids or len(medicine_ids) != len(quantities) or len(medicine_ids) != len(unit_types):
        messages.error(request, 'Add at least one valid sale item.')
        return redirect('pharmacy:sale_edit', sale_id=sale.id)

    requested_items = []
    try:
        for medicine_id, quantity, unit_type in zip(medicine_ids, quantities, unit_types):
            if not medicine_id:
                continue
            quantity = int(quantity)
            unit_type = unit_type.upper()
            if quantity < 1:
                raise ValidationError('Quantity must be at least 1.')
            if unit_type not in ('BOX', 'STRIP'):
                raise ValidationError('Invalid sale unit.')
            medicine = Medicine.objects.get(pk=int(medicine_id))
            if not medicine.is_active and medicine.id not in existing_medicine_ids:
                raise ValidationError(f'{medicine.name} is inactive and cannot be added to a sale.')
            if unit_type == 'STRIP' and not medicine.can_sell_strips:
                raise ValidationError(f'{medicine.name} cannot be sold by strip.')
            requested_items.append((medicine, quantity, unit_type))

        if not requested_items:
            raise ValidationError('Add at least one item. To complete an exchange, add the replacement item.')

        with transaction.atomic():
            locked_sale = Sale.objects.select_for_update().get(pk=sale.pk, is_completed=True)
            old_items = list(
                SaleItem.objects.select_for_update()
                .filter(sale=locked_sale)
                .select_related('medicine')
            )
            previous_items_total = sum(
                (Decimal(item.price) * item.quantity for item in old_items),
                Decimal('0.00'),
            )
            previous_prices = {}
            for item in old_items:
                previous_prices.setdefault((item.medicine_id, item.unit_type), []).append(item.price)
            discount_factor = (
                locked_sale.total_amount / previous_items_total
                if previous_items_total else Decimal('1')
            )

            for item in old_items:
                stock_entry, _ = StockEntry.objects.select_for_update().get_or_create(
                    medicine=item.medicine,
                    expiration_date=item.expiry_date,
                    defaults={'quantity': 0},
                )
                if item.unit_type == 'STRIP':
                    if stock_entry.strips_remaining is None:
                        stock_entry.strips_remaining = stock_entry.quantity * item.medicine.strips_per_box
                    stock_entry.strips_remaining += item.quantity
                    stock_entry.quantity = stock_entry.strips_remaining // item.medicine.strips_per_box
                else:
                    stock_entry.quantity += item.quantity
                    if stock_entry.strips_remaining is not None:
                        stock_entry.strips_remaining += item.quantity * item.medicine.strips_per_box
                stock_entry.save()
                item.medicine.update_stock()
            SaleItem.objects.filter(sale=locked_sale).delete()

            replacement_total = Decimal('0.00')
            today = timezone.localdate()
            for medicine, quantity, unit_type in requested_items:
                previous_prices_for_item = previous_prices.get((medicine.id, unit_type), [])
                if previous_prices_for_item:
                    unit_price = previous_prices_for_item.pop(0)
                else:
                    unit_price = medicine.get_strip_price() if unit_type == 'STRIP' else medicine.price
                    minimum_price = medicine.purchase_price * Decimal('1.10')
                    if unit_type == 'STRIP':
                        minimum_price /= medicine.strips_per_box
                    customer = locked_sale.customer
                    if customer and customer.customer_type == 'FAMILY':
                        unit_price = minimum_price
                    elif customer:
                        unit_price = max(
                            unit_price * (Decimal('1') - customer.discount_percentage / Decimal('100')),
                            minimum_price,
                        )

                unit_price = (unit_price * discount_factor).quantize(Decimal('0.01'))
                remaining = quantity
                entries = StockEntry.objects.select_for_update().filter(
                    medicine=medicine,
                    expiration_date__gte=today,
                ).order_by('expiration_date', 'created_at')
                for stock_entry in entries:
                    if unit_type == 'STRIP':
                        if stock_entry.strips_remaining is None:
                            stock_entry.strips_remaining = stock_entry.quantity * medicine.strips_per_box
                        available = stock_entry.strips_remaining
                        taken = min(remaining, available)
                        if taken:
                            stock_entry.strips_remaining -= taken
                            stock_entry.quantity = stock_entry.strips_remaining // medicine.strips_per_box
                    else:
                        available = stock_entry.quantity
                        taken = min(remaining, available)
                        if taken:
                            stock_entry.quantity -= taken
                            if stock_entry.strips_remaining is not None:
                                stock_entry.strips_remaining -= taken * medicine.strips_per_box

                    if taken:
                        stock_entry.save()
                        SaleItem.objects.create(
                            sale=locked_sale,
                            medicine=medicine,
                            quantity=taken,
                            unit_type=unit_type,
                            price=unit_price,
                            expiry_date=stock_entry.expiration_date,
                        )
                        remaining -= taken
                    if remaining == 0:
                        break
                if remaining:
                    raise ValidationError(f'Not enough stock for {medicine.name}.')
                medicine.update_stock()
                replacement_total += unit_price * quantity

            replacement_total = replacement_total.quantize(Decimal('0.01'))
            cash_given = Decimal(request.POST.get('cash_given') or '0').quantize(Decimal('0.01'))
            if cash_given < replacement_total:
                raise ValidationError('Cash received must cover the updated sale total.')
            locked_sale.total_amount = replacement_total
            locked_sale.cash_given = cash_given
            locked_sale.change_return = cash_given - replacement_total
            locked_sale.save(update_fields=['total_amount', 'cash_given', 'change_return'])

        messages.success(request, f'Sale #{sale.id} updated and stock adjusted.')
        return redirect('pharmacy:sale_detail', sale_id=sale.id)
    except (Medicine.DoesNotExist, ValueError, TypeError, InvalidOperation, ValidationError) as error:
        messages.error(request, str(error) or 'Could not update this sale.')
    except Sale.DoesNotExist:
        messages.error(request, 'This sale is no longer available for editing.')
    return redirect('pharmacy:sale_edit', sale_id=sale.id)


@login_required
def dashboard(request):
    today = timezone.now().date()
    start_of_month = today.replace(day=1)
    
    # Sales Analytics
    daily_sales = Sale.objects.filter(
        created_at__date=today,
        is_completed=True
    )
    monthly_sales = Sale.objects.filter(
        created_at__date__gte=start_of_month,
        created_at__date__lte=today,
        is_completed=True
    )
    
    # Stock Analytics
    low_stock_threshold = 10  # We can make this configurable later
    low_stock = Medicine.objects.filter(stock__lte=low_stock_threshold)
    
    expiring_soon = StockEntry.objects.filter(
        expiration_date__range=[today, today + timezone.timedelta(days=30)],
        quantity__gt=0
    ).select_related('medicine')
    
    # Most sold medicines
    top_medicines = Medicine.objects.annotate(
        total_sold=Sum('saleitem__quantity')
    ).filter(total_sold__gt=0).order_by('-total_sold')[:5]
    
    context = {
        'today': today,
        'daily_sales_count': daily_sales.count(),
        'daily_revenue': daily_sales.aggregate(total=Sum('total_amount'))['total'] or 0,
        'monthly_sales_count': monthly_sales.count(),
        'monthly_revenue': monthly_sales.aggregate(total=Sum('total_amount'))['total'] or 0,
        'low_stock_items': low_stock,
        'expiring_soon': expiring_soon,
        'top_medicines': top_medicines,
        'total_medicines': Medicine.objects.count(),
        'out_of_stock': Medicine.objects.filter(stock=0).count(),
    }
    return render(request, 'pharmacy/dashboard.html', context)

class StockManagementView(LoginRequiredMixin, RoleRequiredMixin, View):
    allowed_roles = ['ADMIN', 'STOCK_MANAGER']
    template_name = 'pharmacy/stock_management.html'

    def get(self, request):
        # Get low stock items
        low_stock_threshold = 10  # We can make this configurable later
        low_stock = Medicine.objects.filter(stock__lte=low_stock_threshold)
        
        context = {
            'low_stock': low_stock,
        }
        return render(request, self.template_name, context)

class SupplierListView(LoginRequiredMixin, RoleRequiredMixin, ListView):
    model = Supplier
    template_name = 'pharmacy/supplier_list.html'
    context_object_name = 'suppliers'
    allowed_roles = ['ADMIN', 'STOCK_MANAGER']

class SupplierCreateView(LoginRequiredMixin, RoleRequiredMixin, CreateView):
    model = Supplier
    form_class = SupplierForm
    template_name = 'pharmacy/supplier_form.html'
    success_url = reverse_lazy('pharmacy:supplier_list')
    allowed_roles = ['ADMIN', 'STOCK_MANAGER']

    def form_valid(self, form):
        messages.success(self.request, 'Supplier added successfully!')
        return super().form_valid(form)

class PurchaseListView(LoginRequiredMixin, RoleRequiredMixin, ListView):
    model = Purchase
    template_name = 'pharmacy/purchase_list.html'
    context_object_name = 'purchases'
    allowed_roles = ['ADMIN', 'STOCK_MANAGER']

@login_required
def purchase_create(request):
    if request.method == 'POST':
        form = PurchaseForm(request.POST)
        if form.is_valid():
            purchase = form.save(commit=False)
            purchase.created_by = request.user
            purchase.save()
            return redirect('pharmacy:purchase_detail', pk=purchase.pk)
    else:
        form = PurchaseForm()
    
    return render(request, 'pharmacy/purchase_form.html', {'form': form})

@login_required
def purchase_detail(request, pk):
    purchase = get_object_or_404(Purchase, pk=pk)
    if request.method == 'POST':
        form = PurchaseItemForm(request.POST)
        if form.is_valid():
            item = form.save(commit=False)
            item.purchase = purchase
            item.save()
            purchase.calculate_total()
            messages.success(request, 'Item added to purchase order')
            return redirect('pharmacy:purchase_detail', pk=pk)
    else:
        form = PurchaseItemForm()
    
    context = {
        'purchase': purchase,
        'items': purchase.items.all(),
        'form': form,
    }
    return render(request, 'pharmacy/purchase_detail.html', context)

@login_required
def receive_purchase(request, pk):
    purchase = get_object_or_404(Purchase, pk=pk)
    if request.method == 'POST':
        try:
            with transaction.atomic():
                # Update stock for each item
                for item in purchase.items.all():
                    stock_entry, created = StockEntry.objects.get_or_create(
                        medicine=item.medicine,
                        expiration_date=item.expiry_date,
                        defaults={'quantity': item.quantity, 'strips_remaining': item.quantity * item.medicine.strips_per_box}
                    )
                    if not created:
                        stock_entry.quantity = (stock_entry.quantity or 0) + item.quantity
                        if stock_entry.strips_remaining is None:
                            stock_entry.strips_remaining = stock_entry.quantity * item.medicine.strips_per_box
                        else:
                            stock_entry.strips_remaining = (stock_entry.strips_remaining or 0) + (item.quantity * item.medicine.strips_per_box)
                        stock_entry.save()
                    
                    # Update medicine stock
                    total_stock = StockEntry.objects.filter(
                        medicine=item.medicine
                    ).aggregate(
                        total=Sum('quantity')
                    )['total'] or 0
                    
                    item.medicine.stock = total_stock
                    item.medicine.save()
                
                # Mark purchase as received
                purchase.status = 'RECEIVED'
                purchase.save()
                
                messages.success(request, 'Purchase order received successfully')
                return redirect('pharmacy:purchase_list')
                
        except Exception as e:
            messages.error(request, f'Error receiving purchase: {str(e)}')
            
    return redirect('pharmacy:purchase_detail', pk=pk)

class SupplierDetailView(LoginRequiredMixin, RoleRequiredMixin, DetailView):
    model = Supplier
    template_name = 'pharmacy/supplier_detail.html'
    context_object_name = 'supplier'
    allowed_roles = ['ADMIN', 'STOCK_MANAGER']

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['purchases'] = self.object.purchase_set.all().order_by('-date')
        return context

class SupplierUpdateView(LoginRequiredMixin, RoleRequiredMixin, UpdateView):
    model = Supplier
    form_class = SupplierForm
    template_name = 'pharmacy/supplier_form.html'
    success_url = reverse_lazy('pharmacy:supplier_list')
    allowed_roles = ['ADMIN', 'STOCK_MANAGER']

    def form_valid(self, form):
        messages.success(self.request, 'Supplier updated successfully!')
        return super().form_valid(form)

class PurchaseDetailView(LoginRequiredMixin, RoleRequiredMixin, DetailView):
    model = Purchase
    template_name = 'pharmacy/purchase_detail.html'
    context_object_name = 'purchase'
    allowed_roles = ['ADMIN', 'STOCK_MANAGER']

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['items'] = self.object.items.all()
        if self.object.status == 'PENDING':
            context['form'] = PurchaseItemForm()
        return context

class PurchaseCreateView(LoginRequiredMixin, RoleRequiredMixin, CreateView):
    model = Purchase
    form_class = PurchaseForm
    template_name = 'pharmacy/purchase_form.html'
    success_url = reverse_lazy('pharmacy:purchase_list')
    allowed_roles = ['ADMIN', 'STOCK_MANAGER']

    def form_valid(self, form):
        form.instance.created_by = self.request.user
        messages.success(self.request, 'Purchase order created successfully!')
        return super().form_valid(form)

@login_required
def report_dashboard(request):
    return render(request, 'pharmacy/reports/dashboard.html')

def sales_report(request):
    """Generate sales report"""
    # Get date range from request
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    # Base queryset
    sales = Sale.objects.filter(is_completed=True)
    
    # Apply date filters if provided
    if start_date:
        sales = sales.filter(created_at__date__gte=start_date)
    if end_date:
        sales = sales.filter(created_at__date__lte=end_date)
    
    # Calculate statistics
    total_sales = sales.count()
    total_revenue = sales.aggregate(total=Sum('total_amount'))['total'] or 0
    avg_sale_value = total_revenue / total_sales if total_sales > 0 else 0
    
    # Group by payment method
    payment_methods = sales.values('payment_method').annotate(
        count=Count('id'),
        total=Sum('total_amount')
    )
    
    # Group by day
    daily_sales = sales.annotate(
        day=TruncDate('created_at')
    ).values('day').annotate(
        count=Count('id'),
        total=Sum('total_amount')
    ).order_by('day')
    
    # Top selling products
    top_products = SaleItem.objects.filter(
        sale__in=sales
    ).values(
        'medicine__name'
    ).annotate(
        total_quantity=Sum('quantity'),
        total_revenue=Sum(F('quantity') * F('price'))
    ).order_by('-total_quantity')[:10]
    
    context = {
        'total_sales': total_sales,
        'total_revenue': total_revenue,
        'avg_sale_value': avg_sale_value,
        'payment_methods': payment_methods,
        'daily_sales': daily_sales,
        'top_products': top_products,
        'start_date': start_date,
        'end_date': end_date
    }
    
    return render(request, 'pharmacy/reports/sales.html', context)

@login_required
def inventory_report(request):
    medicines = Medicine.objects.all()
    
    # Calculate inventory value using Decimal (selling value)
    total_value = sum(Decimal(str(medicine.stock)) * (medicine.price or Decimal('0')) for medicine in medicines)
    
    # Calculate total purchase cost and prepare inventory rows
    total_purchase_cost = Decimal('0')
    inventory_rows = []
    for m in medicines:
        try:
            box_qty = int(m.calculate_available_stock() or 0)
        except Exception:
            box_qty = int(m.stock or 0)
        # Compute strips not already counted as full boxes
        try:
            total_strips = int(m.strips_in_stock or 0)
        except Exception:
            total_strips = box_qty * (m.strips_per_box or 1) if box_qty else 0
        strips_per_box = m.strips_per_box or 1
        strip_qty = total_strips - (box_qty * strips_per_box)
        if strip_qty < 0:
            strip_qty = 0

        unit_price = Decimal(m.price or 0)
        unit_purchase = Decimal(m.purchase_price or 0)
        strips_per_box = m.strips_per_box or 1
        strip_purchase = (unit_purchase / Decimal(strips_per_box)) if strips_per_box else Decimal('0')

        try:
            strip_price = Decimal(m.get_strip_price() or unit_price)
        except Exception:
            strip_price = unit_price

        total_value_item = (unit_price * Decimal(box_qty)) + (strip_price * Decimal(strip_qty))
        total_purchase_item = (unit_purchase * Decimal(box_qty)) + (strip_purchase * Decimal(strip_qty))
        total_purchase_cost += total_purchase_item

        inventory_rows.append({
            'id': m.id,
            'barcode': m.barcode_number,
            'name': m.name,
            'category': m.get_category_display,
            'stock': box_qty,
            'unit_price': f"{unit_price:.2f}",
            'unit_purchase': f"{unit_purchase:.2f}",
            'total_value': f"{total_value_item:.2f}",
            'total_purchase': f"{total_purchase_item:.2f}",
            'reorder_level': m.reorder_level,
        })
    
    # Low stock items
    low_stock = medicines.filter(stock__lte=F('reorder_level'))
    
    # Stock movement
    stock_movement = StockEntry.objects.values(
        'medicine__name'
    ).annotate(
        total_in=Sum('quantity')
    ).order_by('-total_in')
    
    context = {
        'medicines': medicines,
        'total_value': total_value,
        'total_purchase_cost': total_purchase_cost,
        'inventory_rows': inventory_rows,
        'low_stock': low_stock,
        'stock_movement': stock_movement,
    }
    
    return render(request, 'pharmacy/reports/inventory_report.html', context)

def expiry_report(request):
    today = timezone.now().date()
    active_stock_entries = StockEntry.objects.filter(quantity__gt=0).select_related('medicine')
    
    # Get expiring items grouped by timeframe
    expiring_30 = active_stock_entries.filter(
        expiration_date__range=[today, today + timezone.timedelta(days=30)]
    )
    
    expiring_60 = active_stock_entries.filter(
        expiration_date__range=[
            today + timezone.timedelta(days=31),
            today + timezone.timedelta(days=60)
        ]
    )

    # New bucket: Expiring in 61-90 days
    expiring_90 = active_stock_entries.filter(
        expiration_date__range=[
            today + timezone.timedelta(days=61),
            today + timezone.timedelta(days=90)
        ]
    )
    
    expired = active_stock_entries.filter(
        expiration_date__lt=today
    )
    
    context = {
        'expiring_30': expiring_30,
        'expiring_60': expiring_60,
        'expiring_90': expiring_90,
        'expired': expired,
    }
    return render(request, 'pharmacy/reports/expiry_report.html', context)

@login_required
def financial_report(request):
    try:
        year = int(request.GET.get('year', timezone.now().year))
    except (ValueError, TypeError):
        year = timezone.now().year
        
    try:
        month = int(request.GET.get('month')) if request.GET.get('month') else None
    except (ValueError, TypeError):
        month = None
    
    sales = Sale.objects.filter(
        is_completed=True,
        created_at__year=year
    )
    
    if month:
        sales = sales.filter(created_at__month=month)
    
    # Calculate total sales count
    total_sales = sales.count()
    
    # Monthly revenue
    monthly_revenue = sales.annotate(
        month=ExtractMonth('created_at')
    ).values('month').annotate(
        total=Sum('total_amount')
    ).order_by('month')
    
    # Payment method distribution
    payment_distribution = sales.values(
        'payment_method'
    ).annotate(
        count=Count('id'),
        total=Sum('total_amount')
    )
    
    # Get list of years for dropdown (current year and 4 years back)
    current_year = timezone.now().year
    years = range(current_year - 4, current_year + 1)
    
    context = {
        'sales': sales,
        'monthly_revenue': monthly_revenue,
        'payment_distribution': payment_distribution,
        'year': year,
        'month': month,
        'total_sales': total_sales,
        'years': years,  # Add this to context
    }
    return render(request, 'pharmacy/reports/financial_report.html', context)

@login_required
def export_sales_report(request):
    # Create the HttpResponse object with CSV header
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="sales_report_{datetime.now().strftime("%Y%m%d")}.csv"'
    
    # Get filter parameters
    start_date = request.GET.get('start_date')
    end_date = request.GET.get('end_date')
    
    # Get sales data
    sales = Sale.objects.filter(is_completed=True)
    if start_date:
        sales = sales.filter(created_at__date__gte=start_date)
    if end_date:
        sales = sales.filter(created_at__date__lte=end_date)
    
    # Create CSV writer
    writer = csv.writer(response)
    
    # Write headers
    writer.writerow([
        'Sale ID', 'Date', 'Customer', 'Payment Method', 
        'Items Count', 'Total Amount', 'Cashier'
    ])
    
    # Write data
    for sale in sales:
        writer.writerow([
            sale.id,
            sale.created_at.strftime('%Y-%m-%d %H:%M'),
            'Walk-in Customer',  # Can be updated if you add customer info
            sale.get_payment_method_display(),
            sale.items.count(),
            sale.total_amount,
            sale.user.username
        ])
    
    return response

@login_required
def export_inventory_report(request):
    response = HttpResponse(content_type='text/csv')
    response['Content-Disposition'] = f'attachment; filename="inventory_report_{datetime.now().strftime("%Y%m%d")}.csv"'
    
    writer = csv.writer(response)
    
    # Write headers
    writer.writerow([
        'Medicine Name', 'Category', 'Current Stock', 
        'Unit Price', 'Total Value', 'Unit Purchase Price', 'Total Purchase Cost', 'Status'
    ])
    
    # Get all medicines
    medicines = Medicine.objects.all()
    
    # Write data
    for medicine in medicines:
        # Determine quantities (boxes and strips)
        try:
            box_qty = int(medicine.calculate_available_stock() or 0)
        except Exception:
            box_qty = int(medicine.stock or 0)
        try:
            strip_qty = int(medicine.strips_in_stock or 0)
        except Exception:
            strip_qty = box_qty * (medicine.strips_per_box or 1) if box_qty else 0

        unit_purchase = Decimal(medicine.purchase_price or 0)
        strips_per_box = medicine.strips_per_box or 1
        strip_purchase = (unit_purchase / Decimal(strips_per_box)) if strips_per_box else Decimal('0')

        total_purchase = (unit_purchase * Decimal(box_qty)) + (strip_purchase * Decimal(strip_qty))

        status = 'Out of Stock' if (box_qty == 0 and strip_qty == 0) else (
            'Low Stock' if box_qty <= 10 else 'In Stock'
        )
        writer.writerow([
            medicine.name,
            medicine.get_category_display(),
            box_qty,
            medicine.price,
            (Decimal(medicine.price or 0) * Decimal(box_qty)),
            f"{unit_purchase:.2f}",
            f"{total_purchase:.2f}",
            status
        ])
    
    return response

@login_required
def price_comparison_report(request):
    """Generate price comparison report to identify unusual pricing"""
    medicines = Medicine.objects.all()
    
    # Prepare data for comparison
    price_issues = []
    normal_products = []
    
    for medicine in medicines:
        selling_price = Decimal(medicine.price or 0)
        purchase_price = Decimal(medicine.purchase_price or 0)
        
        if selling_price == 0 or purchase_price == 0:
            continue
            
        profit = selling_price - purchase_price
        profit_margin = (profit / purchase_price) * 100 if purchase_price > 0 else 0
        
        # Check for issues
        issues = []
        if purchase_price >= selling_price:
            issues.append('Purchase price >= Selling price')
        if profit_margin < 0:
            issues.append('Negative profit margin')
        if profit_margin > 500:  # Very high margin, might be error
            issues.append('Very high profit margin (>500%)')
        if profit_margin < 5:  # Very low margin
            issues.append('Very low profit margin (<5%)')
        
        data = {
            'medicine': medicine,
            'selling_price': selling_price,
            'purchase_price': purchase_price,
            'profit': profit,
            'profit_margin': profit_margin,
            'issues': issues,
            'has_issues': len(issues) > 0
        }
        
        if issues:
            price_issues.append(data)
        else:
            normal_products.append(data)
    
    # Sort issues by severity (purchase >= selling first, then negative profit, etc.)
    def sort_key(item):
        if 'Purchase price >= Selling price' in item['issues']:
            return 0
        elif 'Negative profit margin' in item['issues']:
            return 1
        elif 'Very high profit margin' in item['issues']:
            return 2
        else:
            return 3
    
    price_issues.sort(key=sort_key)
    
    # Statistics
    total_products = len(price_issues) + len(normal_products)
    products_with_issues = len(price_issues)
    issue_percentage = (products_with_issues / total_products * 100) if total_products > 0 else 0
    
    context = {
        'price_issues': price_issues,
        'normal_products': normal_products,
        'total_products': total_products,
        'products_with_issues': products_with_issues,
        'issue_percentage': issue_percentage,
    }
    
    return render(request, 'pharmacy/reports/price_comparison.html', context)

class CustomerListView(LoginRequiredMixin, ListView):
    model = Customer
    template_name = 'pharmacy/customer_list.html'
    context_object_name = 'customers'
    paginate_by = 20

    def get_queryset(self):
        queryset = super().get_queryset()
        search = self.request.GET.get('search')
        if search:
            queryset = queryset.filter(
                Q(name__icontains=search) | 
                Q(phone__icontains=search)
            )
        return queryset.order_by('-created_at')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['search_form'] = CustomerSearchForm(self.request.GET)
        return context

class CustomerCreateView(LoginRequiredMixin, CreateView):
    model = Customer
    form_class = CustomerForm
    template_name = 'pharmacy/customer_form.html'
    success_url = reverse_lazy('pharmacy:customer_list')

    def form_valid(self, form):
        messages.success(self.request, 'Customer added successfully!')
        return super().form_valid(form)

class CustomerDetailView(LoginRequiredMixin, DetailView):
    model = Customer
    template_name = 'pharmacy/customer_detail.html'
    context_object_name = 'customer'

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        context['sales'] = Sale.objects.filter(
            customer=self.object,
            is_completed=True
        ).order_by('-created_at')
        return context

@login_required
def customer_search(request):
    if request.headers.get('x-requested-with') == 'XMLHttpRequest':
        term = request.GET.get('term', '').strip()
        query = Q()
        if term:
            query = Q(name__icontains=term) | Q(phone__icontains=term)
        else:
            # Return recent customers when no search term
            query = Q()
        
        customers = Customer.objects.filter(query).order_by('-created_at')[:10]
        results = []
        for customer in customers:
            results.append({
                'id': customer.id,
                'text': f"{customer.name} ({customer.phone})",
                'points': customer.points
            })
        return JsonResponse({'results': results})
    return JsonResponse({'results': []})

class CustomerUpdateView(LoginRequiredMixin, UpdateView):
    model = Customer
    form_class = CustomerForm
    template_name = 'pharmacy/customer_form.html'
    success_url = reverse_lazy('pharmacy:customer_list')

    def form_valid(self, form):
        messages.success(self.request, 'Customer updated successfully!')
        return super().form_valid(form)

@login_required
def customer_analytics(request):
    # Get all customers
    customers = Customer.objects.all()
    
    # Get completed sales
    sales = Sale.objects.filter(is_completed=True)
    
    # Calculate top customers
    top_customers = customers.annotate(
        total_purchases=Count('sale', filter=Q(sale__is_completed=True)),
        total_spent=Sum('sale__total_amount', filter=Q(sale__is_completed=True)),
        avg_purchase=Case(
            When(total_purchases__gt=0, 
                 then=F('total_spent') / F('total_purchases')),
            default=0,
            output_field=DecimalField()
        ),
        last_purchase=Max('sale__created_at', filter=Q(sale__is_completed=True))
    ).filter(total_purchases__gt=0).order_by('-total_spent')[:10]
    
    # Calculate monthly new customers
    monthly_customers = Customer.objects.annotate(
        month=TruncMonth('created_at')
    ).values('month').annotate(
        count=Count('id')
    ).order_by('-month')[:12]
    
    context = {
        'total_customers': customers.count(),
        'active_customers': customers.filter(sale__is_completed=True).distinct().count(),
        'total_points': customers.aggregate(Sum('points'))['points__sum'] or 0,
        'avg_points': customers.filter(points__gt=0).aggregate(Avg('points'))['points__avg'] or 0,
        'top_customers': top_customers,
        'monthly_customers': monthly_customers,
    }
    
    return render(request, 'pharmacy/customer_analytics.html', context)

@login_required
def profile_view(request):
    return render(request, 'pharmacy/profile/view.html', {
        'profile': request.user.userprofile
    })

@login_required
def profile_edit(request):
    if request.method == 'POST':
        form = UserProfileForm(request.POST, request.FILES, instance=request.user.userprofile)
        if form.is_valid():
            profile = form.save(commit=False)
            
            # Update User model fields
            user = profile.user
            user.first_name = form.cleaned_data['first_name']
            user.last_name = form.cleaned_data['last_name']
            user.email = form.cleaned_data['email']
            user.save()
            
            profile.save()
            messages.success(request, 'Profile updated successfully!')
            return redirect('pharmacy:profile_view')
    else:
        form = UserProfileForm(instance=request.user.userprofile)
    
    return render(request, 'pharmacy/profile/edit.html', {'form': form})

@login_required
def change_password(request):
    if request.method == 'POST':
        form = ChangePasswordForm(request.POST)
        if form.is_valid():
            if request.user.check_password(form.cleaned_data['current_password']):
                request.user.set_password(form.cleaned_data['new_password'])
                request.user.save()
                messages.success(request, 'Password changed successfully!')
                return redirect('login')
            else:
                messages.error(request, 'Current password is incorrect!')
    else:
        form = ChangePasswordForm()
    
    return render(request, 'pharmacy/profile/change_password.html', {'form': form})

class PrescriptionListView(LoginRequiredMixin, ListView):
    model = Prescription
    template_name = 'pharmacy/prescription/list.html'
    context_object_name = 'prescriptions'
    paginate_by = 20

    def get_queryset(self):
        queryset = super().get_queryset()
        status = self.request.GET.get('status')
        search = self.request.GET.get('search')

        if status:
            queryset = queryset.filter(status=status)
        if search:
            queryset = queryset.filter(
                Q(customer__name__icontains=search) |
                Q(doctor_name__icontains=search)
            )
        return queryset.order_by('-created_at')

class PrescriptionCreateView(LoginRequiredMixin, CreateView):
    model = Prescription
    template_name = 'pharmacy/prescription/form.html'
    form_class = PrescriptionForm
    success_url = reverse_lazy('pharmacy:prescription_list')

    def form_valid(self, form):
        form.instance.created_by = self.request.user
        response = super().form_valid(form)
        
        # Handle prescription items formset
        formset = PrescriptionItemFormSet(self.request.POST, instance=self.object)
        if formset.is_valid():
            formset.save()
            messages.success(self.request, 'Prescription created successfully!')
            return response
        else:
            self.object.delete()
            return self.form_invalid(form)

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.request.POST:
            context['items_formset'] = PrescriptionItemFormSet(self.request.POST)
        else:
            context['items_formset'] = PrescriptionItemFormSet()
        return context

class PrescriptionDetailView(LoginRequiredMixin, DetailView):
    model = Prescription
    template_name = 'pharmacy/prescription/detail.html'
    context_object_name = 'prescription'

@login_required
def dispense_prescription(request, pk):
    prescription = get_object_or_404(Prescription, pk=pk)
    
    if request.method == 'POST':
        if prescription.status != 'PENDING':
            messages.error(request, 'This prescription cannot be dispensed.')
            return redirect('pharmacy:prescription_detail', pk=pk)
        
        try:
            with transaction.atomic():
                # Create a new sale
                sale = Sale.objects.create(
                    user=request.user,
                    customer=prescription.customer
                )
                
                # Add prescription items to sale
                for item in prescription.items.all():
                    if item.medicine.stock < item.quantity:
                        raise ValidationError(f'Insufficient stock for {item.medicine.name}')
                    
                    SaleItem.objects.create(
                        sale=sale,
                        medicine=item.medicine,
                        quantity=item.quantity,
                        price=item.medicine.price,
                        expiry_date=StockEntry.objects.filter(
                            medicine=item.medicine,
                            quantity__gt=0
                        ).order_by('expiration_date').first().expiration_date
                    )
                    
                    # Update stock
                    item.medicine.stock -= item.quantity
                    item.medicine.save()
                
                # Update prescription status
                prescription.status = 'DISPENSED'
                prescription.sale = sale
                prescription.save()
                
                sale.calculate_total()
                messages.success(request, 'Prescription dispensed successfully!')
                return redirect('pharmacy:sale_detail', sale_id=sale.id)
                
        except ValidationError as e:
            messages.error(request, str(e))
        except Exception as e:
            messages.error(request, f'Error dispensing prescription: {str(e)}')
    
    return redirect('pharmacy:prescription_detail', pk=pk)

@login_required
def request_refill(request, pk):
    prescription = get_object_or_404(Prescription, pk=pk)
    
    if request.method == 'POST':
        if prescription.status != 'DISPENSED' or prescription.refills_remaining <= 0:
            messages.error(request, 'Refill cannot be requested for this prescription.')
        else:
            prescription.status = 'REFILL_REQUESTED'
            prescription.save()
            messages.success(request, 'Refill requested successfully!')
    
    return redirect('pharmacy:prescription_detail', pk=pk)

class PrescriptionUpdateView(LoginRequiredMixin, UpdateView):
    model = Prescription
    template_name = 'pharmacy/prescription/form.html'
    form_class = PrescriptionForm
    success_url = reverse_lazy('pharmacy:prescription_list')

    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        if self.request.POST:
            context['items_formset'] = PrescriptionItemFormSet(
                self.request.POST, 
                instance=self.object
            )
        else:
            context['items_formset'] = PrescriptionItemFormSet(instance=self.object)
        return context

    def form_valid(self, form):
        context = self.get_context_data()
        formset = context['items_formset']
        
        if formset.is_valid():
            self.object = form.save()
            formset.instance = self.object
            formset.save()
            messages.success(self.request, 'Prescription updated successfully!')
            return super().form_valid(form)
        else:
            return self.render_to_response(self.get_context_data(form=form))

@login_required
def product_search(request):
    """View for searching products"""
    query = request.GET.get('query', '')
    results = []
    
    if query:
        results = Medicine.objects.filter(
            Q(name__icontains=query) |
            Q(barcode_number__icontains=query)
        ).order_by('name')
    
    return render(request, 'pharmacy/search/product_search.html', {
        'query': query,
        'results': results
    })

@login_required
def search_analytics(request):
    # Get date range from request or default to last 30 days
    days = int(request.GET.get('days', 30))
    start_date = timezone.now() - timedelta(days=days)
    
    # Popular searches
    popular_searches = SearchHistory.objects.filter(
        timestamp__gte=start_date
    ).values('query').annotate(
        count=Count('id'),
        success_rate=Count('id', filter=Q(found_results=True)) * 100.0 / Count('id'),
        click_rate=Count('id', filter=Q(clicked_result=True)) * 100.0 / Count('id')
    ).order_by('-count')[:10]
    
    # Searches with no results
    no_results = SearchHistory.objects.filter(
        found_results=False,
        timestamp__gte=start_date
    ).values('query').annotate(
        count=Count('id')
    ).order_by('-count')[:10]
    
    # Search trends over time
    search_trends = SearchHistory.objects.filter(
        timestamp__gte=start_date
    ).annotate(
        date=TruncDate('timestamp')
    ).values('date').annotate(
        count=Count('id')
    ).order_by('date')
    
    context = {
        'popular_searches': popular_searches,
        'no_results': no_results,
        'search_trends': search_trends,
        'days': days,
    }
    return render(request, 'pharmacy/search/analytics.html', context)

@login_required
def pos_add_to_cart(request):
    if request.method == 'POST':
        try:
            barcode = request.POST.get('barcode')
            quantity = int(request.POST.get('quantity', 1))
            unit_type = request.POST.get('unit_type', 'BOX')
            customer_id = request.POST.get('customer_id')
            expiration_date = request.POST.get('expiration_date')

            medicine = Medicine.objects.get(barcode_number=barcode)
            customer = Customer.objects.get(id=customer_id) if customer_id else None

            # Check if can sell strips
            if unit_type == 'STRIP' and not medicine.can_sell_strips:
                messages.error(request, f'Cannot sell {medicine.name} by strip')
                return redirect('pharmacy:pos')

            # Calculate box quantity for stock check
            if unit_type == 'STRIP':
                box_quantity = quantity / medicine.strips_per_box
            else:
                box_quantity = quantity

            # Only check for sufficient stock, do not deduct here
            if unit_type == 'STRIP':
                total_strips = 0
                for entry in medicine.stock_entries.filter(expiration_date__gte=timezone.now().date()):
                    if entry.strips_remaining is not None:
                        total_strips += entry.strips_remaining
                    else:
                        total_strips += entry.quantity * medicine.strips_per_box
                if quantity > total_strips:
                    messages.error(request, 'Insufficient stock')
                    return redirect('pharmacy:pos')
            else:
                if medicine.stock < box_quantity:
                    messages.error(request, 'Insufficient stock')
                    return redirect('pharmacy:pos')

            # If expiration_date is provided, check that the StockEntry has enough, but do not deduct
            if expiration_date:
                # parse expiration_date if sent as string
                try:
                    exp_date_obj = timezone.datetime.strptime(expiration_date, '%Y-%m-%d').date()
                except Exception:
                    try:
                        exp_date_obj = timezone.datetime.strptime(expiration_date, '%d/%m/%Y').date()
                    except Exception:
                        messages.error(request, 'Invalid expiration date format')
                        return redirect('pharmacy:pos')

                stock_entry = select_stock_entry_for_expiration(medicine, exp_date_obj, unit_type, quantity)
                if not stock_entry:
                    messages.error(request, 'Selected expiration date does not have enough stock')
                    return redirect('pharmacy:pos')

            # Calculate original unit price
            original_price = medicine.get_strip_price() if unit_type == 'STRIP' else medicine.price

            # Calculate minimum profitable price (cost + 10%)
            min_profitable_price = medicine.purchase_price * Decimal('1.10')
            if unit_type == 'STRIP':
                min_profitable_price = min_profitable_price / medicine.strips_per_box

            # Calculate discounted price if customer exists
            if customer:
                if customer.customer_type == 'FAMILY':
                    # For family type, always use minimum profitable price
                    discounted_price = min_profitable_price
                else:
                    # For regular customers with discount percentage
                    discount = customer.discount_percentage / 100
                    discounted_price = original_price * (1 - discount)
                    # Ensure price doesn't go below minimum profitable price
                    if discounted_price < min_profitable_price:
                        discounted_price = min_profitable_price
            else:
                discounted_price = original_price

            # Calculate totals
            original_total = float(original_price * quantity)
            discounted_total = float(discounted_price * quantity)

            # Add to cart
            cart = request.session.get('cart', [])
            cart.append({
                'medicine_id': medicine.id,
                'name': medicine.name,
                'quantity': quantity,
                'unit_type': unit_type,
                'expiration_date': expiration_date,
                'original_price': float(original_price),
                'discounted_price': float(discounted_price),
                'total': discounted_total
            })
            request.session['cart'] = cart
            request.session.modified = True

            messages.success(request, f'Added {quantity} {unit_type} of {medicine.name} to cart')

        except Medicine.DoesNotExist:
            messages.error(request, 'Product not found')
        except Customer.DoesNotExist:
            messages.error(request, 'Customer not found')
        except Exception as e:
            messages.error(request, str(e))

    return redirect('pharmacy:pos')


class ProfitAnalyticsView(LoginRequiredMixin, RoleRequiredMixin, TemplateView):
    template_name = 'pharmacy/profit_analytics.html'
    allowed_roles = ['ADMIN']  # Only allow admin users
    
    def get_context_data(self, **kwargs):
        context = super().get_context_data(**kwargs)
        
        # Get date range from query params or default to last 30 days
        end_date = timezone.now().date()
        start_date = self.request.GET.get('start_date')
        end_date_param = self.request.GET.get('end_date')
        
        if start_date and end_date_param:
            start_date = datetime.strptime(start_date, '%Y-%m-%d').date()
            end_date = datetime.strptime(end_date_param, '%Y-%m-%d').date()
        else:
            start_date = end_date - timedelta(days=30)
        
        # Get analytics data for date range
        analytics = ProfitAnalytics.objects.filter(
            date__range=[start_date, end_date]
        ).order_by('date')
        
        # Calculate summary metrics
        summary = {
            'total_sales': sum(a.total_sales for a in analytics),
            'total_profit': sum(a.total_profit for a in analytics),
            'average_margin': statistics.mean([a.profit_margin for a in analytics]) if analytics else 0,
            'total_transactions': sum(a.number_of_sales for a in analytics),
            'avg_profit_per_sale': statistics.mean([a.average_profit_per_sale for a in analytics]) if analytics else 0
        }
        
        # Get category performance
        category_profits = {}
        for analytic in analytics:
            if analytic.most_profitable_category:
                category_profits[analytic.most_profitable_category] = \
                    category_profits.get(analytic.most_profitable_category, 0) + analytic.total_profit
        
        # Get top performing medicines
        top_medicines = Medicine.objects.filter(
            top_profit_days__date__range=[start_date, end_date]
        ).annotate(
            total_profit=Sum('top_profit_days__total_profit')
        ).order_by('-total_profit')[:10]
        
        context.update({
            'analytics': analytics,
            'summary': summary,
            'category_profits': category_profits,
            'top_medicines': top_medicines,
            'start_date': start_date,
            'end_date': end_date,
        })
        return context

from PIL import Image, ImageDraw, ImageFont
import barcode as pybarcode
from barcode.writer import ImageWriter
import io
try:
    import arabic_reshaper
    from bidi.algorithm import get_display
    def shape_arabic(text):
        reshaped = arabic_reshaper.reshape(text)
        return get_display(reshaped)
except ImportError:
    def shape_arabic(text):
        return text


def print_invoice_thermal(sale, completed_items, extra, printer_name=None):
    """Print a sale invoice/receipt directly to the same thermal printer used for
    barcode labels, using the continuous (gap-less) roll instead of the die-cut
    label roll. Mirrors the GDI drawing approach used by barcode_print() so both
    features go through the same printer without needing a browser print dialog.

    Returns True on success, raises on failure (caller decides how to report it).
    """
    import win32print

    printer_name = printer_name or settings.PRINTER_SETTINGS['PRINTER_PATH']
    DPI = settings.PRINTER_SETTINGS['PRINTER_DPI']
    MM_TO_INCH = 25.4
    PAPER_WIDTH_MM = settings.PRINTER_SETTINGS.get('INVOICE_PAPER_WIDTH', 48)
    WIDTH_PX = int(PAPER_WIDTH_MM / MM_TO_INCH * DPI)

    REGULAR_PATHS = [
        "C:\\Windows\\Fonts\\arial.ttf",
        "C:\\Windows\\Fonts\\Tahoma.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
    ]
    BOLD_PATHS = [
        "C:\\Windows\\Fonts\\arialbd.ttf",
        "C:\\Windows\\Fonts\\tahomabd.ttf",
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
    ]
    TITLE_SIZE = 26
    HEADING_SIZE = 20
    BODY_SIZE = 19

    def _load_font(paths, size):
        for path in paths:
            try:
                return ImageFont.truetype(path, size)
            except OSError:
                continue
        return ImageFont.load_default()

    title_font = _load_font(BOLD_PATHS, TITLE_SIZE)
    heading_font = _load_font(BOLD_PATHS, HEADING_SIZE)
    body_font = _load_font(REGULAR_PATHS, BODY_SIZE)
    body_bold_font = _load_font(BOLD_PATHS, BODY_SIZE)

    LINE_GAP = 8
    FONT_HEIGHTS = {}

    def txt(text):
        """Shape+reorder Arabic text for correct display; safe no-op on plain numbers/ASCII."""
        return shape_arabic(str(text))

    # Each entry: (text, font, align, kind) kind in {"text", "hr", "space"}
    lines = []

    def add(text, font, align="right"):
        lines.append(("text", txt(text), font, align))

    def add_rule(thick=False):
        lines.append(("hr", None, None, thick))

    def add_space(px=6):
        lines.append(("space", px, None, None))

    def add_cols(right_text, mid_text, left_text, font):
        lines.append(("cols", (txt(right_text), txt(mid_text), txt(left_text)), font, None))

    add_space(16)
    add("صيدلية الإسراء", title_font, "center")
    add("فاتورة مبيعات", heading_font, "center")
    add_space(12)
    add_rule()
    add_space(14)

    add(f"رقم الفاتورة: {sale.id}", body_font, "right")
    add_space(4)
    add(f"التاريخ: {extra['created_at']}", body_font, "right")
    if extra.get('customer'):
        add_space(4)
        add(f"العميل: {extra['customer']}", body_font, "right")
    add_space(12)
    add_rule()
    add_space(14)

    add_cols("الكمية", "السعر", "الإجمالي", body_bold_font)
    add_rule()
    add_space(10)

    for item in completed_items:
        add(item['name'][:28], body_bold_font, "right")
        add_space(4)
        add_cols(
            f"{item['quantity']} {item['unit_type']}",
            f"{item['price']:.2f}",
            f"{item['total']:.2f}",
            body_font,
        )
        add_space(14)

    add_rule()
    add_space(14)

    add(f"الإجمالي: {extra['original_total']:.2f} ج.م", body_font, "right")
    if extra.get('discount_amount'):
        add_space(6)
        add(f"الخصم: {extra['discount_amount']:.2f} ج.م", body_font, "right")
    add_space(8)
    add(f"الصافي المطلوب: {extra['total']:.2f} ج.م", heading_font, "right")
    add_space(10)
    add(f"المبلغ المدفوع: {extra['cash_given']:.2f} ج.م", body_font, "right")
    add_space(4)
    add(f"الباقي: {extra['change_return']:.2f} ج.م", body_font, "right")
    add_space(14)
    add_rule(thick=True)
    add_space(20)
    add("شكراً لزيارتكم", heading_font, "center")
    add_space(4)
    add("نتمنى لكم دوام الصحة والعافية", body_font, "center")
    add_space(50)

    TOP_MARGIN = 20
    BOTTOM_MARGIN = 10
    SIDE_MARGIN = 12

    def line_height_of(f):
        if f not in FONT_HEIGHTS:
            bbox = f.getbbox("Aأيگ0")
            FONT_HEIGHTS[f] = (bbox[3] - bbox[1]) + LINE_GAP
        return FONT_HEIGHTS[f]

    height_px = TOP_MARGIN + BOTTOM_MARGIN
    for kind, text, font, align in lines:
        if kind == "text" or kind == "cols":
            height_px += line_height_of(font)
        elif kind == "hr":
            height_px += 10 if align else 6  # `align` slot doubles as `thick` for hr rows
        elif kind == "space":
            height_px += text

    image = Image.new("L", (WIDTH_PX, height_px), 255)
    draw = ImageDraw.Draw(image)

    y = TOP_MARGIN
    for kind, text, font, align in lines:
        if kind == "text":
            h = line_height_of(font)
            if align == "center":
                draw.text((WIDTH_PX // 2, y), text, font=font, fill=0, anchor="ma")
            elif align == "right":
                draw.text((WIDTH_PX - SIDE_MARGIN, y), text, font=font, fill=0, anchor="ra")
            else:
                draw.text((SIDE_MARGIN, y), text, font=font, fill=0)
            y += h
        elif kind == "cols":
            h = line_height_of(font)
            right_text, mid_text, left_text = text
            draw.text((WIDTH_PX - SIDE_MARGIN, y), right_text, font=font, fill=0, anchor="ra")
            draw.text((WIDTH_PX // 2, y), mid_text, font=font, fill=0, anchor="ma")
            draw.text((SIDE_MARGIN, y), left_text, font=font, fill=0, anchor="la")
            y += h
        elif kind == "hr":
            thick = align
            if thick:
                draw.line([(SIDE_MARGIN, y + 2), (WIDTH_PX - SIDE_MARGIN, y + 2)], fill=0, width=2)
                draw.line([(SIDE_MARGIN, y + 6), (WIDTH_PX - SIDE_MARGIN, y + 6)], fill=0, width=1)
                y += 10
            else:
                draw.line([(SIDE_MARGIN, y + 3), (WIDTH_PX - SIDE_MARGIN, y + 3)], fill=0, width=1)
                y += 6
        elif kind == "space":
            y += text

    # Print via a raw TSPL command stream instead of the Windows GDI print path.
    # GDI printing goes through the driver's own saved page-size/sensor defaults
    # (tuned for the die-cut barcode roll), so on the continuous invoice roll the
    # printer kept hunting for a label gap that doesn't exist and fed a long
    # stretch of paper before giving up. TSPL's "GAP 0 mm,0 mm" line tells the
    # printer firmware directly, on every single job, "this stock has no gaps" —
    # confirmed on the real printer to print cleanly with no extra feed.
    height_mm = (height_px / DPI) * MM_TO_INCH
    width_px, height_px_final = image.size
    bytes_per_row = (width_px + 7) // 8
    pixels = image.load()
    bitmap_data = bytearray(bytes_per_row * height_px_final)
    for y in range(height_px_final):
        row_offset = y * bytes_per_row
        byte = 0
        bit_count = 0
        col = 0
        for x in range(width_px):
            bit = 0 if pixels[x, y] < 128 else 1  # this printer's BITMAP convention: 0 = printed (black), 1 = blank
            byte = (byte << 1) | bit
            bit_count += 1
            if bit_count == 8:
                bitmap_data[row_offset + col] = byte
                col += 1
                byte = 0
                bit_count = 0
        if bit_count:
            pad = 8 - bit_count
            bitmap_data[row_offset + col] = (byte << pad) | ((1 << pad) - 1)  # pad with blank, not black

    header = (
        f"SIZE {PAPER_WIDTH_MM} mm, {height_mm:.1f} mm\r\n"
        "GAP 0 mm, 0 mm\r\n"
        "DENSITY 8\r\n"
        "DIRECTION 0\r\n"
        "REFERENCE 0,0\r\n"
        "CLS\r\n"
        f"BITMAP 0,0,{bytes_per_row},{height_px_final},0,"
    ).encode("ascii")
    footer = b"\r\nPRINT 1\r\n"
    payload = header + bytes(bitmap_data) + footer

    hprinter = win32print.OpenPrinter(printer_name)
    try:
        job = win32print.StartDocPrinter(hprinter, 1, (f"Invoice {sale.id}", None, "RAW"))
        try:
            win32print.StartPagePrinter(hprinter)
            win32print.WritePrinter(hprinter, payload)
            win32print.EndPagePrinter(hprinter)
        finally:
            win32print.EndDocPrinter(hprinter)
    finally:
        win32print.ClosePrinter(hprinter)
    return True


@login_required
def barcode_print(request):
    """View for printing barcodes for products"""
    barcode = request.GET.get('barcode')
    medicine = None
    printed = False
    error_message = None
    debug_info = []
    if barcode:
        medicine = Medicine.objects.filter(barcode_number=barcode).first()
        # Handle thermal printing
        if request.GET.get('thermal_print') and medicine:
            try:
                copies = max(1, min(int(request.GET.get('copies', 1)), 999))  # Limit max copies to 999
                printer_name = settings.PRINTER_SETTINGS['PRINTER_PATH']
                debug_info.append(f"Printer name: {printer_name}")
                logger.info(f"Attempting to print barcode {barcode} to {printer_name}")
                import win32print
                import win32ui
                import tempfile
                import uuid
                from PIL import ImageWin
                # --- Label settings ---
                LABEL_WIDTH_MM = 40
                LABEL_HEIGHT_MM = 25
                DPI = 203
                MM_TO_INCH = 25.4
                WIDTH_PX = int(LABEL_WIDTH_MM / MM_TO_INCH * DPI)
                HEIGHT_PX = int(LABEL_HEIGHT_MM / MM_TO_INCH * DPI)
                # --- Data ---
                PHARMACY_NAME = "صيدلية الإسراء"
                PRODUCT_NAME = medicine.name
                PRICE = f"{medicine.price} م.ج"
                BARCODE_VALUE = str(medicine.barcode_number)  # Ensure string
                
                # --- Get expiration date from latest stock entry ---
                latest_stock = medicine.stock_entries.filter(
                    expiration_date__gte=timezone.now().date()
                ).order_by('-created_at').first()
                
                EXPIRATION_DATE_FORMATTED = 'MM/YY'
                if latest_stock:
                    exp_date = latest_stock.expiration_date
                    EXPIRATION_DATE_FORMATTED = f"{exp_date.month:02d}/{exp_date.year % 100:02d}"
                
                # --- Font ---
                FONT_PATHS = [
                    "C:\\Windows\\Fonts\\arial.ttf",
                    "C:\\Windows\\Fonts\\Tahoma.ttf",
                    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                ]
                FONT_SIZE = 24
                font = None
                for path in FONT_PATHS:
                    try:
                        font = ImageFont.truetype(path, FONT_SIZE)
                        break
                    except OSError:
                        continue
                if font is None:
                    font = ImageFont.load_default()
                # --- Arabic shaping ---
                PHARMACY_NAME_SHAPED = shape_arabic(PHARMACY_NAME)
                PRODUCT_NAME_SHAPED = shape_arabic(PRODUCT_NAME)
                # --- Create label image ---
                image = Image.new("L", (WIDTH_PX, HEIGHT_PX), 255)
                draw = ImageDraw.Draw(image)
                def get_text_size(draw, text, font):
                    bbox = draw.textbbox((0, 0), text, font=font)
                    width = bbox[2] - bbox[0]
                    height = bbox[3] - bbox[1]
                    return width, height
                # Pharmacy name
                pharmacy_w, pharmacy_h = get_text_size(draw, PHARMACY_NAME_SHAPED, font)
                draw.text(((WIDTH_PX - pharmacy_w) // 2, 5), PHARMACY_NAME_SHAPED, font=font, fill=0)
                # Product name
                product_w, product_h = get_text_size(draw, PRODUCT_NAME_SHAPED, font)
                draw.text(((WIDTH_PX - product_w) // 2, 5 + pharmacy_h + 2), PRODUCT_NAME_SHAPED, font=font, fill=0)
                
                # Draw vertical expiration date on the right side
                try:
                    expiry_font_size = 20
                    expiry_font = ImageFont.truetype(FONT_PATHS[0] if FONT_PATHS else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", expiry_font_size)
                except:
                    expiry_font = font
                
                # Create a larger temporary image with MUCH MORE space
                temp_width = 200
                temp_height = 100
                expiry_temp_img = Image.new("L", (temp_width, temp_height), 255)
                expiry_temp_draw = ImageDraw.Draw(expiry_temp_img)
                
                # Draw text in the center of the large canvas
                expiry_temp_draw.text((50, 40), EXPIRATION_DATE_FORMATTED, font=expiry_font, fill=0)
                
                # Rotate 90 degrees counter-clockwise for vertical display
                expiry_rotated = expiry_temp_img.rotate(90, expand=True)
                
                # Check if rotated image fits in label height, if not resize it
                if expiry_rotated.size[0] > HEIGHT_PX:
                    # Scale down to fit
                    scale_factor = HEIGHT_PX / expiry_rotated.size[0]
                    new_size = (int(expiry_rotated.size[0] * scale_factor), int(expiry_rotated.size[1] * scale_factor))
                    expiry_rotated = expiry_rotated.resize(new_size, Image.LANCZOS)
                
                # Convert to binary (pure black and white) for sharp printing
                expiry_binary = expiry_rotated.convert("1")
                expiry_binary_l = expiry_binary.convert("L")
                
                # Paste on the right side of the label with proper positioning
                right_margin = 2
                expiry_x = WIDTH_PX - expiry_binary_l.size[0] - right_margin
                
                # Better vertical centering
                expiry_y = max(2, (HEIGHT_PX - expiry_binary_l.size[1]) // 2)
                
                image.paste(expiry_binary_l, (expiry_x, expiry_y))
                
                # Price
                price_w, price_h = get_text_size(draw, PRICE, font)
                price_y = HEIGHT_PX - price_h - 15
                if price_y < 0:
                    price_y = 0
                draw.text(((WIDTH_PX - price_w) // 2, price_y), PRICE, font=font, fill=0)
                # Generate the barcode natively at the printer's DPI with a module width
                # that is a whole number of pixels (module_width=0.25mm -> exactly 2px at
                # 203 DPI). The previous approach rendered the barcode at python-barcode's
                # default 300 DPI and then force-resized it with NEAREST to an unrelated
                # target box — that resize rounds each bar's width differently, so bars
                # end up slightly uneven, which is exactly what makes a scanner hunt/retry
                # before it decodes. Generating at the exact target resolution up front
                # means (in the common case) no resize is needed at all, so every bar is a
                # clean, consistent width.
                available_width_px = WIDTH_PX - 20  # leave a small horizontal margin
                available_height_px = HEIGHT_PX - (5 + pharmacy_h + 2 + product_h + 5 + price_h + 15) - 10
                if available_height_px < 24:
                    available_height_px = 24
                module_width_mm = 0.25  # 2px at 203 DPI
                module_height_mm = (available_height_px / DPI) * MM_TO_INCH

                # Unique-per-request path: two overlapping print requests (e.g. the
                # auto-print fired from the "add stock" page racing a manual print from
                # the barcode page) used to share one fixed "barcode_temp.png" filename,
                # so whichever request wrote last would win and the other could end up
                # reading and printing a *different product's* barcode.
                code128 = pybarcode.get('code128', BARCODE_VALUE, writer=ImageWriter())
                barcode_temp_base = os.path.join(tempfile.gettempdir(), f"barcode_{medicine.id}_{uuid.uuid4().hex}")
                barcode_img_path = code128.save(barcode_temp_base, options={
                    "module_width": module_width_mm,
                    "module_height": module_height_mm,
                    "quiet_zone": 2.0,
                    "write_text": False,
                    "dpi": DPI,
                })
                barcode_img = Image.open(barcode_img_path).convert("L")

                # Only reached for unusually long barcode numbers that don't fit at 2px/module.
                # Shrink both dimensions by the same factor so bar-width ratios (and therefore
                # scannability) are preserved, instead of stretching width and height separately.
                if barcode_img.size[0] > available_width_px:
                    scale = available_width_px / barcode_img.size[0]
                    new_size = (available_width_px, max(1, int(barcode_img.size[1] * scale)))
                    barcode_img = barcode_img.resize(new_size, resample=Image.NEAREST)

                # Convert to strict black & white (monochrome) to ensure printer prints solid bars
                barcode_mono = barcode_img.point(lambda x: 0 if x < 128 else 255, '1')
                # Paste monochrome barcode onto label (convert to 'L' to match canvas mode)
                barcode_paste = barcode_mono.convert("L")
                barcode_y = 5 + pharmacy_h + 2 + product_h + 5
                barcode_x = (WIDTH_PX - barcode_img.size[0]) // 2
                image.paste(barcode_paste, (barcode_x, barcode_y))
                # Print to Windows printer
                hDC = win32ui.CreateDC()
                hDC.CreatePrinterDC(printer_name)
                printer_size = hDC.GetDeviceCaps(110), hDC.GetDeviceCaps(111)
                for _ in range(copies):
                    hDC.StartDoc("Barcode Label")
                    hDC.StartPage()
                    dib = ImageWin.Dib(image)
                    x = int((printer_size[0] - image.size[0]) / 2)
                    y = int((printer_size[1] - image.size[1]) / 2)
                    dib.draw(hDC.GetHandleOutput(), (x, y, x + image.size[0], y + image.size[1]))
                    hDC.EndPage()
                    hDC.EndDoc()
                hDC.DeleteDC()
                printed = True
                logger.info("Print job completed successfully")
                messages.success(request, "تمت الطباعة بنجاح")
                # Clean up temp barcode image
                try:
                    os.remove(barcode_img_path)
                except Exception:
                    pass
            except Exception as e:
                error_message = f"Error printing label: {str(e)}"
                logger.error(error_message, exc_info=True)
                messages.error(request, error_message)
    
    # Get expiration date for preview (latest/newest entry)
    latest_stock = None
    expiry_formatted = 'MM/YY'
    if medicine:
        latest_stock = medicine.stock_entries.filter(
            expiration_date__gte=timezone.now().date()
        ).order_by('-created_at').first()
        if latest_stock:
            exp_date = latest_stock.expiration_date
            expiry_formatted = f"{exp_date.month:02d}/{exp_date.year % 100:02d}"
    
    context = {
        'medicine': medicine,
        'printed': printed,
        'error_message': error_message,
        'debug_info': debug_info if settings.DEBUG else None,
        'latest_stock': latest_stock,
        'expiry_formatted': expiry_formatted
    }
    return render(request, 'pharmacy/barcode_print.html', context)

def barcode_print_optimized(request):
    """Optimized barcode printing with adjustable parameters for faster scanner readability"""
    import tempfile
    
    barcode = request.GET.get('barcode')
    medicine = None
    success_message = None
    error_message = None
    barcode_type = request.GET.get('barcode_type', 'ean13')
    module_height = request.GET.get('module_height', '24')
    quiet_zone = request.GET.get('quiet_zone', '3')
    
    if barcode:
        medicine = Medicine.objects.filter(barcode_number=barcode).first()
        
        if medicine and request.method == 'POST' and request.POST.get('print_optimized'):
            try:
                copies = min(int(request.POST.get('copies', 1)), 10)
                barcode_type = request.POST.get('barcode_type', 'ean13')
                module_height = float(request.POST.get('module_height', 24))
                quiet_zone = int(request.POST.get('quiet_zone', 3))
                printer_name = request.POST.get('printer', 'Xprinter')
                
                # Import required libraries
                import win32print
                import win32ui
                from PIL import ImageWin
                import barcode as pybarcode
                from barcode.writer import ImageWriter
                
                # Label settings
                LABEL_WIDTH_MM = 40
                LABEL_HEIGHT_MM = 25
                DPI = 203
                MM_TO_INCH = 25.4
                WIDTH_PX = int(LABEL_WIDTH_MM / MM_TO_INCH * DPI)
                HEIGHT_PX = int(LABEL_HEIGHT_MM / MM_TO_INCH * DPI)
                
                # Data
                PHARMACY_NAME = "صيدلية الإسراء"
                PRODUCT_NAME = medicine.name
                PRICE = f"{medicine.price} ج.م"
                BARCODE_VALUE = str(medicine.barcode_number)
                
                # Font
                FONT_PATHS = [
                    "C:\\Windows\\Fonts\\arial.ttf",
                    "C:\\Windows\\Fonts\\Tahoma.ttf",
                    "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
                ]
                FONT_SIZE = 26
                font = None
                for path in FONT_PATHS:
                    try:
                        font = ImageFont.truetype(path, FONT_SIZE)
                        break
                    except OSError:
                        continue
                if font is None:
                    font = ImageFont.load_default()
                
                # Arabic shaping
                PHARMACY_NAME_SHAPED = shape_arabic(PHARMACY_NAME)
                PRODUCT_NAME_SHAPED = shape_arabic(PRODUCT_NAME[:20])
                
                # Create label image
                image = Image.new("L", (WIDTH_PX, HEIGHT_PX), 255)
                draw = ImageDraw.Draw(image)
                
                def get_text_size(draw, text, font):
                    bbox = draw.textbbox((0, 0), text, font=font)
                    width = bbox[2] - bbox[0]
                    height = bbox[3] - bbox[1]
                    return width, height
                
                # Pharmacy name
                pharmacy_w, pharmacy_h = get_text_size(draw, PHARMACY_NAME_SHAPED, font)
                draw.text(((WIDTH_PX - pharmacy_w) // 2, 3), PHARMACY_NAME_SHAPED, font=font, fill=0)
                
                # Product name (smaller font but still large for visibility)
                small_font = font if FONT_SIZE > 14 else font
                try:
                    small_font = ImageFont.truetype(FONT_PATHS[0] if FONT_PATHS else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 20)
                except:
                    pass
                product_w, product_h = get_text_size(draw, PRODUCT_NAME_SHAPED, small_font)
                draw.text(((WIDTH_PX - product_w) // 2, 3 + pharmacy_h + 1), PRODUCT_NAME_SHAPED, font=small_font, fill=0)
                
                # Generate barcode based on type
                barcode_value = BARCODE_VALUE
                if barcode_type == 'ean13' and len(barcode_value) in (12, 13):
                    barcode_obj = pybarcode.get('ean13', barcode_value, writer=ImageWriter())
                else:
                    barcode_obj = pybarcode.get('code128', barcode_value, writer=ImageWriter())
                
                # Save barcode with optimized settings (Windows-compatible path)
                temp_dir = tempfile.gettempdir()
                barcode_temp_path = os.path.join(temp_dir, f"barcode_opt_{medicine.id}")
                barcode_obj.save(barcode_temp_path, options={
                    "module_height": module_height,
                    "font_size": 0,
                    "text_distance": 0,
                    "quiet_zone": quiet_zone,
                    "write_text": False
                })
                
                # Load, resize and optimize barcode
                barcode_img_x = barcode_temp_path + ".png"
                if not os.path.exists(barcode_img_x):
                    raise FileNotFoundError(f"Barcode file not created: {barcode_img_x}")
                
                barcode_img = Image.open(barcode_img_x).convert("L")
                
                # Calculate barcode dimensions (make barcode bigger)
                available_width = WIDTH_PX - 4
                available_height = HEIGHT_PX - (3 + pharmacy_h + product_h + 12)
                if available_height < 25:
                    available_height = 25
                
                # Resize with NEAREST to keep sharp edges
                barcode_resized = barcode_img.resize((available_width, available_height), resample=Image.NEAREST)
                
                # Convert to strict monochrome for thermal printer
                barcode_mono = barcode_resized.point(lambda x: 0 if x < 128 else 255, '1').convert("L")
                
                # Calculate position
                barcode_y = 3 + pharmacy_h + product_h + 2
                image.paste(barcode_mono, (3, barcode_y))
                
                # Price (use larger font for better visibility)
                price_font = font
                try:
                    price_font = ImageFont.truetype(FONT_PATHS[0] if FONT_PATHS else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf", 24)
                except:
                    price_font = font
                
                price_w, price_h = get_text_size(draw, PRICE, price_font)
                price_y = HEIGHT_PX - price_h - 2
                draw.text(((WIDTH_PX - price_w) // 2, price_y), PRICE, font=price_font, fill=0)
                
                # Print to Windows printer
                hDC = win32ui.CreateDC()
                try:
                    hDC.CreatePrinterDC(printer_name)
                except:
                    # Fallback to default printer
                    hDC.CreatePrinterDC()
                
                # Printer dimensions
                printer_size = (hDC.GetDeviceCaps(110), hDC.GetDeviceCaps(111))
                
                for _ in range(copies):
                    hDC.StartDoc("Optimized Barcode Label")
                    hDC.StartPage()
                    dib = ImageWin.Dib(image)
                    x = int((printer_size[0] - image.size[0]) / 2)
                    y = int((printer_size[1] - image.size[1]) / 2)
                    dib.draw(hDC.GetHandleOutput(), (x, y, x + image.size[0], y + image.size[1]))
                    hDC.EndPage()
                    hDC.EndDoc()
                
                hDC.DeleteDC()
                
                # Clean up
                try:
                    os.remove(barcode_img_x)
                    os.remove(barcode_temp_path)
                except:
                    pass
                
                success_message = f"✅ تمت الطباعة بنجاح! ({copies} نسخة) - {barcode_type.upper()} | حجم: {module_height}mm"
                messages.success(request, success_message)
                logger.info(f"Optimized barcode printed: {barcode} ({barcode_type}, height={module_height}mm)")
                
            except Exception as e:
                error_message = f"❌ خطأ في الطباعة: {str(e)}"
                logger.error(f"Optimized barcode printing error: {str(e)}", exc_info=True)
                messages.error(request, error_message)
    
    context = {
        'medicine': medicine,
        'success_message': success_message,
        'error_message': error_message,
        'barcode_type': barcode_type,
    }
    return render(request, 'pharmacy/barcode_print_optimized.html', context)

@login_required
def invoice_print(request):
    """View for printing invoices (receipts) - Auto-prints on load"""
    try:
        # Get completed sale data from session
        completed_sale = request.session.get('completed_sale')
        
        if not completed_sale:
            messages.error(request, 'No sale data available for printing')
            return redirect('pharmacy:pos')
        
        # Prepare context
        context = {
            'completed_sale': completed_sale,
        }
        
        return render(request, 'pharmacy/invoice_print.html', context)
        
    except Exception as e:
        logger.error(f"Error in invoice_print view: {str(e)}", exc_info=True)
        messages.error(request, f'Error preparing invoice: {str(e)}')
        return redirect('pharmacy:pos')

@login_required
def invoice_print_old(request, sale_id):
    """Reprint an old sale from Sales History straight to the thermal printer —
    same print_invoice_thermal() used for the POS checkout invoice, so a reprint
    looks and prints identically to the original instead of going through the
    old browser print-dialog page."""
    referer = request.META.get('HTTP_REFERER')
    fallback_redirect = redirect(referer) if referer else redirect('pharmacy:sales_history')
    try:
        sale = get_object_or_404(Sale, id=sale_id, is_completed=True)

        completed_sale = {
            'id': sale.id,
            'customer': sale.customer.name if sale.customer else None,
            'items': [
                {
                    'name': item.medicine.name,
                    'quantity': item.quantity,
                    'unit_type': item.get_unit_type_display(),
                    'price': float(item.price),
                    'total': float(item.subtotal)
                }
                for item in sale.items.all()
            ],
            'total': float(sale.total_amount),
            'original_total': float(sale.total_amount),
            'discount_amount': 0,
            'cash_given': float(sale.cash_given),
            'change_return': float(sale.change_return),
            'created_at': timezone.localtime(sale.created_at).strftime('%Y-%m-%d %H:%M:%S'),
        }

        print_invoice_thermal(sale, completed_sale['items'], completed_sale)
        messages.success(request, f'تمت إعادة طباعة الفاتورة رقم {sale.id}')
    except Exception as e:
        logger.error(f"Error reprinting invoice for sale {sale_id}: {str(e)}", exc_info=True)
        messages.error(request, f'حدث خطأ أثناء طباعة الفاتورة: {str(e)}')

    return fallback_redirect

@login_required
def edit_stock_entry(request, entry_id):
    stock_entry = get_object_or_404(StockEntry, id=entry_id)
    medicine = stock_entry.medicine
    today = timezone.now().date()
    
    if request.method == 'POST':
        new_quantity = request.POST.get('quantity')
        new_strips_remaining = request.POST.get('strips_remaining')
        new_expiration_date = request.POST.get('expiration_date')

        try:
            new_quantity = int(new_quantity)
            new_strips_remaining = int(new_strips_remaining)
            new_exp_date = timezone.datetime.strptime(new_expiration_date, '%Y-%m-%d').date()

            # Validate expiration date
            if new_exp_date <= today:
                messages.error(request, 'Expiration date must be in the future')
                return redirect('pharmacy:update_stock', barcode=medicine.barcode_number)

            # Update the stock entry
            stock_entry.quantity = new_quantity
            stock_entry.strips_remaining = new_strips_remaining
            stock_entry.expiration_date = new_exp_date
            stock_entry.save()

            # Update total stock
            medicine.update_stock()

            messages.success(request, f'Successfully updated stock entry for {medicine.name}')
            return redirect('pharmacy:update_stock', barcode=medicine.barcode_number)

        except (ValueError, TypeError):
            messages.error(request, 'Invalid quantity, strips, or expiration date format')
            return redirect('pharmacy:update_stock', barcode=medicine.barcode_number)
    
    context = {
        'stock_entry': stock_entry,
        'medicine': medicine,
        'today': today,
    }
    return render(request, 'pharmacy/edit_stock_entry.html', context)

@login_required
def delete_stock_entry(request, entry_id):
    stock_entry = get_object_or_404(StockEntry, id=entry_id)
    medicine = stock_entry.medicine
    
    if request.method == 'POST':
        try:
            # Store barcode before deletion for redirect
            barcode = medicine.barcode_number
              # Delete the stock entry
            stock_entry.delete()
            
            # Update the total stock
            medicine.update_stock()
            
            response_data = {
                'success': True,
                'message': f'Successfully deleted stock entry for {medicine.name}'
            }
            
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse(response_data)
            
            messages.success(request, response_data['message'])
            return redirect('pharmacy:update_stock', barcode=barcode)
            
        except Exception as e:
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'error': str(e)
                }, status=400)
            messages.error(request, str(e))
            return redirect('pharmacy:update_stock', barcode=medicine.barcode_number)
    
    # If not POST, show confirmation page
    context = {
        'stock_entry': stock_entry,
        'medicine': medicine,
    }
    return render(request, 'pharmacy/delete_stock_entry.html', context)

from django.views.decorators.http import require_GET

@require_GET
@login_required
def get_expiration_dates(request):
    barcode = request.GET.get('barcode')
    try:
        medicine = Medicine.objects.get(barcode_number=barcode)
        # For strips, include entries with strips_remaining > 0
        stock_entries = medicine.stock_entries.filter(
            expiration_date__gte=timezone.now().date()
        ).filter(
            Q(quantity__gt=0) | Q(strips_remaining__gt=0)
        )
        dates = [entry.expiration_date.strftime('%Y-%m-%d') for entry in stock_entries]
        return JsonResponse({'success': True, 'dates': dates})
    except Medicine.DoesNotExist:
        return JsonResponse({'success': False, 'error': 'Medicine not found'})
