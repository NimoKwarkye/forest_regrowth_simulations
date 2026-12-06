"""Prepare the full Chapman overlap domain; never filter simulations by forest cover."""
import argparse
import csv
import json
import math
import sqlite3
import tempfile
from pathlib import Path
from lpjregrowth.config import read_grid, resolve_path, atomic_json, digest
from lpjregrowth.instructions import ConfigError


def prepare(path):
    import numpy as np
    import rasterio
    path = Path(path).resolve()
    config = json.loads(path.read_text())
    c = config['chapman']
    dest = resolve_path(c['prepared_directory'], path.parent)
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
    dest.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.chapman-input-', dir=dest.parent) as temp:
        temp = Path(temp)
        db = sqlite3.connect(temp/'landuse.sqlite')
        try:
            db.execute('CREATE TABLE lu (lon REAL,lat REAL,year INT, fractions TEXT, PRIMARY KEY(lon,lat,year))')
            wanted = set(sites)
            first,last = c['source_landuse_first_year'],c['source_landuse_last_year']
            if c['outside_source_years'] != 'hold_boundary':
                raise ConfigError('Explicit outside_source_years=hold_boundary required')
            with source_lu.open() as f:
                header = next(f).split()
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
                    if year != int(year) or not first <= year <= last:
                        raise ConfigError(f'Invalid land-use year at row {number}')
                    if any(not math.isfinite(v) or v < -1e-10 or v > 1+1e-10 for v in fractions) or abs(sum(fractions)-1) > 1e-6:
                        raise ConfigError(f'Invalid land fractions at row {number}')
                    fractions = [min(1.,max(0.,v)) for v in fractions]
                    batch.append((lon,lat,int(year),' '.join(f'{v:.12g}' for v in fractions)))
                    if len(batch) >= 10000:
                        db.executemany('INSERT INTO lu VALUES (?,?,?,?)',batch);batch.clear()
                db.executemany('INSERT INTO lu VALUES (?,?,?,?)',batch)
            db.commit()
            product = temp/'product';product.mkdir()
            (product/'gridlist.txt').write_text('\n'.join(records)+'\n')
            with (product/'parameters.csv').open('w',newline='') as f:
                writer=csv.writer(f);writer.writerow(['Lon','Lat','A','b','c','d']);writer.writerows(params)
            with (product/'landuse_dynamic.txt').open('w') as out, (product/'forest_reference.csv').open('w',newline='') as ref:
                out.write(' '.join(header)+'\n')
                writer=csv.writer(ref);writer.writerow(['Lon','Lat','Year','FOREST'])
                for lon,lat in sites:
                    rows=dict(db.execute('SELECT year,fractions FROM lu WHERE lon=? AND lat=? ORDER BY year',(lon,lat)))
                    if set(rows) != set(range(first,last+1)):
                        raise ConfigError(f'Incomplete source land use at {lon}, {lat}')
                    writer.writerow([lon,lat,c['reference_year'],rows[c['reference_year']].split()[3]])
                    for year in range(config['first_year'],config['last_year']+1):
                        out.write(f'{lon:g} {lat:g} {year} {rows[min(last,max(first,year))]}\n')
            atomic_json(product/'provenance.json',{'sites':len(sites),'simulation_selection':'all supplied valid Chapman overlap sites; no forest threshold',
                'source_sha256':{str(p):digest(p) for p in (source_grid,source_raster,source_lu)},
                'settings':c,'period':[config['first_year'],config['last_year']],
                'product_sha256':{p.name:digest(p) for p in product.iterdir() if p.is_file()}})
            product.rename(dest)
        finally:
            db.close()
    return str(dest)


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--study',type=Path,default=Path('study-chapman.json'))
    args=parser.parse_args()
    print(prepare(args.study))
