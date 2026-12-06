from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.http import require_http_methods

from .forms import SplitConsentForm
from .mercado_pago import MercadoPagoError
from .services import get_split_consent, invite_receiver, refresh_split_consent


@login_required
@never_cache
@require_http_methods(['GET', 'HEAD', 'POST'])
def receiving_settings(request):
    consent = get_split_consent(user=request.user)
    initial_email = consent.seller_email if consent else request.user.email
    form = SplitConsentForm(initial={'seller_email': initial_email})

    if request.method == 'POST':
        action = request.POST.get('action')
        if action == 'refresh' and consent and consent.receiver_id:
            try:
                refresh_split_consent(consent)
            except (ImproperlyConfigured, MercadoPagoError):
                messages.error(request, 'Não foi possível verificar a conexão agora. Tente novamente em instantes.')
            return redirect('payments:receiving_settings')

        if action != 'invite':
            return HttpResponseBadRequest()
        if consent and not consent.can_invite:
            return redirect('payments:receiving_settings')

        form = SplitConsentForm(request.POST)
        if form.is_valid():
            try:
                invite_receiver(user=request.user, seller_email=form.cleaned_data['seller_email'])
            except ImproperlyConfigured:
                form.add_error(None, 'A conexão com o Mercado Pago está indisponível no momento.')
            except MercadoPagoError as error:
                if error.status_code == 409:
                    form.add_error('seller_email', 'O convite não está disponível para essa conta Mercado Pago.')
                else:
                    form.add_error(None, 'Não foi possível criar o convite agora. Tente novamente em instantes.')
            except ValidationError as error:
                form.add_error('seller_email', error)
            else:
                return redirect('payments:receiving_settings')
            consent = get_split_consent(user=request.user)

    return render(request, 'payments/receiving_settings.html', {
        'consent': consent,
        'form': form,
        'test_mode': settings.MERCADO_PAGO_SPLIT_CONSENT_TEST_MODE,
    })
