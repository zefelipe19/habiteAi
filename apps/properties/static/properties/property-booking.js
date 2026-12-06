const bookingDialog = document.querySelector('[data-booking-dialog]');
const bookingTrigger = document.querySelector('[data-booking-open]');

if (typeof bookingDialog?.showModal === 'function' && bookingTrigger) {
    const bookingClose = bookingDialog.querySelector('[data-booking-close]');

    bookingTrigger.addEventListener('click', (event) => {
        if (event.defaultPrevented || event.ctrlKey || event.metaKey || event.altKey || event.shiftKey) {
            return;
        }
        event.preventDefault();
        if (!bookingDialog.open) {
            bookingDialog.showModal();
        }
    });
    bookingClose.addEventListener('click', (event) => {
        event.preventDefault();
        bookingDialog.close();
    });
    bookingDialog.addEventListener('close', () => bookingTrigger.focus());

    if (bookingDialog.open) {
        bookingDialog.removeAttribute('open');
        bookingDialog.showModal();
    }
}

const bookingForm = bookingDialog?.querySelector('form');

if (bookingForm) {
    const checkIn = bookingForm.elements.namedItem('check_in');
    const checkOut = bookingForm.elements.namedItem('check_out');
    const estimate = bookingForm.querySelector('[data-booking-estimate]');
    const total = estimate.querySelector('output');
    const formatter = new Intl.NumberFormat('pt-BR', { style: 'currency', currency: bookingForm.dataset.currency });
    const millisecondsPerDay = 24 * 60 * 60 * 1000;

    const updateEstimate = () => {
        const nights = (checkOut.valueAsNumber - checkIn.valueAsNumber) / millisecondsPerDay;
        const showEstimate = nights > 0 && checkIn.validity.valid && checkOut.validity.valid;
        estimate.hidden = !showEstimate;
        total.value = showEstimate ? formatter.format(Number(bookingForm.dataset.nightlyRate) * nights) : '';
    };

    checkIn.addEventListener('input', updateEstimate);
    checkOut.addEventListener('input', updateEstimate);
    updateEstimate();
}
