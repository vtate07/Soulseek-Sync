"""Deterministic completion estimates and recency-weighted peer observations."""
from __future__ import annotations

from dataclasses import dataclass


OBSERVATION_HALF_LIFE = 14 * 86400
DEFAULT_SPEED = 64 * 1024
DEFAULT_QUEUE_SERVICE = 30_000_000 / 100_000
UNKNOWN_WAIT = 20 * 60


@dataclass
class Estimate:
    wait: float | None
    transfer: float | None
    total: float
    adjusted: float
    reliable: bool
    reason: str


def observe(peer, metric, value, now):
    record = peer.get(metric, {})
    weight = observation_weight(record, now)
    # Bound effective history so that new measurements continue to matter.
    value = (value + record.get('value', 0) * weight) / (1 + weight)
    peer[metric] = {'value': value, 'weight': min(8, weight + 1),
                    'count': record.get('count', 0) + 1, 'at': now}


def observation_weight(record, now):
    return record.get('weight', 0) * 2 ** (-max(0, now - record.get('at', now)) / OBSERVATION_HALF_LIFE)


def observed(peer, metric, now, default, prior=2):
    record = peer.get(metric, {})
    weight = observation_weight(record, now)
    return (record.get('value', 0) * weight + default * prior) / (weight + prior), weight


def observe_position(operation, position, peer, now):
    # A queue may grow as priorities change. Only positive movement estimates
    # its rate, and the elapsed time since last movement includes flat samples.
    old = operation.get('position')
    operation.update(position=position, position_at=now)
    if old is None or position > old:
        operation.update(position_anchor=position, position_anchor_at=now)
    elif position < operation['position_anchor']:
        seconds = now - operation['position_anchor_at']
        if seconds > 0:
            sample = max(1, min(3600, seconds / (operation['position_anchor'] - position)))
            prior = operation.get('seconds_per_position', sample)
            operation['seconds_per_position'] = .7 * prior + .3 * sample
            operation['position_samples'] = operation.get('position_samples', 0) + 1
            observe(peer, 'seconds_per_position', sample, now)
        operation.update(position_anchor=position, position_anchor_at=now)


def estimate(candidate, found, peer, now, *, current=None, fresh_for=900):
    active = current or {}
    fresh = now - found <= fresh_for
    # Search advertisements are often peak/aggregate throughput. Discount them
    # and let measured throughput gradually take over.
    advertised = candidate.upload_speed * 1048576 * .8 if candidate.upload_speed and fresh else 0
    speed, speed_weight = observed(peer, 'speed', now, advertised or DEFAULT_SPEED)
    size = candidate.size or 30_000_000
    transfer = max(0, size - active.get('sample_bytes', active.get('bytes', 0))) / max(1024, speed)
    transfer_known = bool(candidate.size and (advertised or speed_weight >= .75))
    service, rate_weight = observed(peer, 'seconds_per_position', now, DEFAULT_QUEUE_SERVICE)
    wait_prior, wait_weight = observed(peer, 'wait', now, UNKNOWN_WAIT)
    known = False
    reliable = False
    if active.get('position') is not None and now - active.get('position_at', 0) <= fresh_for:
        local_rate = active.get('seconds_per_position')
        stall = now - active.get('position_anchor_at', now)
        pace = local_rate or service
        wait = max(0, active['position'] - 1) * pace + min(stall, max(pace * 3, 900))
        known = True
        reliable = bool(active.get('position_samples') or rate_weight >= 1)
        source = f'reported position {active["position"]}; {pace:.0f}s per place'
    elif not current and candidate.free_slot is True and fresh:
        wait, known, reliable, source = 0, True, True, 'peer reported a free upload slot'
    elif not current and candidate.queue_length is not None and fresh and candidate.queue_length >= 0:
        wait = max(candidate.queue_length, 1) * service
        known, reliable = True, rate_weight >= 1
        source = f'{candidate.queue_length} reported queued; {service:.0f}s per file'
    else:
        wait = wait_prior
        known = wait_weight >= .75
        reliable = wait_weight >= 2
        source = 'historical peer waiting time' if known else 'conservative wait estimate; queue data unavailable'
        if current:
            elapsed = now - active.get('queued_at', active['submitted'])
            # An old estimate is conditional on the transfer still waiting.
            # Keep a floor and gently raise the estimate for unusually long waits.
            wait = max(wait_prior * .35, wait_prior - elapsed) + max(0, elapsed - wait_prior) * .3
            source += '; adjusted for time spent waiting'
    success, _ = observed(peer, 'success', now, .85, prior=5)
    quality, _ = observed(peer, 'quality', now, .8, prior=5)
    total = wait + transfer
    adjusted = total * (1 + .5 * (1 - success) + .35 * (1 - quality) + .25 * (1 - candidate.score))
    return Estimate(wait if known else None, transfer if transfer_known else None, total, adjusted,
                    (transfer_known or bool(current and known)) and reliable,
                    f'{source}; effective speed {speed / 1024:.0f} KiB/s; '
                    f'estimated ranking time {adjusted / 60:.1f} min after reliability and quality adjustment')


def switch_worthwhile(current, alternative, settings):
    before = current.total if current.transfer is not None else current.wait
    if not current.reliable or not alternative.reliable or before is None or alternative.transfer is None:
        return False
    saving = before - alternative.total
    return (alternative.adjusted < current.adjusted and saving >= settings.switch_seconds
            and saving >= before * settings.switch_fraction)
