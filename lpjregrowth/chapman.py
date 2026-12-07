"""Age-resolved Chapman comparisons, kept separate from fixed-age parameter responses."""
import csv
import hashlib
import json
import math
import random
import sqlite3
import tempfile
from contextlib import closing
from pathlib import Path
from .instructions import ConfigError
from .config import atomic_json, resolve_path, digest
from .collect import read_table, verify_archive
from .workflow import Store


def chapman_carbon(age, parameters, carbon_fraction):
    """A,b,c,d dry AGB Mg/ha -> kg C/m2, evaluated BEFORE spatial averaging."""
    a,b,c,d = parameters
    if age < 0 or not 0 < carbon_fraction <= 1:
        raise ConfigError('Invalid Chapman age or carbon fraction')
    return (a * (-math.expm1(-b * age)) ** c + d) * 0.1 * carbon_fraction


def validate_design(study):
    c = study.config['chapman']
    for value in study.config.get('prepared_landuse', {}).values():
        if (resolve_path(value, study.path.parent).parent / 'INCOMPLETE').exists():
            raise ConfigError('Prepared inputs are incomplete; finish preparation before simulation')
    if len(study.records) != c['expected_sites']:
        raise ConfigError('Chapman experiment must simulate the entire configured overlap grid')
    if not 0 < c['carbon_fraction'] <= 1 or not 0 <= c['minimum_forest_fraction'] < 1:
        raise ConfigError('Invalid Chapman carbon/forest fraction')
    if type(c['sample_size']) is not int or c['sample_size'] < 1:
        raise ConfigError('Invalid detailed-site sample size')
    if c['reference_year'] != study.cut_year - 1:
        raise ConfigError('Detailed-site selection must use the year before the common clearcut')
    if not study.config['analysis'].get('grid_resolution_degrees') and not study.config['analysis'].get('cell_areas'):
        raise ConfigError('Chapman whole-domain analysis requires cell area weights')
    if max(study.config['analysis']['summary_ages']) > study.last_year-study.cut_year:
        raise ConfigError('Simulation does not reach all requested summary ages')
    if len({exp['scenario'].get('landuse_product', 'dynamic') for exp in study.experiments}) > 1:
        raise ConfigError('The fixed/transient forcing pair must use the same land-use product')
    for exp in study.experiments:
        if exp['scenario']['mode'] != 'controlled_landuse' or 'sites' in exp['scenario']:
            raise ConfigError('Chapman scenarios require controlled_landuse and the full simulation grid')
    if not study.config.get('prepared_landuse',{}).get('dynamic'):
        raise ConfigError('Chapman experiment requires prepared dynamic land use')
    outputs = [s for s in study.outputs if s.get('role') == 'forest_age']
    if len(outputs) != 1 or outputs[0]['key'] != ['Lon','Lat','Year','Age'] or outputs[0]['values'] != ['AGC']:
        raise ConfigError('Chapman comparison requires one exact-age forest output')
    if study.config['biomass']['kind'] != 'carbon':
        raise ConfigError('Chapman comparisons use carbon units')


