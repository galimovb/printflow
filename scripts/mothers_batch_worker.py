"""Generation-only Docker worker. No seller profiles, scanning or publishing entry points."""
from __future__ import annotations
import argparse,asyncio,base64,hashlib,io,json,os,sqlite3,time,traceback
from collections import Counter
from pathlib import Path
from urllib.parse import unquote,urlsplit

import httpx
from PIL import Image

from printflow.scripts.redraw_all_cabinets import State,generate_one,storage_for
from printflow.wb_studio.config import build_config
from printflow.wb_studio.infrastructure.generation import Generator
from printflow.wb_studio.infrastructure.images import data_url
from printflow.wb_studio.infrastructure import usage

GENDERS={'female','male'}
ENV_ALLOW={'OPENAI_API_KEY','OPENAI_BASE_URL','S3_ENDPOINT_URL','S3_REGION','S3_ACCESS_KEY','S3_SECRET_KEY','S3_PUBLIC_BASE_URL',
    'PRINTFLOW_WB_IMAGE_QUALITY','PRINTFLOW_WB_TEMPLATE_QUALITY','PRINTFLOW_WB_EXTRACT_QUALITY','PRINTFLOW_WB_FRAME_MODEL',
    'PRINTFLOW_WB_ANALYSIS_MODEL','PRINTFLOW_WB_REASONING_EFFORT','PRINTFLOW_WB_FRAME_INPUT_SIDE','PRINTFLOW_WB_COLLAGE_SIZE'}
WEARER_PROMPT='''Определи, КТО НОСИТ эту футболку, по самому принту и тексту, отдельно от адресата посвящения.
Надпись о маме не означает автоматически, что футболку носит мама: её может носить взрослый сын или дочь.
«Лучшая мама», Best Mom, «Супермама», «Я мама» — female; «Мамин сын», «Моя мама воспитала красавчика» — male;
«Мамина дочка» — female. Для обращения к маме от лица ребёнка выбери ОДНОГО подходящего носителя.
«Мама мальчика» — female: мальчик здесь её ребёнок, а не носитель. Цвет ткани, розовый цвет рисунка,
цветы и пол человека на исходном мокапе сами по себе не определяют носителя. Все будущие модели взрослые.
Нужно ровно одно значение female или male на весь принт и все его цвета. Два пола и второй комплект запрещены.
Если принт универсальный, выбери один подходящий вариант для этой карточки и прямо отметь неоднозначность,
не утверждай, что принт предназначен исключительно выбранному полу. Низкая уверенность не включает второй пол.
Ответ JSON: {"wearer":"female|male","confidence":0.0,"visible_text":"точные видимые слова",
"reason":"коротко по-русски, почему это носитель, а не адресат поздравления"}.'''


def atomic(path:Path,text:str):
    temp=path.with_name(path.name+'.tmp');temp.write_text(text,encoding='utf-8');temp.replace(path)


def safe_env():
    # The container receives no marketplace keys. Only generation and storage credentials are usable here.
    return {k:v for k,v in os.environ.items() if k in ENV_ALLOW and v}


def decision(raw):
    wearer=raw.get('wearer');confidence=raw.get('confidence')
    if wearer not in GENDERS or not isinstance(confidence,(float,int)) or isinstance(confidence,bool) or not 0<=confidence<=1:
        raise ValueError('Invalid wearer decision')
    return {**raw,'wearer':wearer,'needs_review':confidence<0.7,'selection_rule':'single_wearer_model'}


async def choose_wearer(item,input_dir,state,env):
    key=item['id']
    old=state.get('wearer',key)
    if old:
        if old.get('wearer') not in GENDERS:raise ValueError('Нужно выбрать один пол; старое значение both запрещено')
        return old
    if item.get('manual_gender') and item['manual_gender'] not in GENDERS:raise ValueError('Разрешён только один пол модели')
    if item.get('manual_gender') in GENDERS:
        chosen={'wearer':item['manual_gender'],'confidence':1,'reason':'Ручной выбор пользователя','selection_rule':'manual'}
    else:
        config=build_config(item['colors'],'template_mockup',1)
        generator=Generator(env,config)
        image=(input_dir/item['source_image']).read_bytes()
        answer=await generator.chat_json([{'type':'text','text':WEARER_PROMPT+'\nНазвание: '+item['title']},
            {'type':'image_url','image_url':{'url':data_url(image),'detail':'high'}}],model=generator.analysis_model,purpose='wearer_selection')
        chosen=decision(answer)
    state.put('wearer',key,chosen);state.put('gender',key,chosen['wearer'])
    return chosen


