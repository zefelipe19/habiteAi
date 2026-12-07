from django.contrib import messages
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.views import redirect_to_login
from django.core.exceptions import ValidationError
from django.core.paginator import Paginator
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import formats, timezone
from django.views.decorators.http import require_http_methods, require_POST, require_safe
from django.views.decorators.vary import vary_on_headers

from apps.bookings.forms import BookingRequestForm
from apps.bookings.models import Booking
from apps.bookings.services import (
    list_property_booking_requests,
    pending_requests_by_property,
    request_booking,
    respond_to_booking_request,
)

from .forms import (
    PropertyAddressForm,
    PropertyBookingSettingsForm,
    PropertyForm,
    PropertyImageEditForm,
    PropertyImagesForm,
    PropertySearchForm,
    PropertyStatusForm,
)
from .models import Property, PropertyImage
from .services import (
    create_property,
    delete_property_image,
    featured_property_photos,
    list_owner_properties,
    search_published_properties,
    update_property,
    update_property_status,
)


@require_safe
@vary_on_headers('HX-Request', 'HX-History-Restore-Request')
def index(request):
    search_form = PropertySearchForm(request.GET)
    filters_are_valid = search_form.is_valid()
    properties = (
        search_published_properties(**search_form.cleaned_data)
        if filters_are_valid else Property.objects.none()
    )
    context = {
        'search_form': search_form,
        'has_filters': any(search_form.cleaned_data.values()),
        'page_obj': Paginator(properties, 12).get_page(request.GET.get('page')),
        'page_title': 'HabiteAi | Imóveis para alugar',
        'page_description': 'Encontre imóveis para alugar por temporada ou por mês no HabiteAi.',
    }
    if request.headers.get('HX-Request') == 'true' and request.headers.get('HX-History-Restore-Request') != 'true':
        return render(request, 'properties/_search_results.html', context)

    context['featured_photos'] = list(featured_property_photos())
    return render(request, 'index.html', context)


@require_http_methods(['GET', 'HEAD', 'POST'])
def property_detail(request, property_id):
    property_instance = get_object_or_404(
        search_published_properties().select_related('booking_settings'), pk=property_id,
    )
    detail_url = reverse('property_detail', args=[property_id])
    booking_url = f'{detail_url}?reserva=1'
    booking_post = request.method == 'POST'
    can_book = property_instance.accepts_booking_requests and request.user.pk != property_instance.owner_id
    booking_form = None
    if booking_post and not can_book:
        raise Http404
    if booking_post and not request.user.is_authenticated:
        return redirect_to_login(booking_url, reverse('account_login'))
    if can_book:
        booking_form = BookingRequestForm(
            request.POST if booking_post else None,
            max_guests=property_instance.max_guests,
            today=timezone.localdate(),
        )
        if booking_post and booking_form.is_valid():
            try:
                booking = request_booking(property_id=property_id, guest=request.user, **booking_form.cleaned_data)
            except ValidationError as error:
                booking_form.add_error(None, error)
            else:
                if booking.status == Booking.Status.AWAITING_PAYMENT:
                    return redirect('bookings:checkout', booking_id=booking.pk)
                total = formats.number_format(booking.total_amount(), decimal_pos=2, force_grouping=True)
                messages.success(
                    request,
                    f'Pedido de reserva enviado. Total de R$ {total}. Aguarde a aprovação do anfitrião.',
                )
                return redirect(detail_url)

    return render(request, 'properties/property_detail.html', {
        'property': property_instance,
        'photos': [photo for photo in property_instance.images.all() if photo.image],
        'page_title': f'{property_instance.title} | HabiteAi',
        'booking_form': booking_form,
        'booking_url': booking_url,
        'open_booking': booking_post or request.GET.get('reserva') == '1',
        'booking_payments_enabled': settings.BOOKING_PAYMENTS_ENABLED,
    })


@login_required
@require_http_methods(['GET', 'HEAD', 'POST'])
def property_create(request):
    data = request.POST if request.method == 'POST' else None
    form = PropertyForm(data)
    address_form = PropertyAddressForm(data, prefix='address')
    booking_form = PropertyBookingSettingsForm(data, prefix='booking')
    images_form = PropertyImagesForm(
        data,
        request.FILES if data is not None else None,
        image_titles=data.getlist('image_titles') if data is not None else (),
    )

    forms = (form, address_form, booking_form, images_form)
    if data is not None and all([property_form.is_valid() for property_form in forms]):
        booking_settings = booking_form.cleaned_data
        if booking_settings['nightly_rate'] is None:
            booking_settings = None
        try:
            property_instance = create_property(
                owner=request.user,
                address=address_form.cleaned_data,
                booking_settings=booking_settings,
                images=images_form.cleaned_data['images'],
                image_titles=images_form.cleaned_data.get('image_titles'),
                **form.cleaned_data,
            )
        except ValidationError as error:
            form.add_error(None, error.messages)
        except OSError:
            images_form.add_error('images', 'Não foi possível salvar as fotos. Tente novamente.')
        else:
            messages.success(request, 'Imóvel publicado.')
            if not Property.objects.filter(owner=request.user, pk__lt=property_instance.pk).exists():
                return redirect('payments:receiving_settings')
            return redirect('property_create')

    return render(request, 'properties/property_form.html', {
        'form': form,
        'address_form': address_form,
        'booking_form': booking_form,
        'images_form': images_form,
        'reselect_images': bool(request.FILES),
    })


