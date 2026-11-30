"""Verify staged GRU checkpoints and prepare one year, without production writes."""
import argparse
import io
import json
from pathlib import Path
import re
import tarfile

import numpy as np
import pandas as pd
import requests

from gru_archive_trial import API, digest
from gru_backfill_checkpoint import TAG, START, END


def collect(plan, assets, get_asset, year):
    if not 2013 <= year <= 2026:
        raise ValueError('Year outside the backfill range')
    expected_plan = digest(json.dumps(plan, sort_keys=True, separators=(',', ':')).encode())
    station_ids = sorted(plan['weather'])
    groups = [station_ids[i:i + plan['group_size']] for i in range(0, len(station_ids), plan['group_size'])]
    prefix = 'gru-' + expected_plan[:20] + '-'
    matches = {}
    for asset in assets:
        match = re.fullmatch(re.escape(prefix) + r'(\d{3})-([0-9a-f]{64})\.tar\.gz', asset['name'])
        if not match:
            continue
        index, checksum = int(match.group(1)), match.group(2)
        if index in matches or index >= len(groups):
            raise ValueError('Duplicate or unexpected checkpoint')
        if asset.get('state') != 'uploaded' or asset.get('digest') != 'sha256:' + checksum:
            raise ValueError('Unverified checkpoint metadata')
        matches[index] = (asset, checksum)
    if len(matches) != len(groups):
        raise ValueError(f'Incomplete staging: {len(matches)}/{len(groups)} batches')
    results = []
    expected_dates = pd.date_range(START, END, freq='D')
    for index, group in enumerate(groups):
        asset, checksum = matches[index]
        data = get_asset(asset)
        if digest(data) != checksum:
            raise ValueError('Checkpoint content checksum mismatch')
        with tarfile.open(fileobj=io.BytesIO(data), mode='r:gz') as tar:
            checkpoint = json.load(tar.extractfile('plan.json'))
            audit = json.load(tar.extractfile('audit.json'))
            data = tar.extractfile('results.csv.gz').read()
        if (checkpoint['plan_sha256'] != expected_plan or checkpoint['batch'] != index
                or checkpoint['stations'] != group or audit['stations'] != group
                or audit['results_sha256'] != digest(data)):
            raise ValueError('Checkpoint provenance mismatch')
        frame = pd.read_csv(io.BytesIO(data), compression='gzip', dtype={'站號': str})
        frame['日期'] = pd.to_datetime(frame['日期'], errors='raise')
        if (set(frame['站號']) != set(group) or frame.duplicated(['站號', '日期']).any()
                or len(frame) != len(group) * len(expected_dates)
                or not frame['日期'].isin(expected_dates).all()
                or not np.isfinite(pd.to_numeric(frame['BlastGRU-TW'], errors='raise')).all()):
            raise ValueError('Checkpoint has invalid station-day results')
        results.append(frame.loc[frame['日期'].dt.year.eq(year)])
    result = pd.concat(results, ignore_index=True)
    result['日期'] = result['日期'].dt.strftime('%Y-%m-%d')
    return result, expected_plan


def main():
    import os
    parser = argparse.ArgumentParser()
    parser.add_argument('--year', required=True, type=int)
    parser.add_argument('--output', required=True, type=Path)
    args = parser.parse_args()
    session = requests.Session()
    session.headers.update({'Authorization': 'Bearer ' + os.environ['GITHUB_TOKEN'],
                            'Accept': 'application/vnd.github+json'})
    response = session.get(API + '/releases/tags/' + TAG, timeout=60); response.raise_for_status()
    release = response.json(); assets = []; page = 1
    while True:
        response = session.get(API + f'/releases/{release["id"]}/assets', params={'per_page': 100, 'page': page}, timeout=60)
        response.raise_for_status(); values = response.json(); assets.extend(values)
        if len(values) < 100:
            break
        page += 1
    def get_asset(asset):
        response = session.get(API + '/releases/assets/' + str(asset['id']),
                               headers={'Accept': 'application/octet-stream'}, timeout=(30, 180))
        response.raise_for_status()
        return response.content
    plans = [a for a in assets if re.fullmatch(r'plan-[0-9a-f]{64}\.json', a['name'])]
    if len(plans) != 1:
        raise ValueError('Expected exactly one staging plan')
    plan_raw = get_asset(plans[0])
    if plans[0]['name'] != 'plan-' + digest(plan_raw) + '.json':
        raise ValueError('Plan content checksum mismatch')
    result, key = collect(json.loads(plan_raw), assets, get_asset, args.year)
    args.output.mkdir(parents=True, exist_ok=True)
    target = args.output / f'{args.year}_gru_staged.csv.gz'
    result.to_csv(target, index=False, compression='gzip')
    print(json.dumps({'year': args.year, 'plan_sha256': key, 'rows': len(result),
                      'sha256': digest(target.read_bytes()), 'production_written': False}))


if __name__ == '__main__':
    main()
