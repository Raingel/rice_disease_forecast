"""Pure, guarded merging for GRU station-date records; no automatic writes."""
import numpy as np
import pandas as pd

KEYS = ['站號', '日期']
VALUE = 'BlastGRU-TW'


def merge_daily_latest_coordinates(existing, incoming, stations):
    """Replace a single day's GRU rows using the verified current station list.

    Legacy variants for stations in the incoming batch are replaced. Rows for
    other stations are retained. This function only handles GRU-only daily
    files: updating shared coordinates in multi-model tables would misattribute
    the coordinates used by other models.
    """
    required = set(KEYS + ['站名', 'lat', 'lon', VALUE])
    if not required.issubset(incoming.columns):
        raise ValueError('Incoming daily GRU data is incomplete')
    if not set(KEYS).issubset(existing.columns):
        raise ValueError('Existing daily data has no station/date keys')
    incoming = incoming.copy()
    existing = existing.copy()
    stations = stations.copy()
    for frame in (incoming, existing):
        if frame[KEYS].isna().any().any():
            raise ValueError('Missing station/date keys')
        frame['站號'] = frame['站號'].astype(str)
        frame['日期'] = pd.to_datetime(frame['日期'], errors='raise').dt.strftime('%Y-%m-%d')
    stations['站號'] = stations['站號'].astype(str)
    if stations['站號'].duplicated().any():
        raise ValueError('Station list contains duplicate IDs')
    if incoming.duplicated(KEYS).any() or incoming['日期'].nunique() != 1:
        raise ValueError('Incoming daily data must be unique and cover one day')
    values = pd.to_numeric(incoming[VALUE], errors='raise')
    if not np.isfinite(values).all():
        raise ValueError('Incoming GRU values must be finite')
    reference = stations.set_index('站號')
    for i, row in incoming.iterrows():
        sid = row['站號']
        if sid not in reference.index:
            raise ValueError('Station absent from current list: ' + sid)
        point = reference.loc[sid]
        if (not np.isclose(float(row['lat']), float(point['lat']), atol=1e-6, rtol=0)
                or not np.isclose(float(row['lon']), float(point['lon']), atol=1e-6, rtol=0)):
            raise ValueError('GRU input does not match latest coordinates: ' + sid)
        incoming.at[i, '站名'] = point['站名']
        incoming.at[i, 'lat'] = point['lat']
        incoming.at[i, 'lon'] = point['lon']
    unsupported = set(existing.columns) - required
    if unsupported:
        raise ValueError('Unexpected columns in GRU-only daily file: ' + ', '.join(sorted(unsupported)))
    keys = pd.MultiIndex.from_frame(incoming[KEYS])
    old_keys = pd.MultiIndex.from_frame(existing[KEYS])
    retained = existing.loc[~old_keys.isin(keys)]
    return pd.concat([retained, incoming], ignore_index=True, sort=False)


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
