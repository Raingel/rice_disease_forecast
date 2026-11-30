"""Stage one deterministic GRU archive batch as a resumable release asset."""
import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile

import requests

from gru_archive_trial import API, RAW, ROOT, digest, fetch
from gru_archive_batch import run

TAG = 'gru-tw-history-staging-v2'
START = '2013-01-01'
END = '2026-10-22'
GROUP_SIZE = 10


def build_plan(progress):
    stations = progress['stations']
    if not progress['summary']['complete']:
        raise ValueError('Weather index is not complete')
    identities = {}
    for sid, record in sorted(stations.items()):
        if not record.get('complete'):
            raise ValueError('Incomplete weather station: ' + sid)
        identities[sid] = {'archive_sha256': record.get('archive_asset', {}).get('sha256'),
                           'years': {year: value['output_sha256'] for year, value in sorted(record['years'].items())}}
    paths = ['models/230127_GRU/230126.h5', 'models/230127_GRU/predictor.py',
             'scripts/gru_archive_trial.py', 'scripts/gru_archive_batch.py']
    extension = progress['extensions']['2012-12']
    return {'start': START, 'end': END, 'group_size': GROUP_SIZE,
            'weather': identities, 'extension_sha256': extension['asset']['sha256'],
            'extension_manifest_sha256': extension['manifest_sha256'],
            'code_sha256': {path: digest((ROOT / path).read_bytes()) for path in paths}}


def plan_hash(plan):
    return digest(json.dumps(plan, sort_keys=True, separators=(',', ':')).encode())


def choose_batch(plan, assets):
    key = plan_hash(plan)[:20]
    stations = sorted(plan['weather'])
    for offset in range(0, len(stations), plan['group_size']):
        index = offset // plan['group_size']
        prefix = f'gru-{key}-{index:03d}-'
        matches = [asset for asset in assets if asset['name'].startswith(prefix) and asset['name'].endswith('.tar.gz')]
        if len(matches) > 1:
            raise ValueError('Multiple checkpoints for batch ' + str(index))
        if matches:
            asset = matches[0]
            expected = asset['name'][len(prefix):-len('.tar.gz')]
            if (len(expected) != 64 or asset.get('state') != 'uploaded'
                    or asset.get('digest') != 'sha256:' + expected):
                raise ValueError('Unverified checkpoint for batch ' + str(index))
        if not matches:
            return index, stations[offset:offset + plan['group_size']]
    return None, []


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--tag', default=TAG)
    args = parser.parse_args()
    token = os.environ['GITHUB_TOKEN']
    session = requests.Session()
    session.headers.update({'Authorization': 'Bearer ' + token,
                            'Accept': 'application/vnd.github+json',
                            'X-GitHub-Api-Version': '2022-11-28'})
    response = session.get(API + '/releases/tags/' + args.tag, timeout=60)
    if response.status_code == 404:
        response = session.post(API + '/releases', json={'tag_name': args.tag,
            'name': 'GRU history staged batches',
            'body': 'Intermediate, resumable GRU batch outputs. These are not yet merged into official daily or station tables.',
            'make_latest': 'false'}, timeout=60)
    response.raise_for_status(); release = response.json()
    # The release endpoint may paginate assets; use the dedicated endpoint.
    assets = []; page = 1
    while True:
        response = session.get(API + f'/releases/{release["id"]}/assets', params={'per_page': 100, 'page': page}, timeout=60)
        response.raise_for_status(); values = response.json(); assets.extend(values)
        if len(values) < 100:
            break
        page += 1
    progress = json.loads(fetch(RAW + 'progress.json'))
    plan = build_plan(progress); key = plan_hash(plan)
    plan_assets = [a for a in assets if a['name'].startswith('plan-') and a['name'].endswith('.json')]
    expected_plan_name = 'plan-' + key + '.json'
    if plan_assets and (len(plan_assets) != 1 or plan_assets[0]['name'] != expected_plan_name
                        or plan_assets[0].get('digest') != 'sha256:' + key):
        raise ValueError('Existing staging release was initialized with a different or invalid plan')
    if not plan_assets:
        plan_bytes = json.dumps(plan, sort_keys=True, separators=(',', ':')).encode()
        response = session.post(f'https://uploads.github.com/repos/Raingel/rice_disease_forecast/releases/{release["id"]}/assets',
            params={'name': expected_plan_name}, data=plan_bytes,
            headers={'Content-Type': 'application/json'}, timeout=(60, 180))
        response.raise_for_status()
        plan_asset = response.json()
        if plan_asset.get('digest') != 'sha256:' + key:
            raise ValueError('Uploaded plan digest mismatch')
    index, stations = choose_batch(plan, assets)
    if index is None:
        print('All staging batches already exist for plan', key)
        if os.getenv('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as stream:
                stream.write('complete=true\n')
        return
    print('Running batch', index, 'stations', len(stations), 'plan', key, flush=True)
    with tempfile.TemporaryDirectory(prefix='gru-checkpoint-') as folder:
        folder = Path(folder)
        run(START, END, stations, folder)
        after = json.loads(fetch(RAW + 'progress.json'))
        if plan_hash(build_plan(after)) != key:
            raise ValueError('Source weather index or model code changed during batch')
        (folder / 'plan.json').write_text(json.dumps({'plan_sha256': key, 'batch': index,
            'start': START, 'end': END, 'stations': stations, 'code_sha256': plan['code_sha256'],
            'extension_sha256': plan['extension_sha256']}, indent=2) + '\n', encoding='utf-8')
        bundle = io.BytesIO()
        with tarfile.open(fileobj=bundle, mode='w:gz') as tar:
            for name in ['results.csv.gz', 'audit.json', 'plan.json']:
                tar.add(folder / name, arcname=name, recursive=False)
        raw = bundle.getvalue(); checksum = digest(raw)
        name = f'gru-{key[:20]}-{index:03d}-{checksum}.tar.gz'
        response = session.post(f'https://uploads.github.com/repos/Raingel/rice_disease_forecast/releases/{release["id"]}/assets',
            params={'name': name}, data=raw, headers={'Content-Type': 'application/gzip'}, timeout=(60, 180))
        response.raise_for_status(); asset = response.json()
        if asset['size'] != len(raw) or (asset.get('digest') and asset['digest'] != 'sha256:' + checksum):
            raise ValueError('Uploaded checkpoint checksum or size mismatch')
        print('Published batch', index, 'sha256', checksum, 'asset', asset['browser_download_url'])


if __name__ == '__main__':
    main()
