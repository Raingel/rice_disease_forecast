"""Run an isolated bounded GRU batch from checksummed station archives.

Results are staged as an artifact only; this script never changes production CSVs.
"""
import argparse
import base64
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile

import pandas as pd

from gru_archive_trial import API, RAW, ROOT, digest, fetch, member


def date_range(start, end):
    start, end = pd.Timestamp(start).normalize(), pd.Timestamp(end).normalize()
    if start < pd.Timestamp('2013-01-01') or end > pd.Timestamp('2026-10-22') or end < start:
        raise ValueError('Prediction range must be within 2013-01-01 to 2026-10-22')
    return start, end, start - pd.Timedelta(days=22), end - pd.Timedelta(days=3) + pd.Timedelta(hours=23)


def weather_frame(sid, start, end, indexed, extension, ext_manifest, ext_archive):
    _, _, first, last = date_range(start, end)
    station = ext_manifest[sid]
    frames = []
    if first.year == 2012:
        raw = member(ext_archive, station['csv'])
        if digest(raw) != station['csv_sha256']:
            raise ValueError('December checksum mismatch: ' + sid)
        frames.append(pd.read_csv(io.BytesIO(raw), compression='gzip'))
    asset = indexed.get('archive_asset')
    archive = None
    if asset:
        archive = fetch(API + '/releases/assets/' + str(asset['id']), binary=True)
        if digest(archive) != asset['sha256']:
            raise ValueError('Archive checksum mismatch: ' + sid)
    for year in range(max(first.year, 2013), last.year + 1):
        entry = indexed['years'][str(year)]
        if archive is None:
            blob = json.loads(fetch(API + '/git/blobs/' + entry['csv_blob']))
            if blob['encoding'] != 'base64':
                raise ValueError('Unexpected Git blob encoding')
            raw = base64.b64decode(blob['content'])
        else:
            raw = member(archive, f'{year}.csv.gz')
        if digest(raw) != entry['output_sha256']:
            raise ValueError(f'Year checksum mismatch: {sid} {year}')
        frames.append(pd.read_csv(io.BytesIO(raw), compression='gzip'))
    frame = pd.concat(frames, ignore_index=True)
    frame['time'] = pd.to_datetime(frame['time'], errors='raise')
    frame = frame.loc[frame.time.between(first, last)].copy()
    expected = pd.date_range(first, last, freq='h')
    fields = ['temperature_2m', 'relativehumidity_2m', 'precipitation', 'u', 'v']
    if not pd.DatetimeIndex(frame.time).equals(expected) or frame[fields].isna().any().any():
        raise ValueError('Incomplete or unordered weather: ' + sid)
    return frame, station


def run(start, end, station_ids, out):
    start, end, first, last = date_range(start, end)
    if not station_ids or len(station_ids) > 10 or len(set(station_ids)) != len(station_ids):
        raise ValueError('Select 1-10 distinct stations')
    progress = json.loads(fetch(RAW + 'progress.json'))
    ext = progress['extensions']['2012-12']
    manifest_raw = fetch(RAW + ext['manifest_path'])
    if digest(manifest_raw) != ext['manifest_sha256']:
        raise ValueError('Manifest checksum mismatch')
    manifest = {s['station_id']: s for s in json.loads(manifest_raw)['stations']}
    ext_archive = None
    if first.year == 2012:
        ext_archive = fetch(API + '/releases/assets/' + str(ext['asset']['id']), binary=True)
        if digest(ext_archive) != ext['asset']['sha256']:
            raise ValueError('Extension checksum mismatch')
    out = Path(out); out.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='gru-batch-') as tmp:
        tmp = Path(tmp); model = tmp / 'models/230127_GRU'; model.mkdir(parents=True)
        weather = tmp / 'weather'; weather.mkdir()
        daily = tmp / 'rice_blast_prediction/data'; daily.mkdir(parents=True)
        for name in ['predictor.py', '230126.h5']:
            shutil.copy2(ROOT / 'models/230127_GRU' / name, model / name)
        for sid in station_ids:
            frame, station = weather_frame(sid, start, end, progress['stations'][sid], ext, manifest, ext_archive)
            frame.to_csv(weather / f"{sid}_trial_{station['lat']}_{station['lon']}.csv", index=False)
        env = dict(os.environ, ERA5_INPUT_DIR=str(weather), BACKFILL_START_DATE=str(start.date()), BACKFILL_END_DATE=str(end.date()))
        subprocess.run([sys.executable, 'predictor.py'], cwd=model, env=env, check=True)
        expected_days = pd.date_range(start, end, freq='D')
        results = []
        for day in expected_days:
            path = daily / f"{day:%Y%m%d}_BlastGRU-TW.csv"
            rows = pd.read_csv(path, dtype={'站號': str})
            if (len(rows) != len(station_ids) or set(rows['站號']) != set(station_ids)
                    or rows['站號'].duplicated().any() or rows['BlastGRU-TW'].isna().any()
                    or not pd.to_datetime(rows['日期']).eq(day).all()):
                raise ValueError('Invalid predictor results: ' + str(day.date()))
            results.append(rows)
        result = pd.concat(results, ignore_index=True)
        result.to_csv(out / 'results.csv.gz', index=False, compression='gzip')
    report = {'start': str(start.date()), 'end': str(end.date()), 'weather_start': str(first),
              'weather_end': str(last), 'stations': station_ids, 'rows': len(result),
              'results_sha256': digest((out / 'results.csv.gz').read_bytes()),
              'mode': 'isolated_trial_not_production'}
    (out / 'audit.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--start', required=True)
    parser.add_argument('--end', required=True)
    parser.add_argument('--stations', nargs='+', required=True)
    parser.add_argument('--output', default='output/gru_archive_batch')
    args = parser.parse_args()
    run(args.start, args.end, args.stations, args.output)
