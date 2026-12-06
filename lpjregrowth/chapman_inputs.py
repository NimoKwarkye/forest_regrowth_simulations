"""Prepare the full Chapman overlap domain; never filter simulations by forest cover."""
import argparse
import csv
from contextlib import contextmanager
from decimal import Decimal
import json
import math
import sqlite3
import shutil
import time
import tempfile
from pathlib import Path
from lpjregrowth.config import read_grid, resolve_path, atomic_json, digest
from lpjregrowth.instructions import ConfigError


@contextmanager
def staging_directory(parent):
    """Keep complete products recoverable if Windows cannot publish the directory."""
    parent = Path(parent).resolve()
    stage = Path(tempfile.mkdtemp(prefix='.chapman-input-', dir=parent))
    try:
        yield stage
    finally:
        # A complete but unpublished product must never be destroyed by cleanup.
        if not (stage / 'product' / 'provenance.json').is_file():
            if stage.resolve().parent == parent and stage.name.startswith('.chapman-input-'):
                shutil.rmtree(stage, ignore_errors=True)


def publish(product, dest):
    """Prefer atomic rename; some Windows folders permit copying but deny renaming."""
    for attempt in range(5):
        try:
            product.rename(dest)
            return
        except OSError as exc:
            transient = getattr(exc, 'winerror', None) in (5, 32, 33, 267)
            if not transient or dest.exists() or not product.is_dir():
                raise
            if attempt < 4:
                time.sleep(.2 * (attempt + 1))
    # Do not expose an incomplete copy to simulation generation.
    dest.mkdir()
    marker = dest / 'INCOMPLETE'
    marker.write_text('Input publication has not completed. Do not simulate.\n')
    meta = json.loads((product / 'provenance.json').read_text())
    for name, expected_hash in meta['product_sha256'].items():
        if Path(name).name != name:
            raise ConfigError('Prepared product filenames must be basenames')
        target = dest / name
        shutil.copy2(product / name, target)
        if digest(target) != expected_hash:
            raise ConfigError(f'Copied input checksum mismatch: {target}')
    shutil.copy2(product / 'provenance.json', dest / 'provenance.json')
    marker.unlink()


def landuse_rows(rows, year, first, last, natural_until, reference_year):
    """Return dynamic/reference fractions without changing unrelated land classes.

    The pre-1900 history is shared. At/after the reference year only the reference
    product freezes; dynamic follows observed fractions and then holds the boundary.
    Fraction tokens are preserved where unchanged, including their precision.
    """
    dynamic = rows[min(last, max(first, year))].split()
    if year <= natural_until:
        dynamic[4] = str(min(Decimal(1), Decimal(dynamic[4]) + Decimal(dynamic[3])))
        dynamic[3] = '0.0'
    reference = rows[reference_year].split() if year >= reference_year else list(dynamic)
    return dynamic, reference


def read_parameters(source_raster, sites):
    try:
        import numpy as np
        import rasterio
    except ImportError as exc:
        raise ConfigError('Input preparation requires pip install -r requirements-chapman.txt') from exc
    with rasterio.open(source_raster) as raster:
        if raster.count != 4 or not raster.crs or not raster.crs.is_geographic:
            raise ConfigError('Expected a four-band geographic WGS84 Chapman raster')
        if '1984' not in raster.crs.to_wkt() and 'WGS 84' not in raster.crs.to_wkt():
            raise ConfigError('Raster CRS must be WGS84; reproject explicitly first')
        params = []
        for site, values in zip(sites, raster.sample(sites, masked=True)):
            if np.ma.getmaskarray(values).any() or not np.isfinite(values).all():
                raise ConfigError(f'Missing Chapman parameters at {site}')
            a,b,p,d = map(float, values)
            if a <= 0 or b <= 0 or p <= 0 or d < 0:
                raise ConfigError(f'Invalid Chapman parameters at {site}: {values}')
            params.append((*site,a,b,p,d))
    return params


