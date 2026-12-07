"""Scientific integration tests use synthetic outputs, never claim a model run."""
from contextlib import closing
import csv
import json
import math
import sqlite3
from pathlib import Path
from test_tool import Fixture
from lpjregrowth.config import write_text
from lpjregrowth.instructions import ConfigError, Instructions
from lpjregrowth.collect import collect, validate_table
from lpjregrowth.analysis import analyze, plot
from lpjregrowth.chapman import chapman_carbon, select_sites


class ChapmanTests(Fixture):
    def setup_chapman(self):
        self.settings.update(regeneration='natural',selection=[],first_year=1904,last_year=1907,
            prepared_landuse={'dynamic':'landuse.txt'},
            scenarios=[{'id':'CF','mode':'controlled_landuse','ndep':{'reference_year':1901,'apply_from':1905}},
                       {'id':'FF','mode':'controlled_landuse'}],
            analysis={'summary_ages':[0,2],'grid_resolution_degrees':[1,1]},
            chapman={'expected_sites':2,'carbon_fraction':.5,'reference_year':1904,
                'minimum_forest_fraction':.3,'sample_size':1,'random_seed':12,
                'parameters':'parameters.csv','reference_forest':'forest.csv',
                'fixed_experiment':'CF','transient_experiment':'FF'})
        self.settings['outputs'].append(dict(variable='forest_age',role='forest_age',keyword='file_forest_age',
            file='forest_age.out',unit='kg C m-2',area_basis='forest exact-age area',
            key=['Lon','Lat','Year','Age'],year_column='Year',values=['AGC'],records_per_site_year='variable',nonnegative=True))
        write_text(self.root/'parameters.csv','Lon,Lat,A,b,c,d\n10,50,100,.1,2,0\n11,51,100,.1,2,0\n')
        write_text(self.root/'forest.csv','Lon,Lat,Year,FOREST\n10,50,1904,.4\n11,51,1904,.3\n')
        write_text(self.root/'landuse.txt','Lon Lat Year FOREST NATURAL\n10 50 1904 .4 .6\n11 51 1904 0 1\n')
        self.save_settings()

    def outputs(self,path,offset=0):
        m=self.synthetic_outputs(path)
        for i,sites in enumerate(m['rank_sites'],1):
            run=Path(m['work_dir'])/f'run{i}'
            rows=['Lon Lat Year Age Area AGC']
            for lon,lat in sites:
                for year in range(1904,1908):
                    if lon==11:
                        rows.append(f'{lon} {lat} {year} -1 0 0')
                    else:
                        age=50 if year==1904 else year-1905
                        rows.append(f'{lon} {lat} {year} {age} .4 {age*.1+offset}')
                        if year==1907: rows.append(f'{lon} {lat} {year} 0 .2 {offset}')
            write_text(run/'forest_age.out','\n'.join(rows)+'\n')
        return m

    def test_units_and_nonlinear_age_weighting(self):
        p=(100,.1,2,0)
        self.assertEqual(chapman_carbon(0,p,.5),0)
        self.assertAlmostEqual(chapman_carbon(10000,p,.5),5)
        self.assertNotAlmostEqual(.5*chapman_carbon(0,p,.5)+.5*chapman_carbon(20,p,.5),chapman_carbon(10,p,.5))

    def test_sample_threshold_strict_and_reproducible(self):
        forest={(1,1):.3,(2,2):.31,(3,3):.6}
        self.assertEqual(select_sites(forest,.3,2,9),[(2,2),(3,3)])
        with self.assertRaises(ConfigError): select_sites(forest,.3,3,9)

    def test_generated_mixed_landuse_and_ndep(self):
        self.setup_chapman()
        paths=self.study.generate()
        ins=Instructions(Path(paths[0])/'guess.ins')
        self.assertEqual(ins.scalar('run_crop'),'1')
        self.assertEqual(ins.scalar('fixed_ndep_from_year'),'1905')
        self.assertEqual(ins.resolve('mt','Forest_management')['firstmanageyear'],['1905'])
        self.assertEqual(ins.resolve('mt','Forest_management')['planting_system'],[''])
        self.assertEqual(Path(ins.params['file_lu'][0]).read_text(),(self.root/'landuse.txt').read_text())
        self.assertEqual(len((Path(paths[0])/'gridlist.txt').read_text().splitlines()),2)

    def test_collect_analyze_plot_mixed_ages_and_zero_forest(self):
        self.setup_chapman()
        for i,path in enumerate(self.prepared()):
            self.outputs(path,offset=i);collect(path)
        result=analyze(self.study)
        self.assertTrue(Path(result).is_file())
        with closing(sqlite3.connect(self.study.root/'results/chapman.sqlite')) as db:
            area,model,reference=db.execute("SELECT forest_fraction,model_grid,chapman_grid FROM cells WHERE experiment='CF' AND lon=10 AND year=1907").fetchone()
            self.assertAlmostEqual(area,.6);self.assertAlmostEqual(model,.08)
            self.assertAlmostEqual(reference,.4*chapman_carbon(2,(100,.1,2,0),.5))
            self.assertEqual(db.execute("SELECT model_grid,model_forest FROM cells WHERE lon=11 LIMIT 1").fetchone(),(0,None))
            self.assertAlmostEqual(db.execute('SELECT environment_grid FROM paired WHERE lon=10 AND year=1907').fetchone()[0],.6)
        files=plot(self.study)
        self.assertEqual(len(files),9)
        self.assertTrue(all(Path(f).stat().st_size>1000 for f in files))

    def test_failed_reset_and_duplicate_age_rejected(self):
        self.setup_chapman();path=self.prepared()[0];m=self.outputs(path)
        spec=self.settings['outputs'][-1]
        out=self.root/'bad.out'
        for rows in ('10 50 1905 1 .4 2\n','10 50 1905 0 .4 2\n10 50 1905 0 .2 1\n'):
            write_text(out,'Lon Lat Year Age Area AGC\n'+rows)
            with closing(sqlite3.connect(':memory:')) as db, self.assertRaises(ConfigError):validate_table(out,spec,m,db)

    def test_pair_with_changed_age_areas_rejected(self):
        self.setup_chapman()
        for i,path in enumerate(self.prepared()):
            m=self.outputs(path)
            if i:
                out=Path(m['work_dir'])/'run1/forest_age.out'
                out.write_text(out.read_text().replace(' .2 ', ' .1 '))
            collect(path)
        with self.assertRaisesRegex(ConfigError,'different age-area'):analyze(self.study)

    def test_additional_instructions_deduplicate_imports(self):
        write_text(self.root/'extra.ins','import "base.ins"\nfixed_ndep 1\n')
        ins=Instructions(self.root/'guess.ins',[self.root/'extra.ins'])
        self.assertEqual(len(ins.definitions['st','Forest']),1)
        self.assertEqual(ins.scalar('fixed_ndep'),'1')

    def test_zero_reported_area_has_no_analysis_weight(self):
        self.setup_chapman()
        for i,path in enumerate(self.prepared()):
            m=self.outputs(path)
            out=Path(m['work_dir'])/'run1/forest_age.out'
            # Only one treatment has this rounded-away cohort.
            if i == 0:
                with out.open('a') as f:
                    f.write('10 50 1906 0 0 20\n')
                other=Path(m['work_dir'])/'run2/forest_age.out'
                other.write_text(other.read_text().replace('-1 0 0', '0 0 20'))
            collect(path)
        analyze(self.study)
        with closing(sqlite3.connect(self.study.root/'results/chapman.sqlite')) as db:
            self.assertEqual(db.execute("SELECT model_grid,model_forest FROM cells WHERE experiment='CF' AND lon=11 LIMIT 1").fetchone(), (0,None))
            self.assertEqual(db.execute("SELECT model_grid FROM cells WHERE experiment='CF' AND lon=10 AND year=1906").fetchone()[0], .4*.1)
            self.assertEqual(db.execute("SELECT count(*) FROM age_bins WHERE experiment='CF' AND year=1906").fetchone()[0], 1)
        with (self.study.root/'results/chapman_metrics.csv').open() as f:
            rows=list(csv.DictReader(f))
        self.assertEqual(next(r for r in rows if r['experiment']=='CF' and float(r['lon'])==10)['occupied_age_years'], '4')
        self.assertTrue(plot(self.study))

    def test_negative_area_and_carbon_still_rejected(self):
        self.setup_chapman();path=self.prepared()[0];m=self.outputs(path)
        out=self.root/'bad.out'
        for area,carbon in ((-1e-12,20),(0,-1)):
            write_text(out,f'Lon Lat Year Age Area AGC\n10 50 1905 0 {area} {carbon}\n')
            with closing(sqlite3.connect(':memory:')) as db, self.assertRaisesRegex(ConfigError,'Year=1905.*Area=.*AGC='):
                validate_table(out,self.settings['outputs'][-1],m,db)