def validate_age_table(path, spec, manifest, db):
    """Variable age rows per cell-year, including one explicit zero-forest sentinel."""
    db.execute('DROP TABLE IF EXISTS age_check')
    db.execute('CREATE TABLE age_check(lon REAL,lat REAL,year INT,age INT,area REAL,PRIMARY KEY(lon,lat,year,age))')
    sites = {tuple(s) for s in manifest['sites']}
    first,last,cut = (manifest[k] for k in ('first_year','last_year','cut_year'))
    count = 0
    zero_area_rows = 0
    for header,row,_ in read_table(path):
        if set(['Lon','Lat','Year','Age','Area','AGC']) - set(header):
            raise ConfigError('Missing exact-age output columns')
        site=(row['Lon'],row['Lat']);year=row['Year'];age=row['Age'];area=row['Area'];carbon=row['AGC']
        if site not in sites or year != int(year) or not first <= year <= last or age != int(age):
            raise ConfigError('Invalid site/year/age in forest-age output')
        if age == -1:
            if area != 0 or carbon != 0: raise ConfigError('Invalid zero-forest sentinel')
        elif age < 0 or area < 0 or area > 1+1e-9 or carbon < -1e-8:
            raise ConfigError(f'{path}: Invalid forest age, area or carbon at {site}, Year={year:g}, Age={age:g}, Area={area:g}, AGC={carbon:g}')
        elif year >= cut and age > year-cut:
            raise ConfigError(f'Forest age exceeds time since common reset at {site}, {year}; check clearcut and land-cover transfers')
        if age >= 0 and area == 0:
            zero_area_rows += 1
        try:
            db.execute('INSERT INTO age_check VALUES (?,?,?,?,?)',(*site,int(year),int(age),area))
        except sqlite3.IntegrityError as exc:
            raise ConfigError('Duplicate forest age row') from exc
        count += 1
    covered=0
    for lon,lat,year,n,minimum,total in db.execute('SELECT lon,lat,year,count(*),min(age),sum(area) FROM age_check GROUP BY lon,lat,year'):
        if total > 1+1e-8 or (minimum == -1 and n != 1):
            raise ConfigError('Forest areas exceed gridcell area or zero sentinel coexists with forest')
        covered += 1
    if covered != len(sites)*(last-first+1):
        raise ConfigError('Incomplete forest-age site/year coverage')
    db.commit()
    return {'variable':spec['variable'],'rows':count,'coverage':'complete','role':'forest_age',
            'zero_area_rows':zero_area_rows,
            'zero_area_policy':'Retain coverage; zero weight and excluded from occupied-age statistics and plots.',
            'common_reset':'All surviving FOREST area has age zero in cut year; no post-cut age exceeds elapsed years'}


def load_reference(study):
    c=study.config['chapman'];parameters={};forest={}
    with resolve_path(c['parameters'],study.path.parent).open(encoding='utf-8-sig') as f:
        for row in csv.DictReader(f):
            site=(float(row['Lon']),float(row['Lat']));values=tuple(float(row[k]) for k in ('A','b','c','d'))
            if site in parameters or any(not math.isfinite(x) for x in values) or min(values[:3]) <= 0 or values[3]<0:
                raise ConfigError('Invalid or duplicate Chapman parameters')
            parameters[site]=values
    with resolve_path(c['reference_forest'],study.path.parent).open(encoding='utf-8-sig') as f:
        for row in csv.DictReader(f):
            site=(float(row['Lon']),float(row['Lat']));value=float(row['FOREST'])
            if site in forest or not 0<=value<=1 or int(row['Year'])!=c['reference_year']:
                raise ConfigError('Invalid reference forest fractions')
            forest[site]=value
    expected={tuple(map(float,r.split()[:2])) for r in study.records}
    if set(parameters)!=expected or set(forest)!=expected:
        raise ConfigError('Reference data and simulation sites differ')
    return parameters,forest


def select_sites(forest, threshold, size, seed):
    eligible=sorted(site for site,fraction in forest.items() if fraction>threshold)
    if len(eligible)<size: raise ConfigError('Too few forest-rich sites for the requested sample')
    return sorted(random.Random(seed).sample(eligible,size))


def signature(study):
    payload={'chapman':study.config['chapman'],'experiments':study.experiments,'analysis':study.config['analysis'],
             'sites':study.records,'period':[study.first_year,study.cut_year,study.last_year]}
    payload['inputs']={key:digest(resolve_path(study.config['chapman'][key],study.path.parent)) for key in ('parameters','reference_forest')}
    return hashlib.sha256(json.dumps(payload,sort_keys=True).encode()).hexdigest()


def export_query(db,path,query,args=()):
    cursor=db.execute(query,args)
    with Path(path).open('w',newline='') as f:
        writer=csv.writer(f);writer.writerow([col[0] for col in cursor.description]);writer.writerows(cursor)