def prepare(path, dry_run=False):
    path = Path(path).resolve()
    config = json.loads(path.read_text())
    c = config['chapman']
    dest = resolve_path(c['prepared_directory'], path.parent)
    natural_until = c.get('forest_to_natural_until', 1899)
    reference_year = c.get('landuse_reference_year', 1900)
    first, last = c['source_landuse_first_year'], c['source_landuse_last_year']
    if any(type(v) is not int for v in (natural_until, reference_year, first, last, config['first_year'], config['last_year'])):
        raise ConfigError('Preparation years must be integers')
    if not first <= reference_year <= last or natural_until >= reference_year or config['first_year'] > config['last_year']:
        raise ConfigError('Invalid forest conversion/reference years or simulation period')
    if not first <= c['reference_year'] <= last:
        raise ConfigError('Site selection reference year is outside source land-use coverage')
    if c['outside_source_years'] != 'hold_boundary':
        raise ConfigError('Explicit outside_source_years=hold_boundary required')
    if dry_run:
        return {'output_directory': str(dest), 'period': [config['first_year'], config['last_year']],
                'forest_to_natural_through': natural_until, 'reference_fixed_from': reference_year,
                'landuse_files': ['landuse_dynamic.txt', 'landuse_reference.txt']}
    # Refuse to overwrite a previously prepared scientific input product.
    if dest.exists():
        raise ConfigError(f'Preparation directory already exists: {dest}')
    source_grid = resolve_path(c['source_gridlist'], path.parent)
    source_raster = resolve_path(c['source_raster'], path.parent)
    source_lu = resolve_path(c['source_landuse'], path.parent)
    records = read_grid(source_grid)
    sites = [tuple(map(float, line.split()[:2])) for line in records]
    if len(sites) != c['expected_sites']:
        raise ConfigError(f'Expected {c["expected_sites"]} sites, got {len(sites)}')
    params = read_parameters(source_raster, sites)
    dest.parent.mkdir(parents=True, exist_ok=True)
    with staging_directory(dest.parent) as temp:
        temp = Path(temp)
        db = sqlite3.connect(temp/'landuse.sqlite')
        try:
            db.execute('CREATE TABLE lu (lon REAL,lat REAL,year INT, fractions TEXT, PRIMARY KEY(lon,lat,year))')
            wanted = set(sites)
            with source_lu.open(encoding='utf-8-sig') as f:
                header_line = next(f).rstrip('\r\n')
                header = header_line.split()
                if header != ['Lon','Lat','Year','URBAN','CROPLAND','PASTURE','FOREST','NATURAL','BARREN']:
                    raise ConfigError('Unexpected land-use header')
                batch = []
                for number,line in enumerate(f,2):
                    fields = line.split()
                    if not fields: continue
                    if len(fields) != len(header): raise ConfigError(f'Invalid land-use row {number}')
                    lon,lat = map(float,fields[:2])
                    if (lon,lat) not in wanted: continue
                    year = float(fields[2])
                    fractions = list(map(float, fields[3:]))
                    if not math.isfinite(year) or year != int(year) or not first <= year <= last:
                        raise ConfigError(f'Invalid land-use year at row {number}')
                    if any(not math.isfinite(v) or v < -1e-10 or v > 1+1e-10 for v in fractions) or abs(sum(fractions)-1) > 1e-6:
                        raise ConfigError(f'Invalid land fractions at row {number}')
                    # Keep source decimal tokens; only clamp tiny out-of-range roundoff.
                    tokens = [token if 0 <= v <= 1 else str(min(1.,max(0.,v))) for token,v in zip(fields[3:],fractions)]
                    batch.append((lon,lat,int(year),' '.join(tokens)))
                    if len(batch) >= 10000:
                        db.executemany('INSERT INTO lu VALUES (?,?,?,?)',batch);batch.clear()
                db.executemany('INSERT INTO lu VALUES (?,?,?,?)',batch)
            db.commit()
            product = temp/'product';product.mkdir()
            (product/'gridlist.txt').write_text('\n'.join(records)+'\n')
            with (product/'parameters.csv').open('w',newline='') as f:
                writer=csv.writer(f);writer.writerow(['Lon','Lat','A','b','c','d']);writer.writerows(params)
            with (product/'landuse_dynamic.txt').open('w') as out, (product/'landuse_reference.txt').open('w') as fixed, (product/'forest_reference.csv').open('w',newline='') as ref:
                out.write(header_line+'\n')
                fixed.write(header_line+'\n')
                writer=csv.writer(ref);writer.writerow(['Lon','Lat','Year','FOREST'])
                for lon,lat in sites:
                    rows=dict(db.execute('SELECT year,fractions FROM lu WHERE lon=? AND lat=? ORDER BY year',(lon,lat)))
                    if set(rows) != set(range(first,last+1)):
                        raise ConfigError(f'Incomplete source land use at {lon}, {lat}')
                    writer.writerow([lon,lat,c['reference_year'],rows[c['reference_year']].split()[3]])
                    for year in range(config['first_year'],config['last_year']+1):
                        dynamic, reference = landuse_rows(rows, year, first, last, natural_until, reference_year)
                        # Same whitespace-separated numeric schema and decimal years as input.
                        prefix = f'{lon} {lat} {year:.1f} '
                        out.write(prefix + ' '.join(dynamic) + '\n')
                        fixed.write(prefix + ' '.join(reference) + '\n')
            atomic_json(product/'provenance.json',{'sites':len(sites),'simulation_selection':'all supplied valid Chapman overlap sites; no forest threshold',
                'source_sha256':{str(p):digest(p) for p in (source_grid,source_raster,source_lu)},
                'landuse_transformation': {'forest_to_natural_through':natural_until, 'reference_fixed_from':reference_year,
                    'reference_source_year':reference_year, 'header':header, 'dynamic_after_source':'hold last supplied year'},
                'settings':c,'period':[config['first_year'],config['last_year']],
                'product_sha256':{p.name:digest(p) for p in product.iterdir() if p.is_file()}})
            try:
                publish(product, dest)
                # A successfully copied product no longer needs recovery retention.
                (product / 'provenance.json').unlink(missing_ok=True)
            except OSError as exc:
                raise ConfigError(f'Could not publish prepared inputs to {dest}; complete files retained at {product}: {exc}') from exc
        except sqlite3.IntegrityError as exc:
            raise ConfigError('Duplicate source land-use cell/year') from exc
        finally:
            db.close()
    return str(dest)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--study',type=Path,default=Path('study-chapman.json'))
    parser.add_argument('--dry-run', action='store_true')
    args=parser.parse_args()
    result=prepare(args.study, dry_run=args.dry_run)
    print(json.dumps(result, indent=2) if isinstance(result, dict) else result)