@login_required
@require_safe
def my_properties(request):
    return render(request, 'properties/my_properties.html', {
        'properties': list_owner_properties(owner=request.user),
        'booking_notifications': pending_requests_by_property(owner=request.user),
    })


@login_required
@require_http_methods(['GET', 'HEAD', 'POST'])
def property_manage(request, property_id):
    property_instance = get_object_or_404(list_owner_properties(owner=request.user), pk=property_id)
    status_form = PropertyStatusForm(
        request.POST if request.method == 'POST' else None,
        initial={'status': property_instance.status},
    )
    if request.method == 'POST' and status_form.is_valid():
        try:
            update_property_status(
                owner=request.user, property_id=property_id, status=status_form.cleaned_data['status']
            )
        except Property.DoesNotExist as error:
            raise Http404 from error
        messages.success(request, 'Disponibilidade atualizada.')
        return redirect('property_manage', property_id=property_id)

    booking_requests = list(list_property_booking_requests(property_instance=property_instance))
    return render(request, 'properties/property_manage.html', {
        'property': property_instance,
        'status_form': status_form,
        'edit_form': PropertyForm(instance=property_instance),
        'edit_images_form': PropertyImagesForm(),
        'booking_requests': booking_requests,
        'pending_booking_count': sum(booking.awaiting_response for booking in booking_requests),
    })


@login_required
@require_POST
def property_booking_respond(request, property_id, booking_id):
    status = request.POST.get('status')
    try:
        respond_to_booking_request(owner=request.user, property_id=property_id, booking_id=booking_id, status=status)
    except (Property.DoesNotExist, Booking.DoesNotExist) as error:
        raise Http404 from error
    except ValidationError as error:
        messages.error(request, error.messages[0])
    else:
        if status == Booking.Status.CONFIRMED:
            messages.success(request, 'Reserva confirmada.')
        else:
            messages.success(request, 'Pedido de reserva recusado.')

    return redirect(reverse('property_manage', args=[property_id], fragment='pedidos-de-reserva'))


@login_required
@require_POST
def property_edit(request, property_id):
    property_instance = get_object_or_404(Property, pk=property_id, owner=request.user)
    details_form = PropertyForm(request.POST, instance=property_instance)
    images_form = PropertyImageEditForm(
        request.POST,
        request.FILES,
        image_titles=request.POST.getlist('image_titles'),
        property_instance=property_instance,
    )
    if not all([details_form.is_valid(), images_form.is_valid()]):
        return JsonResponse({
            'errors': [
                f'{form.fields[name].label}. {message}' if name in form.fields else message
                for form in (details_form, images_form)
                for name, messages_for_field in form.errors.items()
                for message in messages_for_field
            ],
        }, status=400)

    edited_fields = request.POST.get('edited_fields')
    fields_to_update = details_form.changed_data if edited_fields is None else edited_fields.split(',')
    try:
        update_property(
            owner=request.user,
            property_id=property_id,
            details={
                name: value for name, value in details_form.cleaned_data.items()
                if name in fields_to_update
            },
            images=images_form.cleaned_data['images'],
            image_titles=images_form.cleaned_data.get('image_titles'),
            removed_image_ids=(photo.pk for photo in images_form.cleaned_data['removed_images']),
        )
    except Property.DoesNotExist as error:
        raise Http404 from error
    except ValidationError as error:
        return JsonResponse({'errors': error.messages}, status=400)
    except OSError:
        return JsonResponse({'errors': ['Não foi possível salvar as fotos. Tente novamente.']}, status=503)

    messages.success(request, 'Alterações salvas.')
    return JsonResponse({'redirect': reverse('property_manage', args=[property_id])})


@login_required
@require_POST
def property_image_delete(request, image_id):
    try:
        property_id = delete_property_image(owner=request.user, image_id=image_id)
    except PropertyImage.DoesNotExist as error:
        raise Http404 from error

    messages.success(request, 'Foto removida do imóvel.')
    return redirect('property_manage', property_id=property_id)
