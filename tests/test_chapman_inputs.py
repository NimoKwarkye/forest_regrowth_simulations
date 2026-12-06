"""Tests for source-compatible reference and transient land-use products."""
import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from lpjregrowth.chapman_inputs import prepare, landuse_rows
from lpjregrowth.cli import main
from lpjregrowth.instructions import ConfigError, Instructions
import test_chapman
from test_tool import Fixture


class InputTests(unittest.TestCase):
    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        (self.root/'grid.txt').write_text('10.25 50.25 original_site\n')
        (self.root/'params.tif').write_bytes(b'mocked raster')
        self.header='Lon Lat Year URBAN CROPLAND PASTURE FOREST NATURAL BARREN\t'
        self.fractions={1899:'.1 .1 .1 .4 .2 .1',1900:'.1 .1 .1 .5 .1 .1',1901:'.1 .1 .1 .3 .3 .1'}
        self.source='\n'.join([self.header]+[f'10.25 50.25 {y}.0 {v}' for y,v in self.fractions.items()])+'\n'
        (self.root/'source.txt').write_text(self.source)
        self.config={'first_year':1899,'last_year':1903,'chapman':{
            'source_gridlist':'grid.txt','source_raster':'params.tif','source_landuse':'source.txt',
            'prepared_directory':'prepared','expected_sites':1,'source_landuse_first_year':1899,
            'source_landuse_last_year':1901,'outside_source_years':'hold_boundary',
            'reference_year':1900,'forest_to_natural_until':1899,'landuse_reference_year':1900}}
        self.path=self.root/'study.json';self.save()
        mocked=patch('lpjregrowth.chapman_inputs.read_parameters',return_value=[(10.25,50.25,100,.1,2,0)])
        mocked.start();self.addCleanup(mocked.stop)

    def save(self):self.path.write_text(json.dumps(self.config))

    def test_reference_dynamic_boundary_format_and_conservation(self):
        dest=Path(prepare(self.path))
        products={}
        for name in ('dynamic','reference'):
            lines=(dest/f'landuse_{name}.txt').read_text().splitlines()
            self.assertEqual(lines[0],self.header)
            rows={int(float(line.split()[2])):line.split() for line in lines[1:]}
            self.assertEqual(set(rows),set(range(1899,1904)))
            self.assertTrue(all(len(r)==9 and r[2].endswith('.0') for r in rows.values()))
            self.assertEqual(rows[1899][6],'0.0')
            self.assertEqual(float(rows[1899][7]),.6)
            for row in rows.values():
                self.assertAlmostEqual(sum(map(float,row[3:])),1.)
                self.assertEqual(row[3:6]+row[8:],['.1','.1','.1','.1'])
            products[name]=rows
        for year in range(1900,1904):self.assertEqual(products['reference'][year][3:],self.fractions[1900].split())
        self.assertEqual(products['dynamic'][1900][3:],self.fractions[1900].split())
        for year in range(1901,1904):self.assertEqual(products['dynamic'][year][3:],self.fractions[1901].split())
        self.assertEqual((self.root/'source.txt').read_text(),self.source)
        self.assertEqual((dest/'gridlist.txt').read_text(),'10.25 50.25 original_site\n')
        with self.assertRaisesRegex(ConfigError,'already exists'):prepare(self.path)

    def test_duplicate_and_missing_years_fail_without_publishing(self):
        source=self.root/'source.txt'
        source.write_text(self.source+self.source.splitlines()[1]+'\n')
        with self.assertRaisesRegex(ConfigError,'Duplicate'):prepare(self.path)
        self.assertFalse((self.root/'prepared').exists())
        source.write_text('\n'.join(self.source.splitlines()[:-1])+'\n')
        with self.assertRaisesRegex(ConfigError,'Incomplete'):prepare(self.path)
        self.assertFalse((self.root/'prepared').exists())

    def test_cli_without_cluster_configuration_and_dry_run(self):
        # No ins_directory, cluster config, executable or generated grid is required.
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(main(['prepare-inputs','--study',str(self.path),'--dry-run']),0)
            self.assertFalse((self.root/'prepared').exists())
            self.assertEqual(main(['prepare-inputs','--study',str(self.path)]),0)
        self.assertTrue((self.root/'prepared/landuse_reference.txt').is_file())

    def test_invalid_fraction_and_year(self):
        for replacement in ('.1 .1 .1 nan .2 .1','.1 .1 .1 .9 .2 .1'):
            (self.root/'source.txt').write_text(self.source.replace(self.fractions[1899],replacement))
            with self.assertRaisesRegex(ConfigError,'Invalid land fractions'):prepare(self.path)
        self.config['chapman']['forest_to_natural_until']=1900;self.save()
        with self.assertRaisesRegex(ConfigError,'Invalid forest'):prepare(self.path)

    def test_publish_failure_preserves_complete_products(self):
        with patch('lpjregrowth.chapman_inputs.publish', side_effect=OSError('locked')):
            with self.assertRaisesRegex(ConfigError, 'complete files retained'):prepare(self.path)
        self.assertFalse((self.root/'prepared').exists())
        stages=list(self.root.glob('.chapman-input-*/product'))
        self.assertEqual(len(stages),1)
        for name in ('landuse_dynamic.txt','landuse_reference.txt','gridlist.txt','forest_reference.csv','provenance.json'):
            self.assertTrue((stages[0]/name).is_file())

    def test_windows_rename_failure_uses_verified_copy(self):
        error=PermissionError('directory rename denied');error.winerror=5
        with patch.object(Path, 'rename', side_effect=error), patch('lpjregrowth.chapman_inputs.time.sleep'):
            dest=Path(prepare(self.path))
        self.assertTrue((dest/'landuse_reference.txt').is_file())
        self.assertTrue((dest/'provenance.json').is_file())
        self.assertFalse((dest/'INCOMPLETE').exists())
        self.assertEqual(list(self.root.glob('.chapman-input-*')),[])

    def test_high_precision_tokens_and_roundoff(self):
        rows={1899:'0.0 0.0 0.0 0.12345678901234567 0.87654321098765433 0.0',1900:'0.0 0.0 0.0 0.12345678901234567 0.87654321098765433 0.0'}
        dynamic,reference=landuse_rows(rows,1899,1899,1900,1899,1900)
        self.assertEqual(float(dynamic[4]),1.)
        self.assertEqual(dynamic,reference)
        dynamic,reference=landuse_rows(rows,1901,1899,1900,1899,1900)
        self.assertEqual(reference[3],'0.12345678901234567')
        self.assertEqual(dynamic,reference)


class ProductSelectionTests(Fixture):
    setup_chapman = test_chapman.ChapmanTests.setup_chapman
    def test_choose_reference_for_both_environmental_scenarios(self):
        self.setup_chapman()
        reference='Lon Lat Year FOREST NATURAL\n10 50 1904 .6 .4\n11 51 1904 0 1\n'
        (self.root/'reference.txt').write_text(reference)
        self.settings['prepared_landuse']['reference']='reference.txt'
        for scenario in self.settings['scenarios']:scenario['landuse_product']='reference'
        self.save_settings()
        for folder in self.study.generate():
            ins=Instructions(Path(folder)/'guess.ins')
            self.assertEqual(Path(ins.params['file_lu'][0]).read_text(),reference)

    def test_forcing_pair_rejects_different_landuse_products(self):
        self.setup_chapman()
        self.settings['scenarios'][0]['landuse_product']='reference'
        self.save_settings()
        with self.assertRaisesRegex(ConfigError,'same land-use product'):self.study.validate()