def analyze(study, ids=None):
    study.validate()
    c=study.config['chapman']; selected={e['id'] for e in study.selected(ids)}
    if selected != {c['fixed_experiment'],c['transient_experiment']}:
        raise ConfigError('Analyze the complete fixed/transient pair together')
    parameters,forest=load_reference(study)
    samples=select_sites(forest,c['minimum_forest_fraction'],c['sample_size'],c['random_seed'])
    chosen={r['experiment']:r for r in Store(study.root).rows() if r['status']=='complete' and r['experiment'] in selected}
    if selected-chosen.keys(): raise ConfigError(f'Missing validated experiments: {selected-chosen.keys()}')
    dest=study.root/'results';dest.mkdir(parents=True,exist_ok=True)
    (dest/'chapman-analysis.json').unlink(missing_ok=True)
    provenance=[]
    with tempfile.TemporaryDirectory(prefix='.chapman-',dir=dest) as tmp:
        pending=Path(tmp)
        with closing(sqlite3.connect(pending/'chapman.sqlite')) as db:
            db.create_function('sqrt', 1, math.sqrt)
            db.execute('CREATE TABLE ages(experiment TEXT,lon REAL,lat REAL,year INT,age INT,area REAL,model REAL,chapman REAL,PRIMARY KEY(experiment,lon,lat,year,age))')
            for exp in study.selected(ids):
                m=json.loads(Path(chosen[exp['id']]['manifest']).read_text())
                from .scenarios import child
                expected=child(study,exp)
                if (m['experiment']!=expected.experiments[0] or m['outputs']!=study.outputs or
                    m['sites']!=[list(map(float,r.split()[:2])) for r in study.records] or
                    (m['first_year'],m['cut_year'],m['last_year'])!=(study.first_year,study.cut_year,study.last_year) or
                    m['study'].get('chapman')!=c):
                    raise ConfigError('Experiment configuration differs from archived simulation')
                if m.get('chapman_reference_hashes') != {key:digest(resolve_path(c[key],study.path.parent)) for key in ('parameters','reference_forest')}:
                    raise ConfigError('Chapman reference data changed since execution')
                archive=Path(m['archive_dir']);verify_archive(archive)
                spec=next(s for s in m['outputs'] if s.get('role')=='forest_age')
                path=archive/(spec['file']+'.gz')
                validate_age_table(path,spec,m,db)
                batch=[]
                for _,row,_ in read_table(path):
                    site=(row['Lon'],row['Lat']);age=int(row['Age'])
                    reference=chapman_carbon(age,parameters[site],c['carbon_fraction']) if age>=0 else 0.
                    batch.append((exp['id'],*site,int(row['Year']),age,row['Area'],row['AGC'],reference))
                    if len(batch)>=10000:
                        db.executemany('INSERT INTO ages VALUES (?,?,?,?,?,?,?,?)',batch);batch.clear()
                db.executemany('INSERT INTO ages VALUES (?,?,?,?,?,?,?,?)',batch);db.commit()
                provenance.append({'experiment':exp['id'],'execution':m['execution_id'],'archive':str(archive)})
            db.execute('DROP TABLE IF EXISTS age_check')
            db.execute('CREATE TABLE cells AS SELECT experiment,lon,lat,year,sum(area) AS forest_fraction, sum(area*model) AS model_grid, sum(area*chapman) AS chapman_grid, sum(area*model)/nullif(sum(area),0) AS model_forest, sum(area*chapman)/nullif(sum(area),0) AS chapman_forest FROM ages GROUP BY experiment,lon,lat,year')
            db.execute('CREATE UNIQUE INDEX cells_key ON cells(experiment,lon,lat,year)')
            cf,ff=c['fixed_experiment'],c['transient_experiment']
            # Attribution requires matching area-by-age histories; fail on mismatched cohorts.
            mismatch=db.execute('SELECT count(*) FROM ages a LEFT JOIN ages b ON b.experiment=? AND a.lon=b.lon AND a.lat=b.lat AND a.year=b.year AND a.age=b.age WHERE a.experiment=? AND a.area>0 AND (b.age IS NULL OR b.area<=0 OR abs(a.area-b.area)>1e-8)',(cf,ff)).fetchone()[0]
            mismatch+=db.execute('SELECT count(*) FROM ages a LEFT JOIN ages b ON b.experiment=? AND a.lon=b.lon AND a.lat=b.lat AND a.year=b.year AND a.age=b.age WHERE a.experiment=? AND a.area>0 AND (b.age IS NULL OR b.area<=0)',(ff,cf)).fetchone()[0]
            if mismatch: raise ConfigError('Fixed/transient runs have different age-area histories; cannot attribute their difference solely to environmental forcing')
            db.execute('CREATE TABLE paired AS SELECT a.lon,a.lat,a.year,a.model_grid-b.model_grid AS environment_grid,a.model_forest-b.model_forest AS environment_forest FROM cells a JOIN cells b USING(lon,lat,year) WHERE a.experiment=? AND b.experiment=?',(ff,cf))
            export_query(db,pending/'chapman_cell_year.csv','SELECT *,model_grid-chapman_grid AS bias_grid,model_forest-chapman_forest AS bias_forest FROM cells ORDER BY experiment,lon,lat,year')
            export_query(db,pending/'environment_cell_year.csv','SELECT * FROM paired ORDER BY lon,lat,year')
            # Metrics describe actual age-year samples, not a fitted timeless growth curve.
            export_query(db,pending/'chapman_metrics.csv','SELECT experiment,lon,lat,count(*) AS occupied_age_years,sum(area*(model-chapman))/sum(area) AS mean_bias,sqrt(sum(area*(model-chapman)*(model-chapman))/sum(area)) AS rmse FROM ages WHERE year>=? AND age>=0 AND area>0 GROUP BY experiment,lon,lat',(study.cut_year,))
            from .scenario_analysis import area_weights
            weights=area_weights(study)
            if set(weights)!=set(parameters): raise ConfigError('Whole-domain summaries require cell area weights')
            db.execute('CREATE TABLE weights(lon REAL,lat REAL,cell_area REAL,PRIMARY KEY(lon,lat))')
            db.executemany('INSERT INTO weights VALUES (?,?,?)', [(*site,value) for site,value in weights.items()])
            db.execute('CREATE TABLE age_bins AS SELECT experiment,year,cast(age/20 AS INT)*20 AS age_bin,sum(area*cell_area) AS forest_area_m2,sum(area*cell_area*model)/sum(area*cell_area) AS model_forest,sum(area*cell_area*chapman)/sum(area*cell_area) AS chapman_forest FROM ages JOIN weights USING(lon,lat) WHERE age>=0 AND area>0 AND year>=? GROUP BY experiment,year,age_bin',(study.cut_year,))
            export_query(db,pending/'chapman_age_year_bins.csv','SELECT * FROM age_bins ORDER BY experiment,year,age_bin')
            export_query(db,pending/'chapman_domain_metrics.csv','SELECT experiment,year,sum(cell_area*(model_grid-chapman_grid))/sum(cell_area) AS mean_bias_grid,sqrt(sum(cell_area*(model_grid-chapman_grid)*(model_grid-chapman_grid))/sum(cell_area)) AS rmse_grid FROM cells JOIN weights USING(lon,lat) WHERE year>=? GROUP BY experiment,year',(study.cut_year,))
            db.commit()
        with (pending/'selected_sites.csv').open('w',newline='') as f:
            writer=csv.writer(f);writer.writerow(['Lon','Lat','ReferenceYear','FOREST'])
            writer.writerows((*site,c['reference_year'],forest[site]) for site in samples)
        for file in pending.iterdir(): file.replace(dest/file.name)
    atomic_json(dest/'chapman-analysis.json',{'signature':signature(study),'provenance':provenance,'selected_sites':samples,
        'unit':'kg C m-2','domain_sites':len(parameters),'forest_threshold_scope':'ten detailed sites only',
        'age_definition':'completed years since patch reset; age zero is end of reset year',
        'model_definition':study.config['biomass']['definition'],
        'limitations':['Chapman curves have no calendar-year forcing dimension or supplied fit uncertainty.',
          'Net land-cover fractions omit hidden gross turnover.',
          '2041 extends beyond observations: dynamic land use holds 2020; reference land use holds 1900; FF weather recycles after 2023, CO2 holds 2022 and N deposition holds 2020.',
          'Age 0 model output may include growth during the reset year; it is not an instantaneous bare-ground measurement.',
          'Zero reported forest-area rows are retained with zero weight and excluded from occupied-age statistics and plots; output rounding may hide tiny positive areas.',
          'Forest-density values are undefined without FOREST area; gridcell forest contribution is zero.',
          'Nonforest crops use the supplied crop_n_hilda_plus profile with latitude-appropriate default rainfed crop fractions; crop-specific area histories are unavailable.',
          'FOREST excludes woody biomass in NATURAL or other land-cover classes; it is not total ecosystem biomass.']})
    return str(dest/'chapman-analysis.json')


