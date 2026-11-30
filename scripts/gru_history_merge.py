"""Pure, guarded merging for GRU station-date records; no automatic writes."""
import numpy as np
import pandas as pd

KEYS = ['站號', '日期']
VALUE = 'BlastGRU-TW'


def merge_gru(existing, incoming):
    existing, incoming = existing.copy(), incoming.copy()
    for label, frame in [('existing', existing), ('incoming', incoming)]:
        if not set(KEYS).issubset(frame.columns):
            raise ValueError(label + ' has no station/date keys')
        if frame[KEYS].isna().any().any():
            raise ValueError(label + ' has missing keys')
        frame['站號'] = frame['站號'].astype(str)
        frame['日期'] = pd.to_datetime(frame['日期'], errors='raise').dt.strftime('%Y-%m-%d')
        if frame.duplicated(KEYS).any():
            raise ValueError(label + ' contains duplicate station-date keys')
    if VALUE not in incoming or incoming[VALUE].isna().any():
        raise ValueError('incoming GRU values are missing')
    if not np.isfinite(pd.to_numeric(incoming[VALUE], errors='raise')).all():
        raise ValueError('incoming GRU values must be finite')
    current = existing.set_index(KEYS)
    replacement = incoming.set_index(KEYS)
    shared = current.index.intersection(replacement.index)
    for coord in ['lat', 'lon']:
        if coord in current and coord in replacement:
            left = pd.to_numeric(current.loc[shared, coord], errors='coerce')
            right = pd.to_numeric(replacement.loc[shared, coord], errors='coerce')
            if (left.notna() & right.notna() & (left - right).abs().gt(1e-6)).any():
                raise ValueError('Conflicting station coordinates: ' + coord)
    if VALUE not in current:
        current[VALUE] = np.nan
    current.loc[shared, VALUE] = replacement.loc[shared, VALUE]
    new = replacement.loc[~replacement.index.isin(current.index)]
    if '站名' in new and new['站名'].astype(str).str.lower().eq('trial').any():
        raise ValueError('Station names must be resolved before publishing')
    status = VALUE + '_history_status'
    if status in current:
        current.loc[shared, status] = 'ok'
        new = new.copy()
        new[status] = 'ok'
    return pd.concat([current, new], sort=False).reset_index()