class Exporter:
    def __init__(self,state,output,env,manifest):
        self.state=state;self.output=output;self.manifest=manifest;self.storage=storage_for(env)
        self.assets={};self.by_url={};self.static={};self.embedded={}
        self.asset_dir=output/'preview-assets';self.asset_dir.mkdir(parents=True,exist_ok=True)
        self.records={r['id']:r for _,r in state.rows('batch_item')}

    def cache(self,raw):
        with Image.open(io.BytesIO(raw)) as image:
            image=image.convert('RGBA');image.thumbnail((576,768));stream=io.BytesIO();image.save(stream,'WEBP',quality=74,method=3)
        thumb=stream.getvalue();key=hashlib.sha256(thumb).hexdigest()
        path=self.asset_dir/(key+'.webp')
        if not path.exists():path.write_bytes(thumb)
        self.assets[key]=path
        return key

    async def remote(self,url):
        if url in self.by_url:return self.by_url[url]
        disk=self.state.get('export_asset',url)
        if disk and (self.asset_dir/(disk+'.webp')).exists():
            self.assets[disk]=self.asset_dir/(disk+'.webp');self.by_url[url]=disk;return disk
        parsed=urlsplit(url);parts=parsed.path.lstrip('/').split('/',1)
        if parsed.hostname=='storage.yandexcloud.net' and len(parts)==2 and parts[0] in {'tee-prints','tee-mockups','tee-temporary-storage'}:
            raw=await self.storage.get(parts[0],unquote(parts[1]))
        else:
            async with httpx.AsyncClient(timeout=75,follow_redirects=True) as client:
                response=await client.get(url);response.raise_for_status();raw=response.content
        key=self.cache(raw);self.by_url[url]=key;self.state.put('export_asset',url,key)
        return key

    async def item(self,item,input_dir):
        key=item['id'];status=self.state.get('batch_item',key,{'id':key,'status':'pending'})
        record={**status,'title':item['title'],'colors':item['colors'],'wearer':self.state.get('wearer',key),
            'source':self.cache((input_dir/item['source_image']).read_bytes()),'source_links':item['source_links'],'galleries':{},'checks':{},'rejected':[]}
        result=self.state.get('generated',key,{})
        if result.get('ready'):
            if result.get('model_gender') not in GENDERS or any(len(urls)!=6 for urls in result.get('images',{}).values()):
                raise ValueError('Report requires one gender and six slides per color')
            for color,urls in result['images'].items():
                images=[]
                for n,url in enumerate(urls):
                    static=(color,n-(len(urls)-2)) if n>=len(urls)-2 else None
                    if static is not None and static in self.static:
                        asset=self.static[static]
                    else:
                        asset=await self.remote(url)
                        if static is not None:self.static[static]=asset
                    images.append({'asset':asset,'url':url,'number':n+1,'information':static is not None})
                record['galleries'][color]=images
            record['print_sources']=result.get('print_sources',{})
            record['checks']=result.get('gender_frame_checks') or result.get('frame_checks',{})
        else:
            selected_gender=(record.get('wearer') or {}).get('wearer')
            for gender in ([selected_gender] if selected_gender in GENDERS else []):
                partial=self.state.get('gender_generated',key+':'+gender,{})
                if not partial:continue
                record['checks'][gender]=partial.get('frame_checks',{})
                record.setdefault('problems',{})[gender]=partial.get('frame_problems',{})
                for color,slots in partial.get('photo_checkpoints',{}).items():
                    for n,url in sorted(slots.items(),key=lambda kv:int(kv[0])):
                        record['galleries'].setdefault(color,[]).append({'asset':await self.remote(url),'url':url,'number':int(n)+1,'gender':gender})
                buckets=partial.get('storage_buckets',{})
                for path in partial.get('temporary_files',[]):
                    if '/rejected/' in path:
                        url=self.storage.url(buckets.get('temporary','tee-temporary-storage'),path)
                        record['rejected'].append({'asset':await self.remote(url),'url':url})
        self.records[key]=record
        atomic(self.output/'items'/f'{key}.json',json.dumps(record,ensure_ascii=False,indent=2))

    def write(self,finished=False):
        rows=[]
        for item in self.manifest['prints']:
            row=self.records.get(item['id'])
            if row:
                row={**row,**self.state.get('batch_item',item['id'],{})}
            else:row={'id':item['id'],'title':item['title'],'colors':item['colors'],'status':'pending','galleries':{}}
            rows.append(row)
        used={r['source'] for r in rows if r.get('source')}
        used.update(im['asset'] for r in rows for g in r.get('galleries',{}).values() for im in g)
        used.update(im['asset'] for r in rows for im in r.get('rejected',[]))
        for key in used:
            if key not in self.embedded:self.embedded[key]='data:image/webp;base64,'+base64.b64encode((self.asset_dir/(key+'.webp')).read_bytes()).decode()
        assets={key:self.embedded[key] for key in used}
        counts=dict(Counter(r['status'] for r in rows))
        progress={'updated_at':time.strftime('%Y-%m-%dT%H:%M:%SZ',time.gmtime()),'requested':len(rows),'finished':finished,'statuses':counts,
            'paused':bool(self.state.get('meta','paused',False)),
            'source_color_variants':sum(len(r['colors']) for r in rows),'generation_only':True,'marketplace_publications':0,
            'wearer_counts':dict(Counter((r.get('wearer') or {}).get('wearer','pending') for r in rows)),
            'slides':sum(len(g) for r in rows for g in r.get('galleries',{}).values())}
        data={'progress':progress,'items':rows,'assets':assets}
        import gzip
        packed=json.dumps({'payload':base64.b64encode(gzip.compress(json.dumps(data,ensure_ascii=False,separators=(',',':')).encode(),mtime=0)).decode()},separators=(',',':'))
        template=Path(__file__).with_name('mothers_batch_report.html').read_text(encoding='utf-8')
        page=template.replace('__DATA__',packed)
        atomic(self.output/'review-portable.html',page)
        atomic(self.output/'progress.json',json.dumps(progress,ensure_ascii=False,indent=2))
        print(json.dumps(progress,ensure_ascii=False),flush=True)