def plot(study):
    import numpy as np
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt
    from .plotstyle import plot_continental_boundaries
    dest=study.root/'results';metadata=json.loads((dest/'chapman-analysis.json').read_text())
    if metadata['signature']!=signature(study): raise ConfigError('Configuration/reference data changed; rerun analyze')
    out=dest/'chapman_plots';out.mkdir(exist_ok=True)
    c=study.config['chapman'];parameters,_=load_reference(study)
    palette=plt.get_cmap(study.config['analysis'].get('plot_colormap','jet'))
    saved=[]
    def save(fig,name):
        path=out/(name+'.png');fig.savefig(path,dpi=160,bbox_inches='tight');plt.close(fig);saved.append(str(path))
    with closing(sqlite3.connect(dest/'chapman.sqlite')) as db:
        for lon,lat in metadata['selected_sites']:
            fig,ax=plt.subplots(figsize=(8,5))
            ages=np.arange(max(study.config['analysis']['summary_ages'])+1)
            ax.plot(ages,[chapman_carbon(int(a),parameters[lon,lat],c['carbon_fraction']) for a in ages],color='black',ls='--',label='Chapman (no calendar-year forcing)')
            for exp,color in [(c['fixed_experiment'],palette(0.)),(c['transient_experiment'],palette(1.))]:
                rows=db.execute('SELECT age,model FROM ages WHERE experiment=? AND lon=? AND lat=? AND year-age=? AND age>=0 AND area>0 ORDER BY age',(exp,lon,lat,study.cut_year)).fetchall()
                if rows: ax.plot(*zip(*rows),color=color,label=f'{exp}: {study.cut_year} reset cohort')
                data=db.execute('SELECT year,age,model,chapman FROM ages WHERE experiment=? AND lon=? AND lat=? AND year>=? AND age>=0 AND area>0 ORDER BY year,age',(exp,lon,lat,study.cut_year)).fetchall()
                heat=np.full((141,study.last_year-study.cut_year+1),np.nan)
                diff=heat.copy()
                for year,age,model,reference in data:
                    if 0<=age<=140:
                        heat[age,year-study.cut_year]=model;diff[age,year-study.cut_year]=model-reference
                hf,hax=plt.subplots(1,2,figsize=(12,4),sharey=True)
                extent=(study.cut_year-.5,study.last_year+.5,-.5,140.5)
                im=hax[0].imshow(heat,origin='lower',aspect='auto',extent=extent,cmap=palette,vmin=0)
                finite=diff[np.isfinite(diff)];limit=max(float(np.max(np.abs(finite))) if finite.size else 0,1e-9)
                dm=hax[1].imshow(diff,origin='lower',aspect='auto',extent=extent,cmap='RdBu_r',vmin=-limit,vmax=limit)
                hax[0].set(title=f'{exp} live forest carbon',ylabel='Completed patch age (years)');hax[1].set_title('LPJ-GUESS minus Chapman')
                for a in hax: a.set_xlabel('Calendar year');a.set_yticks(range(0,141,20))
                hf.colorbar(im,ax=hax[0],label='kg C m-2 forest');hf.colorbar(dm,ax=hax[1],label='kg C m-2 forest')
                hf.suptitle(f'{lon:g}, {lat:g}; blank = no forest of this age')
                save(hf,f'age_year_{exp}_{lon}_{lat}')
            ax.set(xlabel=f'Completed age of {study.cut_year} reset cohort (years)',ylabel='kg C m-2 forest',title=f'{lon:g}, {lat:g}; calendar year = {study.cut_year} + age',xlim=(0,140))
            ax.set_xticks(range(0,141,20));ax.legend(fontsize=8);save(fig,f'cohort_{lon}_{lat}')
        # Keep calendar year explicit when summarizing different cohorts into 20-year age bands.
        for exp in (c['fixed_experiment'],c['transient_experiment']):
            data=db.execute('SELECT year,age_bin,model_forest,chapman_forest FROM age_bins WHERE experiment=? ORDER BY year,age_bin',(exp,)).fetchall()
            heat=np.full((8,study.last_year-study.cut_year+1),np.nan)
            diff=heat.copy()
            for year,age_bin,model,reference in data:
                if 0<=age_bin<=140:
                    heat[age_bin//20,year-study.cut_year]=model
                    diff[age_bin//20,year-study.cut_year]=model-reference
            fig,axes=plt.subplots(1,2,figsize=(12,4),sharey=True)
            extent=(study.cut_year-.5,study.last_year+.5,-.5,7.5)
            for ax,values,title in zip(axes,(heat,diff),('LPJ-GUESS','LPJ-GUESS minus Chapman')):
                finite=values[np.isfinite(values)];limit=max(float(np.max(np.abs(finite))) if finite.size else 0,1e-9)
                im=ax.imshow(values,origin='lower',aspect='auto',extent=extent,cmap=palette if title=='LPJ-GUESS' else 'RdBu_r',vmin=0 if title=='LPJ-GUESS' else -limit,vmax=limit)
                ax.set(title=title,xlabel='Calendar year',yticks=range(8),yticklabels=['0-19','20-39','40-59','60-79','80-99','100-119','120-139','140'])
                fig.colorbar(im,ax=ax,label='kg C m-2 forest')
            axes[0].set_ylabel('Completed forest age band (years)')
            fig.suptitle(f'{exp}: whole-domain forest-area-weighted age bands; blank = no area')
            save(fig,f'domain_age_year_{exp}')
        for age in study.config['analysis']['summary_ages']:
            year=study.cut_year+age
            # Whole map includes all simulated cells, including zero-forest cells.
            datasets={exp:np.array(db.execute('SELECT lon,lat,model_grid,chapman_grid FROM cells WHERE experiment=? AND year=? ORDER BY lon,lat',(exp,year)).fetchall()) for exp in (c['fixed_experiment'],c['transient_experiment'])}
            vmax=max(max(float(np.max(rows[:,2:4])) for rows in datasets.values()),1e-9)
            limit=max(max(float(np.max(np.abs(rows[:,2]-rows[:,3]))) for rows in datasets.values()),1e-9)
            fig,axes=plt.subplots(2,3,figsize=(15,7),sharex=True,sharey=True)
            for i,(exp,rows) in enumerate(datasets.items()):
                for j,(values,title) in enumerate([(rows[:,2],f'{exp}: LPJ-GUESS'),(rows[:,3],'Chapman at actual forest ages'),(rows[:,2]-rows[:,3],'LPJ-GUESS minus Chapman')]):
                    ax=axes[i,j];plot_continental_boundaries(ax)
                    im=ax.scatter(rows[:,0],rows[:,1],c=values,s=3,marker='s',cmap='RdBu_r' if j==2 else palette,vmin=-limit if j==2 else 0,vmax=limit if j==2 else vmax)
                    ax.set(title=title,xlim=(-180,180),ylim=(-90,90),xlabel='Longitude',ylabel='Latitude');fig.colorbar(im,ax=ax,shrink=.65)
            fig.suptitle(f'{year}: forest carbon per gridcell area [kg C m-2]; {age} years since common cut\nAll {len(parameters):,} sites; later forest cohorts retain their actual ages')
            save(fig,f'map_{year}')
            rows=np.array(db.execute('SELECT lon,lat,environment_grid FROM paired WHERE year=?',(year,)).fetchall())
            fig,ax=plt.subplots(figsize=(10,4));plot_continental_boundaries(ax);limit=max(float(np.max(np.abs(rows[:,2]))),1e-9)
            im=ax.scatter(rows[:,0],rows[:,1],c=rows[:,2],s=4,marker='s',cmap='RdBu_r',vmin=-limit,vmax=limit)
            ax.set(title=f'{year}: FF minus CF (environmental forcing contrast)',xlim=(-180,180),ylim=(-90,90),xlabel='Longitude',ylabel='Latitude')
            fig.colorbar(im,ax=ax,label='kg C m-2 gridcell');save(fig,f'environment_{year}')
    return saved
