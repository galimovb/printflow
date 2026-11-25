import io
import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from PIL import Image

from printflow.scripts import redraw_all_cabinets as batch


PRINT = 'TEE-000063395-000'


def png():
    out = io.BytesIO()
    Image.new('RGBA', (20, 20), (255, 0, 0, 255)).save(out, 'PNG')
    return out.getvalue()


class BatchTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = Path(self.temp.name)
        self.state = batch.State(self.path/'run')

    def tearDown(self):
        self.state.close()
        self.temp.cleanup()

    def test_exact_identity_sizes_colors_and_back(self):
        for offer in [PRINT+'W-3XL', PRINT+'W-M', PRINT+'W', PRINT.replace('TEE-', 'TEE-OVERSIZE-')+'W-BACK-XL']:
            self.assertEqual(batch.identity(offer), (PRINT, 'white'))
        self.assertNotEqual(batch.identity('TEE-000063395-0000W-M')[0], PRINT)

    def test_profiles_cp1251_invalid_duplicate_and_no_key_repr(self):
        data = {'profiles': [dict(name='Б3', client_id='Б2', api_key='sensitive'), dict(name='Б3', client_id='123', api_key='sensitive')]}
        (self.path/'profiles.json').write_text(json.dumps(data,ensure_ascii=False),encoding='cp1251')
        (self.path/'wb_profiles.json').write_text(json.dumps({'profiles':[dict(id='wb',name='ЛК',api_key='wbsecret')]}),encoding='utf-8')
        profiles, warnings = batch.load_profiles(self.path)
        self.assertEqual(len(profiles),2)
        self.assertEqual(len(warnings),1)
        self.assertNotIn('sensitive',repr(profiles))
        self.assertNotIn('wbsecret',repr(profiles))

    def test_original_target_snapshot_not_overwritten(self):
        profile=batch.Profile('Ozon','123','Test','secret','123')
        item={'id':1,'offer_id':PRINT+'W-M','primary_image':['https://before'],'images':['https://before','https://second']}
        batch.store_target(self.state,profile,item,{PRINT})
        item['primary_image']=['https://changed']
        batch.store_target(self.state,profile,item,{PRINT})
        target=self.state.rows('target')[0][1]
        self.assertEqual(target['before'],['https://before','https://second'])

    def test_catalog_resume_after_page_error(self):
        profile=batch.Profile('Ozon','123','Test','secret','123')
        class FirstApi:
            def __init__(self,p):pass
            def close(self):pass
            def post(self,path,body):
                if path.endswith('/list') and 'info' in path:
                    return {'items':[{'id':1,'offer_id':PRINT+'W-M','primary_image':['https://before']}]}
                if body['last_id']=='page2':
                    raise RuntimeError('interruption')
                return {'result':{'items':[{'product_id':1,'offer_id':PRINT+'W-M'}]+[{'product_id':i+2,'offer_id':'other'} for i in range(999)],'last_id':'page2'}}
        with self.assertRaisesRegex(RuntimeError,'interruption'):
            batch.scan_profile(self.state,profile,{PRINT},FirstApi)
        self.assertEqual(self.state.get('scan','Ozon:123')['cursor'],{'last_id':'page2'})
        class ResumeApi:
            def __init__(self,p):pass
            def close(self):pass
            def post(inner,path,body):
                self.assertEqual(body['last_id'],'page2')
                return {'result':{'items':[]}}
        batch.scan_profile(self.state,profile,{PRINT},ResumeApi)
        self.assertTrue(self.state.get('scan','Ozon:123')['complete'])
        self.assertEqual(len(self.state.rows('target')),1)

    def test_print_lookup_skips_back_art_and_never_other_color(self):
        class Paginator:
            def paginate(self,**kwargs):
                prefix=kwargs['Prefix']
                return [{'Contents':[{'Key':prefix+'-BACK.png','Size':10,'LastModified':datetime.now(timezone.utc)},{'Key':prefix+'-FRONT.png','Size':10,'LastModified':datetime.now(timezone.utc)},{'Key':prefix+'rong.png','Size':10,'LastModified':datetime.now(timezone.utc)}]}]
        class Client:
            def get_paginator(self,name):return Paginator()
        storage=type('Storage',(),{'client':Client()})()
        objects=batch.print_objects(storage,PRINT,'white')
        self.assertEqual(len(objects),2)
        self.assertTrue(all('W-FRONT.png' in r['Key'] for r in objects))

    def test_back_offer_not_a_publication_target(self):
        profile=batch.Profile('Ozon','123','Test','secret','123')
        batch.store_target(self.state,profile,{'id':1,'offer_id':PRINT+'W-BACK-M'},{PRINT})
        self.assertEqual(self.state.rows('target'),[])

    def test_incomplete_cabinet_blocks_publish(self):
        with self.assertRaisesRegex(RuntimeError,'coverage incomplete'):
            batch.assert_coverage(self.state,[batch.Profile('WB','cab','Cab','secret')])

    def test_unknown_mutation_is_not_replayed(self):
        profile=batch.Profile('Ozon','123','Test','secret','123')
        target={'platform':'Ozon','profile':'123','product_id':1,'offer_id':PRINT+'W-M','print_id':PRINT,'color':'white','before':['https://old'],'status':'planned'}
        self.state.put('target','Ozon:123:1',target)
        self.state.put('scan','Ozon:123',{'complete':True})
        self.state.put('generated',PRINT,{'ready':True,'images':{'white':['https://new']}})
        class FakeApi:
            writes=0
            def __init__(self,p):pass
            def close(self):pass
            def post(self,path,body,write=False):
                if not write:return {'items':[{'id':1,'primary_image':['https://old']}]}
                FakeApi.writes+=1
                raise RuntimeError('unknown write outcome')
        with patch.object(batch,'Api',FakeApi),patch.object(batch,'storage_for',return_value=object()),patch.object(batch,'backup_photos',new=AsyncMock(return_value=['https://backup'])):
            with self.assertRaisesRegex(RuntimeError,'unknown write'):
                batch.publish(self.state,[profile],{})
            self.assertEqual(self.state.get('target','Ozon:123:1')['status'],'unknown')
            batch.publish(self.state,[profile],{})
            self.assertEqual(FakeApi.writes,1)


