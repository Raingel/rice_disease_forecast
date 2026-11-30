import gzip
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path

import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'scripts'))
import gru_archive_batch as batch
from gru_history_merge import merge_gru
from gru_backfill_checkpoint import choose_batch, plan_hash


def test_prediction_boundaries():
    _, _, first, last = batch.date_range('2013-01-01', '2013-01-07')
    assert first == pd.Timestamp('2012-12-10')
    assert last == pd.Timestamp('2013-01-04 23:00')
    with pytest.raises(ValueError):
        batch.date_range('2012-12-31', '2013-01-01')
    with pytest.raises(ValueError):
        batch.date_range('2026-10-22', '2026-10-23')


def test_weather_validation_detects_missing_hour(monkeypatch):
    dates = pd.date_range('2012-12-01', '2013-01-04 23:00', freq='h')
    frame = pd.DataFrame({'time': dates})
    for field in ['temperature_2m', 'relativehumidity_2m', 'precipitation', 'u', 'v']:
        frame[field] = 1.0
    def compressed(df):
        return gzip.compress(df.to_csv(index=False).encode())
    dec = compressed(frame[frame.time.dt.year == 2012])
    jan = compressed(frame[frame.time.dt.year == 2013].iloc[1:])
    def archive(name, data):
        target = io.BytesIO()
        with tarfile.open(fileobj=target, mode='w') as tar:
            item = tarfile.TarInfo(name); item.size = len(data)
            tar.addfile(item, io.BytesIO(data))
        return target.getvalue()
    extension = archive('test.csv.gz', dec)
    station_archive = archive('2013.csv.gz', jan)
    sha = lambda x: hashlib.sha256(x).hexdigest()
    indexed = {'archive_asset': {'id': 1, 'sha256': sha(station_archive)},
               'years': {'2013': {'output_sha256': sha(jan)}}}
    manifest = {'test': {'csv': 'test.csv.gz', 'csv_sha256': sha(dec)}}
    monkeypatch.setattr(batch, 'fetch', lambda *args, **kwargs: station_archive)
    with pytest.raises(ValueError, match='Incomplete'):
        batch.weather_frame('test', '2013-01-01', '2013-01-07', indexed, {}, manifest, extension)


def test_merge_preserves_other_models_and_unmentioned_stations():
    old = pd.DataFrame({'站號': ['A', 'B'], '日期': ['2013-01-01'] * 2,
                        'BlastGRU-TW': [1., 2.], 'other': [8., 9.], 'lat': [24., 25.],
                        'BlastGRU-TW_history_status': ['missing', 'ok']})
    new = pd.DataFrame({'站號': ['A', 'C'], '日期': ['2013-01-01'] * 2,
                        'BlastGRU-TW': [3., 4.], 'lat': [24., 26.]})
    merged = merge_gru(old, new).set_index('站號')
    assert merged.loc['A', 'BlastGRU-TW'] == 3.
    assert merged.loc['A', 'other'] == 8.
    assert merged.loc['A', 'BlastGRU-TW_history_status'] == 'ok'
    assert merged.loc['B', 'BlastGRU-TW'] == 2.
    assert merged.loc['B', 'other'] == 9.
    assert merged.loc['C', 'BlastGRU-TW'] == 4.
    new.loc[0, 'lat'] = 23.
    with pytest.raises(ValueError, match='coordinates'):
        merge_gru(old, new)


def test_checkpoint_selects_first_missing_batch():
    plan = {'weather': {'C': {}, 'A': {}, 'B': {}}, 'group_size': 2}
    assert choose_batch(plan, []) == (0, ['A', 'B'])
    prefix = 'gru-' + plan_hash(plan)[:20]
    def asset(index, digit):
        checksum = digit * 64
        return {'name': prefix + f'-{index:03d}-' + checksum + '.tar.gz',
                'digest': 'sha256:' + checksum, 'state': 'uploaded'}
    assert choose_batch(plan, [asset(0, 'a')]) == (1, ['C'])
    assert choose_batch(plan, [asset(0, 'a'), asset(1, 'b')]) == (None, [])
    with pytest.raises(ValueError, match='Multiple checkpoints'):
        choose_batch(plan, [asset(0, 'a'), asset(0, 'b')])
