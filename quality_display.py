"""Compact labels for measured and advertised audio properties."""


def bitrate_label(metadata, quality=None):
    declared = metadata.get('kbps')
    estimated = (quality or {}).get('estimated_source_kbps')
    estimate_text = (quality or {}).get('estimated_source_label')
    label = f'{declared:.0f}' if declared else 'Unknown'
    if estimated and (not declared or abs(estimated - declared) > 5):
        return f'{label} → ~{estimated:.0f}'
    if estimate_text and estimate_text != 'Unknown':
        return f'{label} · {estimate_text}'
    return label


def duration_label(seconds):
    if not seconds:
        return '—'
    minutes, seconds = divmod(round(seconds), 60)
    return f'{minutes}:{seconds:02}'