async def run(args):
    manifest=json.loads(args.input.read_text(encoding='utf-8'))
    ids=[r['id'] for r in manifest['prints']]
    if len(ids)!=125 or len(set(ids))!=125:raise ValueError('Exactly 125 unique print identities required')
    if manifest.get('publish') is not False:raise ValueError('Generation-only manifest required')
    env=safe_env()
    if not env.get('OPENAI_API_KEY'):raise ValueError('Missing image generation key')
    state=State(args.state);args.output.mkdir(parents=True,exist_ok=True);(args.output/'items').mkdir(exist_ok=True)
    input_dir=args.input.parent
    frozen=state.get('meta','input_sha256');digest=hashlib.sha256(args.input.read_bytes()).hexdigest()
    if frozen and frozen!=digest:raise ValueError('Input changed; use another state volume')
    state.put('meta','input_sha256',digest);state.put('meta','ids',ids)
    state.put('meta','run_id',manifest['run_id']);state.put('meta','mode','generation_only')
    state.put('meta','paused',False)
    # This run never discovers live cards or invokes marketplace replacement functions.
    for item in manifest['prints']:
        for color in item['colors']:
            state.put('target',item['id']+':'+color,{'print_id':item['id'],'color':color,'title':item['title'],'before':[item['mockups'][color]],'status':'preview_only'})
        if not state.get('batch_item',item['id']):state.put('batch_item',item['id'],{'id':item['id'],'status':'pending'})
    reuse_path=input_dir/'reuse.json'
    if reuse_path.exists():
        for key,result in json.loads(reuse_path.read_text(encoding='utf-8')).items():
            if key in ids and result.get('ready') and result.get('config',{}).get('template_regular_fit'):
                if not state.get('generated',key):
                    state.put('generated',key,result)
                    state.put('wearer',key,{'wearer':result['model_gender'],'confidence':1,'reason':'Переиспользован завершённый проверенный пример с новой посадкой','selection_rule':'existing_verified_demo'})
                    state.put('gender',key,result['model_gender'])
                if result['model_gender'] in ('female','male') and not state.get('gender_generated',key+':'+result['model_gender']):
                    state.put('gender_generated',key+':'+result['model_gender'],result)
    exporter=Exporter(state,args.output,env,manifest)
    # All initial print previews are embedded before any paid operation.
    for item in manifest['prints']:
        try:await exporter.item(item,input_dir)
        except Exception as exc:print('Initial preview:',item['id'],type(exc).__name__,flush=True)
    exporter.write()
    queue=asyncio.Queue()
    for item in manifest['prints']:
        row=state.get('batch_item',item['id'])
        if row['status'] not in ('done','error'):queue.put_nowait(item)
    report_lock=asyncio.Lock()
    async def worker(number):
        while True:
            try:item=queue.get_nowait()
            except asyncio.QueueEmpty:return
            key=item['id'];token=usage.card.set({'job':manifest['run_id']+':'+key,'algorithm':'template_mockup','kind':'mothers_preview'})
            row={'id':key,'status':'selecting_wearer','worker':number,'started_at':time.time()};state.put('batch_item',key,row)
            try:
                chosen=await choose_wearer(item,input_dir,state,env)
                state.put('batch_item',key,{**row,'status':'generating','gender':chosen['wearer']})
                print('GENERATE',key,chosen['wearer'],','.join(item['colors']),flush=True)
                await generate_one(state,key,env,gender=chosen['wearer'],extract_missing=True)
                state.put('batch_item',key,{**row,'status':'exporting','gender':chosen['wearer']})
                await exporter.item(item,input_dir)
                state.put('batch_item',key,{**row,'status':'done','gender':chosen['wearer'],'finished_at':time.time()})
            except Exception as exc:
                # Raw HTTP headers/credentials are never copied to the report.
                message=str(exc)
                for name in ('OPENAI_API_KEY','S3_ACCESS_KEY','S3_SECRET_KEY'):
                    if env.get(name):message=message.replace(env[name],'[REDACTED]')
                state.put('batch_item',key,{**row,'status':'error','error_type':type(exc).__name__,'error':message[:1800],'finished_at':time.time()})
                print('FAILED',key,type(exc).__name__,message[:500],flush=True)
                try:await exporter.item(item,input_dir)
                except Exception as export_error:print('Error preview unavailable:',key,type(export_error).__name__,flush=True)
            finally:
                usage.card.reset(token);queue.task_done()
                async with report_lock:exporter.write()
    stop=asyncio.Event()
    async def heartbeat():
        while not stop.is_set():
            state.put('meta','heartbeat',time.time())
            try:await asyncio.wait_for(stop.wait(),timeout=15)
            except asyncio.TimeoutError:pass
    beat=asyncio.create_task(heartbeat())
    try:
        await asyncio.gather(*(worker(i+1) for i in range(args.workers)))
        state.put('meta','finished',True)
        exporter.write(finished=True)
        state.put('meta','heartbeat',time.time())
    finally:
        stop.set();await beat;state.close()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument('command',choices=['run','status'])
    p.add_argument('--input',type=Path,default=Path('/input/manifest.json'))
    p.add_argument('--state',type=Path,default=Path('/state'))
    p.add_argument('--output',type=Path,default=Path('/out'))
    p.add_argument('--workers',type=int,choices=range(1,9),default=4)
    args=p.parse_args()
    if args.command=='run':asyncio.run(run(args))
    else:
        c=sqlite3.connect((args.state/'state.db').resolve().as_uri()+'?mode=ro',uri=True)
        rows=[json.loads(r[0]) for r in c.execute("SELECT value FROM state WHERE kind='batch_item'")]
        print(json.dumps({'prints':len(rows),'statuses':dict(Counter(r['status'] for r in rows)),'generation_only':True,'marketplace_publications':0},ensure_ascii=False));c.close()


if __name__=='__main__':main()
