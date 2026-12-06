from django import forms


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
