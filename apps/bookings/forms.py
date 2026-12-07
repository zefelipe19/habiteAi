from django import forms

from apps.payments.models import BookingCharge


class BookingRequestForm(forms.Form):
    check_in = forms.DateField(
        label='Entrada', input_formats=['%Y-%m-%d'],
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date', 'class': 'form-control'}),
    )
    check_out = forms.DateField(
        label='Saída', input_formats=['%Y-%m-%d'],
        widget=forms.DateInput(format='%Y-%m-%d', attrs={'type': 'date', 'class': 'form-control'}),
    )
    guests = forms.IntegerField(
        label='Hóspedes', min_value=1, initial=1,
        widget=forms.NumberInput(attrs={'class': 'form-control'}),
    )

    def __init__(self, *args, max_guests, today, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['check_in'].widget.attrs['min'] = today.isoformat()
        self.fields['check_out'].widget.attrs['min'] = today.isoformat()
        self.fields['guests'].widget.attrs['max'] = max_guests


class BookingPaymentForm(forms.Form):
    method = forms.ChoiceField(label='Forma de pagamento', choices=BookingCharge.Method.choices, initial='pix')
    email = forms.EmailField(label='E-mail do pagador')
    first_name = forms.CharField(label='Nome', max_length=60)
    last_name = forms.CharField(label='Sobrenome', max_length=60)
    cpf = forms.RegexField(regex=r'^\d{3}\.?\d{3}\.?\d{3}-?\d{2}$', label='CPF', max_length=14)
    payment_method_id = forms.RegexField(regex=r'^[a-z0-9_]{1,32}$', required=False, widget=forms.HiddenInput)
    token = forms.RegexField(regex=r'^[A-Za-z0-9_-]{1,256}$', required=False, widget=forms.HiddenInput)
    device_id = forms.RegexField(regex=r'^[!-~]{1,500}$', required=False, widget=forms.HiddenInput)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.visible_fields():
            field.field.widget.attrs['class'] = 'form-select' if field.name == 'method' else 'form-control'
        self.fields['cpf'].widget.attrs['inputmode'] = 'numeric'

    def clean_cpf(self):
        return self.cleaned_data['cpf'].replace('.', '').replace('-', '')

    def clean(self):
        data = super().clean()
        if data.get('method') in (BookingCharge.Method.CREDIT, BookingCharge.Method.DEBIT):
            if not all(data.get(name) for name in ('token', 'payment_method_id', 'device_id')):
                raise forms.ValidationError('Confira os dados do cartão e aguarde o carregamento do Mercado Pago.')
        return data
