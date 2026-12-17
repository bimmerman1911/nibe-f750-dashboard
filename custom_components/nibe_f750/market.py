"""Elapsed-time prices and common recovery conditions for one forecast."""
from math import ceil, fsum

QUARTER = 900
TERMINAL_SECONDS = 6 * 3600


class Market:
    """Keep the original tariff and recovery basis across fan and heater trials."""

    def __init__(self, slots, max_hz=None):
        if not slots:
            raise ValueError('Missing price intervals')
        self.periods = []
        for slot in slots:
            start, end, price = slot['start'], slot['end'], slot['price']
            if self.periods and self.periods[-1][1:] == (start, price):
                start, _, _ = self.periods.pop()
            self.periods.append((start, end, price))
        self.end = slots[-1]['end']
        self.recovery = dict(slots[-1])
        if max_hz is not None:
            self.recovery.setdefault('ventilation_max_hz', max_hz)
        self._bands = {}
        self.terminal_price = max(0., self.bands(self.end - TERMINAL_SECONDS)[1])

    def buying_windows(self, earliest):
        """Two-hour prices starting on market quarters or genuine price changes."""
        starts = set(range(ceil(earliest / QUARTER) * QUARTER, int(self.end), QUARTER))
        starts.update(start for start, _, _ in self.periods if start >= earliest)
        for start in sorted(starts):
            stop = min(start + 7200, self.end)
            if stop - start < 3600:
                break
            cost = fsum(price * (min(stop, b) - max(start, a))
                        for a, b, price in self.periods if b > start and a < stop)
            yield start, cost / (stop - start)

    def bands(self, since):
        """Return the time-weighted 20th percentile, median and 80th percentile."""
        cached = self._bands.get(since)
        if cached is not None:
            return cached
        weights = {}
        for start, end, price in self.periods:
            if end > since:
                weights[price] = weights.get(price, 0.) + (end - max(start, since))
        prices = sorted(weights)
        if not prices:
            raise ValueError('No remaining price intervals')
        total = fsum(weights.values())

        def quantile(fraction):
            threshold = total * fraction
            elapsed = 0.
            for index, price in enumerate(prices[:-1]):
                elapsed += weights[price]
                # Preserve the midpoint convention for an exactly even median.
                if fraction == .5 and abs(elapsed - threshold) <= 1e-6:
                    return (price + prices[index + 1]) / 2.
                if elapsed > threshold + 1e-6:
                    return price
            return prices[-1]

        result = quantile(.2), quantile(.5), quantile(.8)
        self._bands[since] = result
        return result


def simulation_slots(slots, *, inline_enabled=False):
    """Discard artificial cuts within a market quarter before integration.

    A cut changes the native integration step size. Keep real changes to
    prices, weather, fan settings or heater availability, plus the market
    clock even when consecutive quarters have identical inputs.
    """
    result = []
    ignored = {'start', 'end', 'dt'}
    if not inline_enabled:
        ignored.add('inline_allowed')
    for slot in slots:
        at = slot['start']
        if result and at % QUARTER and result[-1]['end'] == at:
            last = result[-1]
            if (last['start'] // QUARTER == at // QUARTER
                    and {k: v for k, v in slot.items() if k not in ignored}
                    == {k: v for k, v in last.items() if k not in ignored}):
                result[-1] = {**last, 'end': slot['end'], 'dt': (slot['end'] - last['start']) / 3600.}
                continue
        duration = (slot['end'] - at) / 3600.
        result.append(slot if slot.get('dt') == duration else {**slot, 'dt': duration})
    return result
