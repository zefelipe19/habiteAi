from django import forms


class SplitConsentForm(forms.Form):
    seller_email = forms.EmailField(
        label='E-mail da conta Mercado Pago',
        max_length=254,
        widget=forms.EmailInput(attrs={'class': 'form-control', 'autocomplete': 'email'}),
    )
