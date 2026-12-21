"""Native heat-response transitions on the estimated thermal-input basis.

These helpers predict native behaviour. They never issue pump commands and do
not infer metered thermal power or COP from a frequency-based heat proxy.
"""
import math
from datetime import datetime
from zoneinfo import ZoneInfo

from .predictive import background_gain


def _finite(value):
    return isinstance(value,(int,float)) and not isinstance(value,bool) and math.isfinite(value)


def primary_degree_minutes_step(degree_minutes, primary_supply, primary_target, hours):
    """Integrate C1 supply error, in degree-minutes, including during DHW.

    The ECS secondary target regulates its mixing valve. It is not an input
    here. Secondary heat extraction can still change the actual primary supply.
    DHW takes priority over space heating while this demand continues to change.
    """
    if not all(_finite(v) for v in (degree_minutes,primary_supply,primary_target,hours)) or hours<0:
        raise ValueError('Invalid primary degree-minute inputs')
    return max(-3000.,min(1000.,degree_minutes+(primary_supply-primary_target)*hours*60))


def response_step(heat, supply_error, degree_minutes, hours, theta, capacity):
    """Advance the learned *15-minute* ARX map over an arbitrary interval.

    For frozen supply error and degree minutes, q15 = c*q + u. The equivalent
    first-order transition has equilibrium u/(1-c) and decay c**(dt/0.25).
    Applying that transition in 1/5/15-minute subdivisions therefore has the
    same result before physical saturation. No extra, unlearned lag is added.
    """
    if (len(theta)!=4 or not all(_finite(v) for v in [heat,supply_error,degree_minutes,hours,capacity,*theta])
        or hours<0 or capacity<=0 or not 0<=theta[2]<1):
        raise ValueError('Invalid native response model or interval')
    if hours==0:
        return min(capacity,max(0.,heat))
    a,b,c,bias=theta
    u=a*supply_error+b*(-degree_minutes/100)+bias
    if c==0:
        predicted=u
    else:
        equilibrium=u/(1-c)
        predicted=equilibrium+(heat-equilibrium)*c**(hours/.25)
    return min(capacity,max(0.,predicted))


def emitter_estimate(sample, room, model, previous=None):
    """Calibrate effective emitter conductance from available heating readings.

    A near-capacity or separately qualified stable heating observation provides
    q/(Tsupply-Troom), using the
    same nominal-heat basis as the house model. This anchors attainable supply
    to observed operation instead of assuming the requested temperature can be
    reached. A lone snapshot is explicitly provisional: water warming and heat
    stored in pipes/emitters can bias this estimate. Normal-mode/DHW/off samples
    never replace a valid heating calibration.

    The returned small dictionary can be persisted by the caller and passed
    back as ``previous``. Calibration and covariance learning are separate.
    """
    prior=previous if isinstance(previous,dict) else {}
    old=prior.get('conductance_kw_per_k')
    valid_old=_finite(old) and .04<=old<=2.
    supply=sample.get('supply');heat=sample.get('heat');outside=sample.get('outside')
    capacity=model.get('compressor_heat_kw',4.2)
    if not (_finite(room) and _finite(capacity) and capacity>0):
        raise ValueError('Invalid emitter room/capacity input')
    delta=supply-room if _finite(supply) else None
    fraction=sample.get('fraction')
    near_capacity=(_finite(fraction) and fraction>=.9) if fraction is not None else (_finite(heat) and heat>=capacity*.9)
    usable=(sample.get('mode')=='Heating' and (near_capacity or sample.get('steady') is True) and _finite(heat) and .2<=heat<=30
            and delta is not None and delta>=5 and 15<=supply<=80)
    if usable:
        measured=min(2.,max(.04,heat/delta))
        timestamp=sample.get('time')
        # Repeating a cached snapshot must not inflate the observation count.
        repeated=timestamp is not None and timestamp==prior.get('time') and valid_old
        if repeated:
            return dict(prior)
        raw_count=prior.get('observations',0)
        count=raw_count if valid_old and isinstance(raw_count,int) and not isinstance(raw_count,bool) and raw_count>=0 else 0
        steady=sample.get('steady') is True
        raw_steady=prior.get('steady_observations',0)
        steady_count=raw_steady if type(raw_steady) is int and raw_steady>=0 else 0
        fitted=.85*old+.15*measured if valid_old and count>0 and not (steady and not steady_count) else measured
        return {'conductance_kw_per_k':fitted,'observations':count+1,
                'steady_observations':steady_count+int(steady),
                'source':'Observed stable heating proxy' if steady else 'Observed heating proxy','confidence':'Provisional' if (steady and steady_count<2) or count<3 else 'Observed',
                'reference_supply_c':supply,'reference_heat_kw':heat,'time':timestamp}
    if valid_old:
        return dict(prior)
    # Startup prior only. It is not evidence of current attainable supply.
    h=model.get('heat_loss_kw_per_k',.1)
    hour = None
    if model.get('background_gain_kw') and _finite(sample.get('time')):
        hour = datetime.fromtimestamp(sample['time'], ZoneInfo(model.get('timezone', 'Europe/Stockholm'))).hour
    gain=background_gain(model, hour)
    load=max(.1,h*(room-outside)-gain) if _finite(outside) and _finite(h) and _finite(gain) else capacity*.5
    conductance=min(2.,max(.04,load/max(5.,delta or 5.)))
    return {'conductance_kw_per_k':conductance,'observations':0,'source':'Initial emitter estimate','confidence':'Initial'}


def attainable_supply(room, heat_capacity, conductance):
    """Steady-state supply on the calibrated proxy basis; not a hard setpoint cap."""
    if not all(_finite(v) for v in (room,heat_capacity,conductance)) or heat_capacity<0 or conductance<=0:
        raise ValueError('Invalid attainable-supply inputs')
    return room+heat_capacity/conductance


def modulating_supply(supply, equilibrium_supply, degree_minutes, heat, theta,
                      start_dm, running, minutes, max_supply_diff, heating_hours=.5):
    """Aim for a heat output that the degree-minute controller can sustain."""
    _, deficit_weight, carry, bias = theta
    # At steady output the actual and required water temperatures coincide.
    # Solve the learned response at that point for its heating backlog.
    reserve = max(10., -start_dm / 4.)
    equilibrium_dm = (100. * (bias - heat * (1. - carry)) / deficit_weight
                      if deficit_weight > .01 else start_dm)
    equilibrium_dm = min(-reserve, max(-3000., equilibrium_dm))
    # Anticipate water temperature drift during the write interval. Allow the
    # backlog to move towards equilibrium over several intervals.
    water = supply + (equilibrium_supply - supply) * (1. - math.exp(-minutes / (60. * heating_hours))) / 2.
    error = (degree_minutes - equilibrium_dm) / max(30., 3. * minutes)
    if not running:
        error = max(2., error, (degree_minutes - start_dm) / 40.)
    wanted = water + min(8., max(1. - max_supply_diff, error))
    floor = max(supply - max_supply_diff + 1., water + (degree_minutes + reserve) / max(1., minutes))
    return max(wanted, floor) if running else wanted, floor
