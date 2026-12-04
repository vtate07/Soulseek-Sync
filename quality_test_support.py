"""Media doubles for orchestration tests that supply placeholder audio bytes."""
from pathlib import Path
from unittest.mock import Mock, patch

import audio_quality
import soulseek_dj_sync


def fake_mp3_encoder(payload, *, source_kbps=320, output_kbps=320):
    """Stand in for the shared encoder in orchestration tests using fake bytes."""
    def encode(source, destination, **kwargs):
        codec = soulseek_dj_sync.probe(source)['codec']
        Path(destination).write_bytes(payload)
        return dict(source_codec=codec, source_kbps=source_kbps, mp3_kbps=output_kbps,
                    mode='lossless source' if soulseek_dj_sync.is_lossless_codec(codec) else 'lossy source')
    return encode


def stub_media(stack, *, cutoff=20000, high_band=-10):
    edge, band = Mock(return_value=cutoff), Mock(return_value=high_band)

    def decode(path, meta):
        duration = meta['duration']
        return dict(decoded_duration=duration, decoded_samples_per_channel=round(duration * meta['sample_rate']),
                    decode_error='', channel_peaks=[])

    stack.enter_context(patch.object(soulseek_dj_sync, 'tags', return_value={}))
    stack.enter_context(patch.object(audio_quality, 'decode', side_effect=decode))
    stack.enter_context(patch.object(audio_quality, 'measure_spectrum',
                                   side_effect=lambda path, duration, **options: (edge(path, duration), band(path, duration))))
    return edge, band