class GenerationTests(unittest.IsolatedAsyncioTestCase):
    async def test_single_gender_only_and_six_slides(self):
        with tempfile.TemporaryDirectory() as folder:
            state=batch.State(Path(folder))
            try:
                calls=[]
                async def draw(state,print_id,env,*,gender,extract_missing):
                    calls.append(gender)
                    state.put('gender_generated',print_id+':'+gender,{'ready':True,'colors':['white'],'images':{'white':[gender+str(i) for i in range(6)]}})
                with patch.object(batch,'generate_gender',draw):
                    await batch.generate_one(state,PRINT,{},gender='male')
                result=state.get('generated',PRINT)
                self.assertEqual(calls,['male'])
                self.assertEqual(result['images']['white'],['male'+str(i) for i in range(6)])
                with self.assertRaisesRegex(ValueError,'changed after generation'):
                    await batch.generate_one(state,PRINT,{},gender='female')
                with patch.object(batch,'generate_gender',new=AsyncMock()) as generate:
                    with self.assertRaises(ValueError):await batch.generate_one(state,PRINT,{},gender='both')
                    generate.assert_not_awaited()
            finally:
                state.close()

    async def test_gender_required_before_any_generation(self):
        with tempfile.TemporaryDirectory() as folder:
            state=batch.State(Path(folder))
            try:
                with patch.object(batch,'generate_gender',new=AsyncMock()) as generate:
                    with self.assertRaisesRegex(ValueError,'Choose model gender'):
                        await batch.generate_one(state,PRINT,{})
                    generate.assert_not_awaited()
            finally:
                state.close()

    async def test_ready_art_not_extracted_for_single_gender(self):
        from printflow.wb_studio.application.template_mockup import TemplatePipeline
        with tempfile.TemporaryDirectory() as folder:
            state=batch.State(Path(folder))
            try:
                state.put('meta','run_id','test')
                state.put('target','ozon',{'print_id':PRINT,'color':'white','title':'Мама','before':['https://not-downloaded']})
                class Storage:
                    def __init__(self):self.data={}
                    async def put(self,bucket,key,raw,content_type):
                        self.data[(bucket,key)]=raw
                        return 'https://storage/'+key
                    async def get(self,bucket,key):return self.data[(bucket,key)]
                class Generator:
                    def __init__(self,env,config):pass
                    async def extract_print(self,*args):raise AssertionError('Existing art must never be extracted')
                    async def analyze_gallery(self,*args):raise AssertionError('Gallery/gender analysis forbidden')
                async def gallery(pipeline,analysis):
                    self.assertIn(analysis['audience'],['female','male'])
                    self.assertEqual(pipeline.cards.env['PRINTFLOW_WB_TEMPLATE_MIX'],'0')
                    pipeline.result['images']={'white':['https://photo/'+str(i) for i in range(6)]}
                with patch.object(batch,'storage_for',return_value=Storage()),patch.object(batch,'take_art',new=AsyncMock(return_value=(png(),PRINT+'W.png'))) as take,patch('printflow.wb_studio.infrastructure.generation.Generator',Generator),patch.object(TemplatePipeline,'gallery',gallery):
                    await batch.generate_one(state,PRINT,{},gender='female')
                    self.assertTrue(state.get('generated',PRINT)['ready'])
                    self.assertEqual(take.await_count,1)
                    self.assertEqual(len(state.get('generated',PRINT)['images']['white']),6)
                    self.assertEqual(state.get('generated',PRINT)['print_sources']['white']['kind'],'tee-prints')
            finally:
                state.close()


if __name__=='__main__':
    unittest.main()
