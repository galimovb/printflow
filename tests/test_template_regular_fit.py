import asyncio
import unittest
from unittest.mock import patch

from support import TempDir
from test_wb_redraw import GENERATOR, RedrawImages, image, listing, queued_card
from test_wb_template_mockup import Templates
from printflow.wb_studio.domain.prompts.template import frame_collage_prompt, frame_check_prompt
from printflow.wb_studio.infrastructure.generation import Generator


class RegularFitTests(unittest.TestCase):
    def test_prompt_changes_garment_shape_and_keeps_art_reference_separate(self):
        prompt=frame_collage_prompt(['white','black','white','black'],regular_fit=True,fit_reference=True)
        self.assertIn('Actually redraw their garment shape',prompt)
        self.assertIn('mid-upper-arm',prompt)
        self.assertIn('fit-reference.png',prompt)
        self.assertIn('printed text',prompt)
        self.assertIn('Apply the regular fit to BACK views too',prompt)
        self.assertIn('placement ONLY',prompt)
        self.assertNotIn('cut and folds of the shirt, background',prompt)

    def test_fit_reference_is_sent_only_when_enabled(self):
        generator=Generator({}, {'image_quality':'medium','name_model':'m','image_model':'m',
            'template_regular_fit':True,'template_fit_reference':'garment-fit-regular-20261123.png'})
        sent={}
        async def edit(files,prompt,**kwargs):
            sent.update(files=[f[0] for f in files],prompt=prompt)
            return image()
        with patch.object(generator,'edit',edit):
            asyncio.run(generator.frame_collage(image(),{'white':image(),'black':image()},['white','black','white','black']))
        self.assertIn('fit-reference.png',sent['files'])
        self.assertIn('MANDATORY GARMENT REPLACEMENT',sent['prompt'])

    def test_back_verification_requires_plain_regular_fit_not_chest_art(self):
        prompt=frame_check_prompt(['white'],['white','white'],['front','back'])
        self.assertIn('BACK view, do not require the chest artwork',prompt)
        self.assertIn('must be plain',prompt)
        self.assertIn('oversized/boxy',prompt)
        with self.assertRaises(ValueError):frame_check_prompt(['white'],['white'],[])

    def test_fit_check_receives_the_same_reference_without_changing_frame_count(self):
        generator=Generator({}, {'image_quality':'medium','name_model':'m','image_model':'m',
            'template_regular_fit':True,'template_fit_reference':'garment-fit-regular-20261123.png'})
        sent={}
        async def judge(prompt,images,fabrics):
            sent.update(prompt=prompt,images=len(images),fabrics=len(fabrics))
            return {'1':{'ok':True,'reason':''},'2':{'ok':False,'reason':'Изменён рисунок'}}
        with patch.object(generator,'judge',judge):
            result=asyncio.run(generator.check_frames({'white':image()},[('white',image()),('white',image())],['front','back']))
        self.assertEqual(sent['images'],4)
        self.assertEqual(sent['fabrics'],4)
        self.assertIn('IMAGE 4 is the user-approved GARMENT FIT REFERENCE',sent['prompt'])
        self.assertIn('compare artwork exclusively with the matching print file',sent['prompt'])
        self.assertEqual([v['ok'] for v in result],[True,False])

    def test_backs_are_redrawn_and_checked_instead_of_kept_oversized(self):
        async def run():
            with TempDir() as tmp:
                studio,_,job,save=await queued_card(tmp,[listing(4)],'template_mockup',templates=Templates(),regular_fit=True)
                class Images(RedrawImages):
                    def __init__(self):
                        super().__init__(audience='female')
                        self.views=[]
                        self.frame_check=True
                        self.frame_redraw=True
                    async def check_frames(self,prints,frames,views=None):
                        self.views.extend(views or [])
                        return await super().check_frames(prints,frames)
                generator=Images()
                with patch(GENERATOR,return_value=generator):
                    result=await studio.card(job,save)
                self.assertEqual(generator.views.count('back'),2)
                self.assertEqual(generator.views.count('front'),6)
                self.assertEqual(sum(len(v) for v in result['frame_checks'].values()),8)
                self.assertTrue(result['config']['template_regular_fit'])
                self.assertEqual({c:len(v) for c,v in result['images'].items()},{'white':6,'black':6})
        asyncio.run(run())


if __name__=='__main__':unittest.main()
