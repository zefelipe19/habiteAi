const copyPix = document.querySelector('[data-copy-pix]');
copyPix?.addEventListener('click', async () => {
    const code = document.querySelector('#booking-pix-code');
    code.select();
    try {
        await navigator.clipboard.writeText(code.value);
        copyPix.textContent = 'Código copiado';
    } catch {
        copyPix.textContent = 'Código selecionado para copiar';
    }
});

const checkout = document.querySelector('[data-booking-checkout]');
if (checkout) {
    const method = checkout.elements.namedItem('method');
    const cardFields = checkout.querySelector('[data-card-fields]');
    const status = checkout.querySelector('[data-checkout-status]');
    const button = checkout.querySelector('button[type="submit"]');
    let mercadopago;
    let bin;

    const updateMethod = () => {
        const isPix = method.value === 'pix';
        button.textContent = isPix ? 'Gerar Pix' : 'Pagar com cartão';
        cardFields.hidden = isPix;
        if (!isPix && !mercadopago && window.MercadoPago && checkout.dataset.publicKey) {
            mercadopago = new window.MercadoPago(checkout.dataset.publicKey, { locale: 'pt-BR' });
            const number = mercadopago.fields.create('cardNumber', { placeholder: '0000 0000 0000 0000' });
            number.mount('checkout-card-number');
            mercadopago.fields.create('expirationDate', { placeholder: 'MM/AA' }).mount('checkout-card-expiration');
            mercadopago.fields.create('securityCode', { placeholder: 'Código' }).mount('checkout-card-security');
            number.on('binChange', event => { bin = event.bin; });
        }
    };

    method.addEventListener('change', updateMethod);
    updateMethod();
    checkout.addEventListener('submit', async event => {
        if (method.value === 'pix') {
            button.disabled = true;
            button.textContent = 'Gerando Pix…';
            return;
        }
        event.preventDefault();
        status.hidden = false;
        status.textContent = 'Verificando cartão…';
        button.disabled = true;

        try {
            if (!mercadopago || !bin || !window.MP_DEVICE_SESSION_ID) {
                throw new Error('Confira o número do cartão e aguarde o carregamento do Mercado Pago.');
            }
            const { results } = await mercadopago.getPaymentMethods({ bin });
            const option = results.find(result => result.payment_type_id === method.value);
            if (!option) {
                throw new Error('Este cartão não oferece a modalidade selecionada.');
            }
            const cardholderName = `${checkout.elements.first_name.value} ${checkout.elements.last_name.value}`;
            const { id } = await mercadopago.fields.createCardToken({
                cardholderName,
                identificationType: 'CPF',
                identificationNumber: checkout.elements.cpf.value.replace(/\D/g, ''),
            });
            if (!id) {
                throw new Error('Confira os dados do cartão.');
            }
            checkout.elements.token.value = id;
            checkout.elements.payment_method_id.value = option.id;
            checkout.elements.device_id.value = window.MP_DEVICE_SESSION_ID;
            status.textContent = 'Processando pagamento…';
            checkout.submit();
        } catch (error) {
            status.textContent = error instanceof Error ? error.message : 'Não foi possível validar o cartão. Confira os dados.';
            button.disabled = false;
        }
    });
}
