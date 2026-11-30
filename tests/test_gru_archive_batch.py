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
from gru_history_merge import merge_gru, merge_daily_latest_coordinates
from gru_backfill_checkpoint import choose_batch, plan_hash
from gru_collect_staged import collect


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


def test_collection_rejects_incomplete_and_verifies_full_checkpoint():
    plan = {'weather': {'A': {}}, 'group_size': 10}
    with pytest.raises(ValueError, match='Incomplete staging'):
        collect(plan, [], lambda asset: b'', 2013)
    key = plan_hash(plan)
    dates = pd.date_range('2013-01-01', '2026-10-22', freq='D')
    data = gzip.compress(pd.DataFrame({'站號': ['A'] * len(dates), '日期': dates,
                                       'BlastGRU-TW': [0.5] * len(dates)}).to_csv(index=False).encode())
    audit = json.dumps({'stations': ['A'], 'results_sha256': hashlib.sha256(data).hexdigest()}).encode()
    metadata = json.dumps({'plan_sha256': key, 'batch': 0, 'stations': ['A']}).encode()
    target = io.BytesIO()
    with tarfile.open(fileobj=target, mode='w:gz') as tar:
        for name, content in [('results.csv.gz', data), ('audit.json', audit), ('plan.json', metadata)]:
            item = tarfile.TarInfo(name); item.size = len(content)
            tar.addfile(item, io.BytesIO(content))
    raw = target.getvalue(); checksum = hashlib.sha256(raw).hexdigest()
    asset = {'name': f'gru-{key[:20]}-000-{checksum}.tar.gz',
             'digest': 'sha256:' + checksum, 'state': 'uploaded'}
    frame, actual = collect(plan, [asset], lambda _: raw, 2013)
    assert actual == key and len(frame) == 365


def test_daily_merge_selects_current_coordinates_and_preserves_other_stations():
    old = pd.DataFrame({'站號': ['A', 'A', 'A', 'B'], '日期': ['2013-01-01'] * 4,
                        '站名': ['old'] * 4, 'lat': [24., 24., 23., 25.],
                        'lon': [121., 121., 120., 122.], 'BlastGRU-TW': [1., 2., 3., 4.]})
    new = pd.DataFrame({'站號': ['A'], '日期': ['2013-01-01'], '站名': ['trial'],
                        'lat': [24.], 'lon': [121.], 'BlastGRU-TW': [5.]})
    stations = pd.DataFrame({'站號': ['A'], '站名': ['current'], 'lat': [24.], 'lon': [121.]})
    merged = merge_daily_latest_coordinates(old, new, stations).set_index('站號')
    assert len(merged) == 2 and merged.loc['A', '站名'] == 'current'
    assert merged.loc['A', 'BlastGRU-TW'] == 5. and merged.loc['B', 'BlastGRU-TW'] == 4.
    new.loc[0, 'lat'] = 23.
    with pytest.raises(ValueError, match='latest coordinates'):
        merge_daily_latest_coordinates(old, new, stations)
