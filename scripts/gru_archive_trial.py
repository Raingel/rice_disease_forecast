"""Run the unmodified GRU predictor on a verified, isolated cross-year sample."""
import hashlib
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
import requests

ROOT = Path(__file__).resolve().parents[1]
API = 'https://api.github.com/repos/Raingel/rice_disease_forecast'
RAW = 'https://raw.githubusercontent.com/Raingel/rice_disease_forecast/weather-archive-2013/'
SID = os.getenv('TRIAL_STATION', '466881')
START = pd.Timestamp('2013-01-01')
END = pd.Timestamp('2013-01-07')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fetch(url, binary=False):
    token = os.getenv('GITHUB_TOKEN', '')
    headers = {'Accept': 'application/octet-stream' if binary else 'application/vnd.github+json'}
    if token:
        headers['Authorization'] = 'Bearer ' + token
    response = requests.get(url, headers=headers, timeout=(30, 180))
    response.raise_for_status()
    return response.content


def member(archive, name):
    with tarfile.open(fileobj=io.BytesIO(archive), mode='r:*') as tar:
        item = tar.getmember(name)
        if not item.isfile():
            raise ValueError('Expected regular archive member: ' + name)
        return tar.extractfile(item).read()


def run():
    progress = json.loads(fetch(RAW + 'progress.json'))
    ext = progress['extensions']['2012-12']
    manifest_raw = fetch(RAW + ext['manifest_path'])
    if digest(manifest_raw) != ext['manifest_sha256']:
        raise ValueError('Extension manifest checksum mismatch')
    manifest = json.loads(manifest_raw)
    station = next(x for x in manifest['stations'] if x['station_id'] == SID)
    ext_archive = fetch(API + '/releases/assets/' + str(ext['asset']['id']), binary=True)
    if digest(ext_archive) != ext['asset']['sha256']:
        raise ValueError('Extension asset checksum mismatch')
    old = member(ext_archive, station['csv'])
    if digest(old) != station['csv_sha256']:
        raise ValueError('December station checksum mismatch')
    indexed = progress['stations'][SID]
    asset = indexed.get('archive_asset')
    if asset:
        archive = fetch(API + '/releases/assets/' + str(asset['id']), binary=True)
        if digest(archive) != asset['sha256']:
            raise ValueError('Station archive checksum mismatch')
        current = member(archive, '2013.csv.gz')
    else:
        blob = json.loads(fetch(API + '/git/blobs/' + indexed['years']['2013']['csv_blob']))
        if blob['encoding'] != 'base64':
            raise ValueError('Unexpected station Git blob encoding')
        current = base64.b64decode(blob['content'])
    if digest(current) != indexed['years']['2013']['output_sha256']:
        raise ValueError('2013 station checksum mismatch')
    df = pd.concat([pd.read_csv(io.BytesIO(x), compression='gzip') for x in (old, current)], ignore_index=True)
    df['time'] = pd.to_datetime(df['time'], errors='raise')
    first = START - pd.Timedelta(days=22)
    last = END - pd.Timedelta(days=3) + pd.Timedelta(hours=23)
    df = df.loc[df['time'].between(first, last)].copy()
    required = ['temperature_2m', 'relativehumidity_2m', 'precipitation', 'u', 'v']
    if not pd.DatetimeIndex(df['time']).equals(pd.date_range(first, last, freq='h')):
        raise ValueError('Missing, duplicate, or unordered hourly observations')
    if df[required].isna().any().any():
        raise ValueError('Missing weather values')
    output = ROOT / 'output/gru_archive_trial'
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='gru-trial-') as tmp:
        tmp = Path(tmp); model = tmp / 'models/230127_GRU'; model.mkdir(parents=True)
        inp = tmp / 'weather'; inp.mkdir()
        (tmp / 'rice_blast_prediction/data').mkdir(parents=True)
        for name in ['predictor.py', '230126.h5']:
            shutil.copy2(ROOT / 'models/230127_GRU' / name, model / name)
        df.to_csv(inp / f"{SID}_trial_{station['lat']}_{station['lon']}.csv", index=False)
        env = dict(os.environ, ERA5_INPUT_DIR=str(inp), BACKFILL_START_DATE=str(START.date()), BACKFILL_END_DATE=str(END.date()))
        subprocess.run([sys.executable, 'predictor.py'], cwd=model, env=env, check=True)
        files = sorted((tmp / 'rice_blast_prediction/data').glob('*_BlastGRU-TW.csv'))
        if len(files) != 7:
            raise ValueError(f'Expected seven daily files, got {len(files)}')
        for f in files:
            result = pd.read_csv(f, dtype={'站號': str})
            if len(result) != 1 or result.loc[0, '站號'] != SID or pd.isna(result.loc[0, 'BlastGRU-TW']):
                raise ValueError('Invalid prediction: ' + f.name)
            shutil.copy2(f, output / f.name)
    report = {'station_id': SID, 'prediction_start': str(START.date()), 'prediction_end': str(END.date()),
              'weather_start': str(first), 'weather_end': str(last), 'hours': len(df),
              'station_coordinates': [station['lat'], station['lon']],
              'extension_asset_sha256': ext['asset']['sha256'],
              'station_archive_sha256': asset['sha256'] if asset else None,
              'station_2013_sha256': indexed['years']['2013']['output_sha256'],
              'daily_files': len(files)}
    (output / 'audit.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print(json.dumps(report, indent=2))


if __name__ == '__main__':
    run()
