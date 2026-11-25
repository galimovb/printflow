import json
import unittest
from types import SimpleNamespace

from printflow.wb_studio.infrastructure.template_library import TemplateLibrary,TemplateShot


class ImportedTemplateTests(unittest.IsolatedAsyncioTestCase):
    def storage(self, legacy=False, bad_side=False):
        entries=[]
        for number,side in [(1,'front'),(2,'front'),(3,'front'),(4,'back')]:
            for color in ['white','black']:
                entries.append({'source_id':str(number),'side':'back' if bad_side and number==1 and color=='black' else side,'color':color,'key':f'imports_20261117/series_{number}/{color}/pose.png'})
        class Storage:
            client=SimpleNamespace(list_objects_v2=lambda **kw:{'CommonPrefixes':[{'Prefix':'imports_20261117/'}]})
            async def exists(self,bucket,key):return legacy or key.endswith('manifest.json')
            async def get(self,bucket,key):
                if key.endswith('manifest.json'):return json.dumps({'templates':entries}).encode()
                return key.encode()
        return Storage()

    async def test_legacy_bank_is_unchanged(self):
        library=TemplateLibrary(self.storage(legacy=True),{'female':'women','male':'men'})
        self.assertEqual(await library.imported_plan('female','seed',['white','black']),[])

    async def test_imported_front_hero_clean_back_and_color_pairs(self):
        library=TemplateLibrary(self.storage(),{'female':'women','male':'men'})
        plan=await library.imported_plan('female','seed',['white','black'])
        self.assertEqual(len(plan),4)
        self.assertTrue(plan[0]['draw'])
        self.assertEqual([p['draw'] for p in plan],[True,True,False,True])
        self.assertTrue(all(p['gender']=='female' for p in plan))
        self.assertEqual(len({p['series'] for p in plan}),4)
        for p in plan:
            shot=TemplateShot(p['gender'],p['series'],p['slot'])
            white=(await library.shot(shot,'white')).decode()
            black=(await library.shot(shot,'black')).decode()
            self.assertEqual(white.replace('/white/','/black/'),black)
        self.assertEqual(plan,await library.imported_plan('female','seed',['white','black']))

    async def test_side_disagreement_rejected(self):
        library=TemplateLibrary(self.storage(bad_side=True),{'female':'women','male':'men'})
        with self.assertRaisesRegex(Exception,'Разные стороны'):
            await library.imported_plan('female','seed',['white','black'])

    async def test_frozen_replacement_keeps_gender_color_pair_and_plain_back(self):
        library=TemplateLibrary(self.storage(),{'female':'women','male':'men'})
        plan=await library.imported_plan('female','seed',['white','black'])
        async def exists(bucket,key):return True
        library.storage.exists=exists
        self.assertEqual(await library.register_frozen_plan(plan,'female',['white','black']),plan)
        shot=TemplateShot('female',plan[2]['series'],4)
        self.assertIn('/white/',(await library.shot(shot,'white')).decode())
        bad=[dict(f) for f in plan];bad[0]['gender']='male'
        with self.assertRaisesRegex(Exception,'сохранять пол'):
            await library.register_frozen_plan(bad,'female',['white','black'])
        bad=[dict(f) for f in plan];bad[0]['files']={'white':'https://external/pose.png','black':'imports_good/pose.png'}
        with self.assertRaisesRegex(Exception,'исходной библиотеке'):
            await library.register_frozen_plan(bad,'female',['white','black'])


if __name__=='__main__':unittest.main()
