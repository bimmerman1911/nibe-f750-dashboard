"""Fit space-heating performance across speed, condenser temperature and extract air."""
from __future__ import annotations

from dataclasses import dataclass
from statistics import mean
from typing import TYPE_CHECKING

from .space_heat import BT12_GRID, HZ_GRID, Table, compressor_kw

if TYPE_CHECKING:
    import numpy as np

DAY = 86400.
# The kernel is continuous across all four coordinates. The broad trend can
# cross gaps inside this envelope, with progressively less support at the edge.
NEIGHBOURHOOD = (18., 9., 35., 3.5)


def _features(points):
    import numpy as np

    hz, bt12, flow, inlet = points.T
    return np.column_stack((np.ones(len(points)), np.log2(hz / 55.), (bt12 - 35.) / 15.,
                            (flow - 175.) / 55., (inlet - 20.) / 5.))


def _ridge(features, targets, weights):
    import numpy as np

    weighted = features.T * weights
    regularisation = np.diag((0., 2., 2., 2., 2.))
    return np.linalg.solve(weighted @ features + regularisation, weighted @ targets)


@dataclass(frozen=True)
class Surface:
    points: np.ndarray
    values: np.ndarray
    recency: np.ndarray
    coefficients: np.ndarray | None = None
    trend_weight: float = 0.
    holdout_heat_error: float | None = None
    holdout_duty_error: float | None = None
    holdout: dict | None = None
    loads: np.ndarray | None = None

    def evaluate(self, queries, local_limit, ceiling=None):
        import numpy as np

        difference = (queries[:, None, :] - self.points) / NEIGHBOURHOOD
        distance_squared = np.einsum('ijk,ijk->ij', difference, difference)
        weights = np.maximum(0., 1. - distance_squared)**2 * self.recency
        # Keep the four physical coordinates. As the query approaches full
        # load, taper the influence of runs far below their own ceiling or
        # the requested speed, including support for the broad trend.
        trend_support = 1.
        if ceiling is not None:
            cap = np.asarray(ceiling).reshape(-1, 1)
            high = np.clip((queries[:, :1] / cap - .70) / .20, 0., 1.)
            similar = np.clip((.20 - abs(queries[:, :1] - self.points[:, 0]) / cap) / .10, 0., 1.)
            if self.loads is not None:
                similar *= np.clip((self.loads - .70) / .15, 0., 1.)
            weights *= 1. - high * (1. - similar)
            nearby = similar * (abs(difference[:, :, 2]) < 1.)
            trend_support = 1. - high[:, 0] * (1. - nearby.max(axis=1))
        total = weights.sum(axis=1)
        weighted_values = np.einsum('ij,jk->ik', weights, self.values)
        local_values = weighted_values / np.maximum(total[:, None], 1e-12)
        # Evidence beyond the three strongest runs tapers in smoothly as
        # further neighbours enter the kernel.
        extra_evidence = total - np.partition(weights, -3, axis=1)[:, -3:].sum(axis=1)
        coverage = np.clip(extra_evidence / .6, 0., 1.)
        # Test agreement by predicting each nearby run from the others.
        # Distant observations fade out of the check with their kernel weight.
        leave_out = ((weighted_values[:, None, :] - weights[..., None] * self.values)
                     / np.maximum(total[:, None, None] - weights[..., None], 1e-12))
        heat_error = np.abs(leave_out[..., 0] / self.values[:, 0] - 1.) / .25
        duty_error = np.abs(leave_out[..., 1] - self.values[:, 1]) / .20
        relative_weights = weights / np.maximum(weights.max(axis=1, keepdims=True), 1e-12)
        disagreement = (np.maximum(heat_error, duty_error) * relative_weights).max(axis=1)
        local = local_limit * coverage * np.maximum(0., 1. - disagreement)

        influence = local.copy()
        estimates = local[:, None] * local_values
        if self.coefficients is not None:
            extent = np.maximum(self.points.min(axis=0) - queries, queries - self.points.max(axis=0))
            envelope = np.clip(1. - (extent / NEIGHBOURHOOD).max(axis=1), 0., 1.)
            nearness = 1. / (1. + distance_squared.min(axis=1) / 4.)
            trend = self.trend_weight * envelope * nearness * (1. - local) * trend_support
            predicted = _features(queries) @ self.coefficients
            predicted[:, 0] = np.exp(predicted[:, 0])
            predicted = np.clip(predicted, self.values.min(axis=0), self.values.max(axis=0))
            estimates += trend[:, None] * predicted
            influence += trend
        return np.column_stack((influence, estimates)), local


