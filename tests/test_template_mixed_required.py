"""A required mixed card must never silently fall back to one series or another gender."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock
from printflow.domain.errors import PermanentError
from printflow.wb_studio.application.template_mockup import TemplatePipeline

class RequiredMixedTests(unittest.IsolatedAsyncioTestCase):
    async def test_invalid_mixed_plans_stop_before_image_requests(self):
        valid=[{'gender':'male','series':i+1,'slot':4 if i==2 else 1,'draw':i!=2} for i in range(4)]
        same=[{**p,'series':1} for p in valid]
        wrong_gender=[{**p,'gender':'female'} for p in valid]
        back_hero=[{**p,'draw':False} if i==0 else p for i,p in enumerate(valid)]
        for plan in ([],same,wrong_gender,back_hero):
            with self.subTest(plan=plan):
                generator=SimpleNamespace(frame_collage=AsyncMock())
                files=SimpleNamespace(result={'template_frames':plan},get=AsyncMock())
                job=SimpleNamespace(design_number=0,payload={'source':{'url':'print'},'config':{'colors':['white'],'template_mix_required':True}})
                pipeline=TemplatePipeline(SimpleNamespace(),job,generator,files)
                with self.assertRaises(PermanentError):await pipeline.gallery({'audience':'male'})
                generator.frame_collage.assert_not_awaited()
                files.get.assert_not_awaited()

if __name__=='__main__':unittest.main()
