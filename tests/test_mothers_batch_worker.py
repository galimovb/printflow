import asyncio,base64,gzip,io,json,os,re,tempfile,unittest
from pathlib import Path
from unittest.mock import patch
from PIL import Image
from printflow.scripts import mothers_batch_worker as batch
from printflow.scripts.redraw_all_cabinets import State


class MothersWorkerTests(unittest.TestCase):
    def test_uncertain_wearer_stays_single_and_is_flagged_for_review(self):
        chosen=batch.decision({'wearer':'male','confidence':0.5,'reason':'неясно'})
        self.assertEqual(chosen['wearer'],'male')
        self.assertTrue(chosen['needs_review'])
        self.assertEqual(batch.decision({'wearer':'male','confidence':0.95})['wearer'],'male')
        with self.assertRaises(ValueError):batch.decision({'wearer':'female','confidence':True})
        with self.assertRaises(ValueError):batch.decision({'wearer':'both','confidence':0.99})

    def test_seller_credentials_never_reach_worker_generation_settings(self):
        with patch.dict(os.environ,{'WB_API_KEY':'wbsecret','PRINTFLOW_WB_API_KEY':'wbsecret','OZON_API_KEY':'ozsecret','OPENAI_API_KEY':'test-generation'},clear=True):
            env=batch.safe_env()
        self.assertEqual(env,{'OPENAI_API_KEY':'test-generation'})

    def test_report_is_embedded_deduplicated_and_tracks_all125(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);state=State(root/'state');output=root/'out';output.mkdir();(output/'items').mkdir()
            try:
                stream=io.BytesIO();Image.new('RGB',(100,140),'white').save(stream,'PNG');raw=stream.getvalue();(root/'source.png').write_bytes(raw)
                manifest={'prints':[{'id':f'TEE-{i:09d}-000','title':'Мама','colors':['white'],'source_image':'source.png','source_links':[]} for i in range(125)]}
                item=manifest['prints'][0]
                state.put('batch_item',item['id'],{'id':item['id'],'status':'done'})
                state.put('generated',item['id'],{'ready':True,'model_gender':'female','images':{'white':['https://storage.yandexcloud.net/tee-mockups/'+str(i)+'.jpg' for i in range(6)]}})
                class Storage:
                    async def get(self,*args):return raw
                with patch.object(batch,'storage_for',return_value=Storage()):
                    exporter=batch.Exporter(state,output,{},manifest)
                    asyncio.run(exporter.item(item,root));exporter.write()
                progress=json.loads((output/'progress.json').read_text())
                self.assertEqual(progress['requested'],125)
                self.assertEqual(progress['statuses'],{'done':1,'pending':124})
                self.assertEqual(progress['marketplace_publications'],0)
                page=(output/'review-portable.html').read_text(encoding='utf-8')
                packed=json.loads(re.search(r'<script type="application/json" id="data">(.*?)</script>',page,re.S)[1])
                data=json.loads(gzip.decompress(base64.b64decode(packed['payload'])))
                self.assertEqual(len(data['items']),125)
                self.assertEqual(len(data['assets']),1)
                self.assertTrue(all(v.startswith('data:image/') for v in data['assets'].values()))
                self.assertNotIn('__DATA__',page)
            finally:state.close()


if __name__=='__main__':unittest.main()