def _validate(train, test, points):
    """Score only the learned part of the map, before blending in the prior."""
    # A window crossing the split must never contribute to its own prediction.
    cutoff = min(r.end - 3600. * r.hours for r in test)
    earlier = [r for r in train if r.end <= cutoff]
    fitted = _fit(earlier, cutoff, validate=False)
    limits = [r.limit or float('inf') for r in test]
    predictions = (fitted.evaluate(points, .55 if test[0].steady else .90, limits)[0]
                   if fitted else [(0., 0., 0.)] * len(test))
    groups = {'load': {}, 'speed_hz': {}, 'airflow_m3h': {}, 'defrosts_per_hour': {}}
    for r, (support, heat, power) in zip(test, predictions):
        error = None
        if support > 1e-8 and power > 0.:
            kw = float(r.hz * heat / support)
            electric = float(compressor_kw(r.hz, r.bt12) * power / support)
            error = (abs(kw - r.heat_kwh / r.hours), abs(kw / electric - r.heat_kwh / r.electric_kwh))
        load = ('unknown' if not r.limit else 'below_60%' if r.hz < .60 * r.limit
                else '60_to_85%' if r.hz < .85 * r.limit else '85%_and_above')
        speed = 'below_45' if r.hz < 45 else '45_to_65' if r.hz < 65 else '65_and_above'
        flow = ('below_160' if r.flow < 160 else '160_to_182' if r.flow < 182 else
                '182_to_203' if r.flow < 203 else '203_to_225' if r.flow < 225 else '225_and_above')
        # A complete cycle has at most one defrost. A selected plateau
        # has no information about the frequency of defrosts around it.
        rate = ('unobserved' if r.steady else 'none' if not r.defrost_hours else
                'up_to_one' if r.hours >= 1. - 1e-8 else 'above_one')
        for axis, key in (('load', load), ('speed_hz', speed), ('airflow_m3h', flow), ('defrosts_per_hour', rate)):
            groups[axis].setdefault(key, []).append(error)
    for bins in groups.values():
        for key, samples in bins.items():
            scored = [pair for pair in samples if pair is not None]
            bins[key] = {'held_out': len(samples), 'scored': len(scored),
                         'heat_mae_kw': round(mean(e[0] for e in scored), 4) if scored else None,
                         'cop_mae': round(mean(e[1] for e in scored), 4) if scored else None}
    return {'training_runs': len(earlier), 'held_out': len(test), **groups}


def _fit(runs, now, *, validate=True):
    import numpy as np

    if len(runs) < 4:
        return None
    # Separate active operation from elapsed-time cycle performance, which
    # already includes any recorded defrost time and electrical input.
    points = np.asarray([(r.hz, r.bt12, r.flow, r.inlet) for r in runs])
    values = np.asarray([(r.heat_kwh / r.hours / r.hz,
                          min(1.1, r.electric_kwh / r.hours / compressor_kw(r.hz, r.bt12))) for r in runs])
    recency = np.exp(-np.asarray([now - r.end for r in runs]) / (14. * DAY))
    # Older stores have measured Hz but no relative load. Compare by actual
    # speed alone until Recorder can reconstruct the effective ceiling.
    loads = np.asarray([r.hz / r.limit if r.limit else 1. for r in runs])
    if len(runs) < 8:
        return Surface(points, values, recency, loads=loads)
    features = _features(points)
    targets = np.column_stack((np.log(values[:, 0]), values[:, 1]))
    split = len(runs) - max(2, len(runs) // 5)
    trained = _ridge(features[:split], targets[:split], recency[:split])
    error = features[split:] @ trained - targets[split:]
    heat_error = float(np.median(np.abs(np.expm1(error[:, 0]))))
    duty_error = float(np.median(np.abs(error[:, 1])))
    confidence = .65 * min(1., len(runs) / 20.) * max(0., 1. - max(heat_error / .35, duty_error / .25))
    coefficients = _ridge(features, targets, recency) if confidence > 0. else None
    holdout = _validate(runs[:split], runs[split:], points[split:]) if validate else None
    return Surface(points, values, recency, coefficients, confidence, heat_error, duty_error, holdout, loads)


@dataclass(frozen=True)
class COPMap:
    cycles: Surface | None
    steady: Surface | None

    def table(self, flow, inlet, ceiling=None):
        """Cache a four-coordinate surface at the air conditions of this plan."""
        import numpy as np

        queries = np.asarray([(hz, bt12, flow, inlet) for hz in HZ_GRID for bt12 in BT12_GRID])
        shape = (len(HZ_GRID), len(BT12_GRID))

        def grid(surface, limit):
            if surface is None:
                return (), (), ()
            points, local = surface.evaluate(queries, limit, ceiling)
            values = points.reshape(*shape, 3)
            bands = tuple(hz for hz, present in zip(HZ_GRID, (values[..., 0] > 1e-8).any(axis=1)) if present)
            local_bands = tuple(hz for hz, present in zip(HZ_GRID, (local.reshape(shape) > 1e-8).any(axis=1)) if present)
            cells = tuple(tuple(tuple(point) for point in row) for row in values.tolist()) if bands else ()
            return cells, bands, local_bands

        cycles, cycle_bands, local_cycles = grid(self.cycles, .90)
        steady, steady_bands, local_steady = grid(self.steady, .55)
        bands = tuple(sorted(set(cycle_bands + steady_bands)))
        local_bands = tuple(sorted(set(local_cycles + local_steady)))
        return Table(cycles, bands, steady, steady_bands, local_bands) if bands else None

    def diagnostics(self):
        return {name: {'runs': len(surface.points), 'weight': round(surface.trend_weight, 3),
                       'holdout_heat_error': surface.holdout_heat_error,
                       'holdout_duty_error': surface.holdout_duty_error,
                       'holdout': surface.holdout}
                for name, surface in (('cycles', self.cycles), ('steady', self.steady)) if surface is not None}


def fit_cop_map(runs, now):
    """Fit once per forecast, across all recent qualified observations."""
    chronological = sorted((r for r in runs if 0 <= now-r.end <= 21.*DAY), key=lambda r: r.end)
    return COPMap(_fit([r for r in chronological if not r.steady], now),
                  _fit([r for r in chronological if r.steady], now))
