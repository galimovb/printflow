"""Resumable photo-only template redraw and replacement across existing Ozon/WB cabinets.

python -m printflow.scripts.redraw_all_cabinets --help
No generation or marketplace writes happen on import, plan, status or review.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import hashlib
import html
import io
import json
import os
import re
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import httpx
from dotenv import dotenv_values
from PIL import Image

ROOT = Path(__file__).resolve().parents[2]
DEFAULT_SELECTION = ROOT/'outputs/mama-preview-20261123/mothers-day/recheck-results.json'
DEFAULT_RUN = ROOT/'outputs/mama-redraw-all-cabinets'
SIZE = re.compile(r'-(?:XXXS|XXS|XS|S|M|L|XL|XXL|[2-6]XL)$', re.I)
COLOR = {'W': 'white', 'B': 'black'}


def identity(offer: str) -> tuple[str, str | None]:
    value = re.sub(r'-ARCH-\d+$', '', str(offer).strip().upper())
    value = SIZE.sub('', value)
    value = re.sub(r'-(?:FRONT|BACK)$', '', value)
    value = value.replace('TEE-OVERSIZE-', 'TEE-', 1)
    color = COLOR.get(value[-1:]) if re.search(r'\d[BW]$', value) else None
    return (value[:-1], color) if color else (value, None)


def read_json(path: Path):
    try:
        return json.loads(path.read_text(encoding='utf-8-sig'))
    except UnicodeDecodeError:
        return json.loads(path.read_text(encoding='cp1251'))


def selected_ids(path: Path) -> list[str]:
    if path.suffix.lower() == '.txt':
        rows = path.read_text(encoding='utf-8-sig').splitlines()
    else:
        data = read_json(path)
        if isinstance(data, dict) and 'reviews' in data:
            rows = [r['id'] for r in data['reviews'] if r['outcome'] == 'included']
        else:
            rows = [r['id'] if isinstance(r, dict) else r for r in (data.get('prints', []) if isinstance(data, dict) else data)]
    ids = sorted({identity(r)[0] for r in rows if str(r).strip()})
    if not ids or any(not re.fullmatch(r'TEE-\d{9}-\d{3}', r) for r in ids):
        raise ValueError('Selection must contain exact TEE-000000000-000 print IDs')
    return ids


@dataclass
class Profile:
    platform: str
    ref: str
    name: str
    key: str = field(repr=False)
    client_id: str = ''


def load_profiles(directory: Path) -> tuple[list[Profile], list[str]]:
    result, warnings, seen = [], [], set()
    for platform, filename in [('Ozon', 'profiles.json'), ('WB', 'wb_profiles.json')]:
        rows = read_json(directory/filename).get('profiles', [])
        for r in rows:
            name = str(r.get('name', ''))
            key = str(r.get('api_key', '')).strip()
            cid = str(r.get('client_id', '')).strip()
            if platform == 'Ozon' and not cid.isdigit():
                # Imported file can contain an invalid duplicate profile alongside its valid copy.
                if not any(str(v.get('client_id', '')).isdigit() and v.get('name') == r.get('name') and v.get('api_key') for v in rows):
                    raise ValueError('Invalid Ozon client_id: '+name)
                warnings.append('Skipped invalid duplicate client_id: '+name)
                continue
            if not key:
                raise ValueError('Missing key: '+platform+' / '+name)
            ref = cid if platform == 'Ozon' else str(r.get('id') or name)
            if (platform, ref) in seen:
                raise ValueError('Duplicate cabinet reference: '+platform+' / '+ref)
            # WB profiles with identical keys are the same cabinet, not extra targets.
            if platform == 'WB' and any(p.platform == 'WB' and p.key == key for p in result):
                warnings.append('Skipped duplicate WB token: '+name)
                continue
            seen.add((platform, ref))
            result.append(Profile(platform, ref, name, key, cid))
    return result, warnings


class State:
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder
        self.lock = (folder/'.run.lock').open('a+b')
        self.lock.seek(0, 2)
        if not self.lock.tell():
            self.lock.write(b'0')
            self.lock.flush()
        self.lock.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(self.lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.lock.close()
            raise RuntimeError('Another command is already using this --run directory') from None
        self.db = sqlite3.connect(folder/'state.db')
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('CREATE TABLE IF NOT EXISTS state (kind TEXT, key TEXT, value TEXT, PRIMARY KEY(kind,key))')
        self.db.commit()

    def close(self):
        self.db.close()
        self.lock.seek(0)
        if os.name == 'nt':
            import msvcrt
            msvcrt.locking(self.lock.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(self.lock, fcntl.LOCK_UN)
        self.lock.close()

    def get(self, kind, key, default=None):
        row = self.db.execute('SELECT value FROM state WHERE kind=? AND key=?', (kind, key)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, kind, key, value):
        with self.db:
            self.db.execute('INSERT OR REPLACE INTO state VALUES (?,?,?)', (kind, key, json.dumps(value, ensure_ascii=False)))

    def rows(self, kind):
        return [(key, json.loads(value)) for key, value in self.db.execute('SELECT key,value FROM state WHERE kind=? ORDER BY key', (kind,))]


class Api:
    READ = {'Ozon': {'/v3/product/list', '/v3/product/info/list'}, 'WB': {'/content/v2/get/cards/list'}}
    WRITE = {'Ozon': '/v2/product/pictures/import', 'WB': '/content/v3/media/save'}

    def __init__(self, profile: Profile):
        self.profile = profile
        self.base = 'https://api-seller.ozon.ru' if profile.platform == 'Ozon' else 'https://content-api.wildberries.ru'
        headers = {'Client-Id': profile.client_id, 'Api-Key': profile.key} if profile.platform == 'Ozon' else {'Authorization': profile.key}
        self.client = httpx.Client(headers=headers, timeout=90)

    def close(self):
        self.client.close()

    def post(self, path, body, *, write=False):
        if (write and path != self.WRITE[self.profile.platform]) or (not write and path not in self.READ[self.profile.platform]):
            raise ValueError('Endpoint not allowed')
        for attempt in range(1 if write else 5):
            if self.profile.platform == 'WB':
                time.sleep(0.65)
            try:
                response = self.client.post(self.base+path, json=body)
            except httpx.TransportError:
                if write or attempt == 4:
                    raise RuntimeError('Transport error; write outcome may be unknown' if write else 'Read transport error') from None
                time.sleep(2*(attempt+1))
                continue
            if response.status_code == 429 and not write:
                time.sleep(min(30, 3*(attempt+1)))
                continue
            if response.status_code >= 400:
                try:
                    message=str(response.json().get('message',''))[:500]
                except (ValueError,AttributeError):message=''
                if self.profile.key:message=message.replace(self.profile.key,'[REDACTED]')
                raise RuntimeError(f'{self.profile.platform} HTTP {response.status_code}: {path}' + (': '+message if message else ''))
            data = response.json()
            if data.get('error') or data.get('errors'):
                raise RuntimeError(self.profile.platform+' returned API errors: '+path)
            return data
        raise RuntimeError('Read rate limit exhausted')


def gallery(item: dict, platform: str) -> list[str]:
    if platform == 'WB':
        rows = [p.get('big') or p.get('c516x688') for p in item.get('photos', [])]
    else:
        primary = item.get('primary_image') or []
        rows = ([primary] if isinstance(primary, str) else primary) + (item.get('images') or [])
    return list(dict.fromkeys(r for r in rows if r))


def target_key(platform, ref, product_id):
    return f'{platform}:{ref}:{product_id}'


def store_target(state, profile, item, wanted):
    offer = item.get('offer_id') if profile.platform == 'Ozon' else item.get('vendorCode')
    if '-BACK' in str(offer).upper():
        return
    print_id, color = identity(offer or '')
    if print_id not in wanted:
        return
    if not color:
        raise ValueError('Cannot determine shirt color from exact offer: '+str(offer))
    pid = item['id'] if profile.platform == 'Ozon' else item['nmID']
    key = target_key(profile.platform, profile.ref, pid)
    if state.get('target', key):
        return  # freeze the original gallery, never replace a rollback snapshot on resume
    state.put('target', key, {'platform': profile.platform, 'profile': profile.ref, 'cabinet': profile.name,
        'product_id': pid, 'offer_id': offer, 'print_id': print_id, 'color': color,
        'before': gallery(item, profile.platform), 'title': item.get('name') or item.get('title', ''), 'status': 'planned'})


def scan_profile(state: State, profile: Profile, wanted: set[str], api_factory=Api):
    key = profile.platform+':'+profile.ref
    checkpoint = state.get('scan', key, {'cursor': {}, 'complete': False, 'pages': 0})
    if checkpoint.get('complete'):
        return
    api = api_factory(profile)
    try:
        while True:
            cursor = checkpoint.get('cursor') or {}
            if profile.platform == 'Ozon':
                data = api.post('/v3/product/list', {'filter': {'visibility': 'ALL'}, 'last_id': cursor.get('last_id', ''), 'limit': 1000}).get('result', {})
                items = data.get('items') or []
                matched = [r for r in items if identity(r.get('offer_id', ''))[0] in wanted]
                for start in range(0, len(matched), 500):
                    details = api.post('/v3/product/info/list', {'product_id': [str(r['product_id']) for r in matched[start:start+500]]}).get('items', [])
                    if {str(r['id']) for r in details} != {str(r['product_id']) for r in matched[start:start+500]}:
                        raise RuntimeError('Ozon returned incomplete product details')
                    for item in details:
                        store_target(state, profile, item, wanted)
                next_cursor = {'last_id': data.get('last_id', '')}
                complete = not items or len(items) < 1000
            else:
                data = api.post('/content/v2/get/cards/list', {'settings': {'sort': {'ascending': True}, 'cursor': {'limit': 100, **cursor}, 'filter': {'withPhoto': -1}}})
                items = data.get('cards') or []
                for item in items:
                    store_target(state, profile, item, wanted)
                c = data.get('cursor') or {}
                next_cursor = {k: c[k] for k in ('updatedAt', 'nmID') if k in c}
                complete = not items or len(items) < 100
            if not complete and (not next_cursor or next_cursor == cursor or not any(next_cursor.values())):
                raise RuntimeError('Catalogue cursor did not advance')
            checkpoint = {'cursor': next_cursor, 'pages': checkpoint['pages']+1, 'complete': complete, 'error': None}
            state.put('scan', key, checkpoint)
            print(profile.platform, profile.name, 'page', checkpoint['pages'], 'complete' if complete else '', flush=True)
            if complete:
                break
    except Exception as exc:
        state.put('scan', key, {**checkpoint, 'error': str(exc)})
        raise
    finally:
        api.close()


def settings():
    return {**dotenv_values(ROOT/'.env'), **dotenv_values(ROOT/'printflow/.env')}


def storage_for(env):
    from printflow.wb_studio.infrastructure.local import template_storage
    return template_storage(env)


def print_objects(storage, print_id, color):
    """Exact article and fabric only; a missing white version never borrows a black version."""
    letter = 'W' if color == 'white' else 'B'
    candidates = []
    for prefix in (print_id+letter, print_id.replace('TEE-', 'TEE-OVERSIZE-', 1)+letter):
        for page in storage.client.get_paginator('list_objects_v2').paginate(Bucket='tee-prints', Prefix=prefix):
            for obj in page.get('Contents', []):
                tail = obj['Key'][len(prefix):]
                if re.fullmatch(r'(?:-FRONT)?(?:-v\d+)?\.(?:png|webp|jpe?g|tiff?)', tail, re.I) and obj['Size']:
                    candidates.append(obj)
    return sorted(candidates, key=lambda r: r['LastModified'], reverse=True)


async def take_art(storage, print_id, color):
    objects = await asyncio.to_thread(print_objects, storage, print_id, color)
    if not objects:
        return None
    key = objects[0]['Key']
    raw = await storage.get('tee-prints', key)
    with Image.open(io.BytesIO(raw)) as image:
        image.verify()
    return raw, key


async def generate_gender(state: State, print_id: str, env, *, gender, extract_missing=True):
    if gender not in ('female','male'):
        raise ValueError('Exactly one model gender is required')
    from printflow.wb_studio.config import build_config
    from printflow.wb_studio.application.card_files import CardFiles
    from printflow.wb_studio.application.template_mockup import TemplatePipeline
    from printflow.wb_studio.infrastructure.generation import Generator
    from printflow.wb_studio.infrastructure.template_library import TemplateLibrary

    targets = [r for _, r in state.rows('target') if r['print_id'] == print_id]
    colors = [c for c in ('white', 'black') if any(t['color'] == c for t in targets)]
    if not colors:
        return
    result_key = print_id+':'+gender
    result = state.get('gender_generated', result_key, {})
    if result.get('ready'):
        return
    config = result.get('config') or build_config(colors, 'template_mockup', 1)
    if config.get('photos_per_color') != 6:
        raise ValueError('Exactly six slides per color are required')
    config.update(colors=colors, frame_check=True, frame_redraw=True)
    # Gender is a manual choice, never inferred from the print or the seller's category.
    run_env = {**env, 'PRINTFLOW_WB_TEMPLATE_MIX': '1' if config.get('template_mix') else '0',
               'PRINTFLOW_WB_FRAME_CHECK': '1', 'PRINTFLOW_WB_FRAME_REDRAW': '1'}
    generator = Generator(run_env, config)
    storage = storage_for(run_env)
    result.update(config=config, colors=colors, analysis={'audience': gender}, text={'title': targets[0]['title'], 'description': ''})
    result.setdefault('storage_buckets', {'prints': 'tee-prints', 'mockups': 'tee-mockups', 'temporary': 'tee-temporary-storage'})
    run_id = state.get('meta', 'run_id')
    def save(stage, value):
        value['stage'] = stage
        state.put('gender_generated', result_key, value)
    revision = result.get('generation_revision', '')
    if revision and not re.fullmatch(r'[a-z0-9][a-z0-9-]{0,63}', revision):
        raise ValueError('Invalid generation revision')
    job_id = f'replace-{run_id}/{print_id}/{gender}' + ('/'+revision if revision else '')
    files = CardFiles(storage, result['storage_buckets'], job_id, result, save)
    async with httpx.AsyncClient(timeout=75, follow_redirects=True) as client:
        async def fetch(url):
            response = await client.get(url)
            response.raise_for_status()
            return response.content
        for color in colors:
            if color in result.get('print_variants', {}):
                continue
            shared = state.get('art', print_id+':'+color)
            art = await take_art(storage, print_id, color) if not shared else None
            if shared:
                raw = await storage.get('tee-prints', shared['key'])
                result.setdefault('print_sources', {})[color] = shared['source']
            elif art:
                raw, key = art
                result.setdefault('print_sources', {})[color] = {'kind': 'tee-prints', 'key': key}
            else:
                if not extract_missing:
                    raise RuntimeError('Missing exact fabric print: '+print_id+' / '+color)
                source_target = next((t for t in targets if t['color'] == color and t['before']), None)
                if not source_target:
                    raise RuntimeError('No source photo for missing print: '+print_id+' / '+color)
                source = await fetch(source_target['before'][0])
                feedback = ''
                for attempt in range(2):
                    raw = await generator.extract_print(source, source_target['title'], feedback)
                    verdict = (await generator.verify_prints(source, {'base': raw}, source_target['title'], {})).get('base', {})
                    if verdict.get('accepted') is True:
                        break
                    feedback = str(verdict.get('reason') or 'Print verification did not explicitly accept')
                else:
                    raise RuntimeError('Missing print extraction failed verification: '+print_id+' / '+color)
                result.setdefault('print_sources', {})[color] = {'kind': 'extracted_missing_only', 'source': source_target['before'][0], 'check': verdict}
            result.setdefault('print_variants', {})[color] = await files.put('prints', f'prints/{color}.png', raw)
            state.put('art', print_id+':'+color, {'key':files.prefix+f'/prints/{color}.png','source':result['print_sources'][color]})
            save('print_ready:'+color, result)
        templates = TemplateLibrary.from_env(storage, run_env)
        if result.get('template_bank') == 'imported_manifest_override':
            await templates.register_frozen_plan(result['template_frames'], gender, colors)
            save('replacement_templates_ready', result)
        elif hasattr(storage, 'exists'):
            seed = f'0:{print_id}'
            imported = await templates.imported_plan(gender, seed, colors)
            if imported:
                if result.get('template_frames') and result['template_frames'] != imported:
                    raise RuntimeError('Template bank changed while generation was in progress; use a new --run')
                result['template_frames'] = imported
                result['template_bank'] = 'imported_manifest'
                save('imported_templates_ready', result)
        cards = SimpleNamespace(env=run_env, templates=templates, photo_slots=asyncio.Semaphore(2), with_photo_timeout=lambda request: asyncio.wait_for(request, 300))
        job = SimpleNamespace(id=run_id+'-'+print_id, design_number=0, payload={'config': config, 'source': {'url': print_id}})
        # gallery() alone: never run RedrawPipeline.run(), extract_prints(), or save_article_prints().
        await TemplatePipeline(cards, job, generator, files).gallery({'audience': gender})
    if result.get('frame_problems'):
        raise RuntimeError('Frame checks failed; publishing blocked: '+print_id)
    if any(len(result.get('images', {}).get(c, [])) != config['photos_per_color'] for c in colors):
        raise RuntimeError('Incomplete generated gallery: '+print_id)
    result['ready'] = True
    save('ready_for_review', result)


async def generate_one(state: State, print_id: str, env, *, gender=None, extract_missing=True):
    gender = gender or state.get('gender', print_id)
    if gender not in ('female', 'male'):
        raise ValueError('Choose model gender before generation: '+print_id)
    previous = state.get('generated', print_id, {})
    if previous and previous.get('model_gender') != gender:
        raise ValueError('Model gender changed after generation; use a new --run: '+print_id)
    await generate_gender(state, print_id, env, gender=gender, extract_missing=extract_missing)
    result = dict(state.get('gender_generated', print_id+':'+gender))
    result['model_gender'] = gender
    state.put('gender', print_id, gender)
    state.put('generated', print_id, result)


def live_item(api, target):
    if target['platform'] == 'Ozon':
        rows = api.post('/v3/product/info/list', {'product_id': [str(target['product_id'])]}).get('items', [])
        return next((r for r in rows if str(r['id']) == str(target['product_id'])), None)
    data = api.post('/content/v2/get/cards/list', {'settings': {'cursor': {'limit': 100}, 'filter': {'textSearch': target['offer_id'], 'withPhoto': -1}}})
    return next((r for r in data.get('cards', []) if str(r['nmID']) == str(target['product_id']) and r.get('vendorCode') == target['offer_id']), None)


def replace(api, target, urls):
    if not urls:
        raise ValueError('Refusing to publish empty gallery')
    if target['platform'] == 'Ozon':
        return api.post('/v2/product/pictures/import', {'items': [{'offer_id': target['offer_id'],
            'primary_image': urls[0], 'images': urls[1:]}]}, write=True)
    return api.post('/content/v3/media/save', {'nmId': int(target['product_id']), 'data': urls}, write=True)


async def backup_photos(state, target, storage):
    if not target['before']:
        raise RuntimeError('Original gallery empty; cannot provide rollback')
    urls = []
    async with httpx.AsyncClient(timeout=75, follow_redirects=True) as client:
        for url in target['before']:
            cache_key = hashlib.sha256(url.encode()).hexdigest()
            saved = state.get('backup', cache_key)
            if not saved:
                response = await client.get(url)
                response.raise_for_status()
                raw = response.content
                with Image.open(io.BytesIO(raw)) as image:
                    image.verify()
                key = f'photo-replacements/{state.get("meta", "run_id")}/backups/{cache_key}'
                saved = await storage.put('tee-mockups', key, raw, response.headers.get('content-type', 'image/jpeg').split(';')[0])
                state.put('backup', cache_key, saved)
            urls.append(saved)
    return urls


def assert_coverage(state, profiles):
    for profile in profiles:
        scan = state.get('scan', profile.platform+':'+profile.ref, {})
        if not scan.get('complete') or scan.get('error'):
            raise RuntimeError('Catalogue coverage incomplete: '+profile.platform+' / '+profile.name+'; resume plan first')


def publish(state, profiles, env):
    assert_coverage(state, profiles)
    lookup = {(p.platform, p.ref): p for p in profiles}
    storage = storage_for(env)
    # Whole-run preflight before the first seller mutation.
    for _, target in state.rows('target'):
        result = state.get('generated', target['print_id'], {})
        if not result.get('ready') or result.get('frame_problems') or not result.get('images', {}).get(target['color']):
            raise RuntimeError('Generate and review all target galleries first: '+target['print_id'])
    for key, target in state.rows('target'):
        if target['status'] in ('submitted', 'verified', 'submitting', 'unknown', 'rolled_back', 'rollback_submitting', 'rollback_submitted'):
            continue  # never blindly replay an interrupted or asynchronous marketplace mutation
        api = Api(lookup[(target['platform'], target['profile'])])
        try:
            item = live_item(api, target)
            if not item or gallery(item, target['platform']) != target['before']:
                raise RuntimeError('Live gallery changed since plan: '+key)
            target['backup'] = asyncio.run(backup_photos(state, target, storage))
            target['after'] = state.get('generated', target['print_id'])['images'][target['color']]
            target['status'] = 'submitting'
            state.put('target', key, target)
            try:
                response = replace(api, target, target['after'])
            except Exception as exc:
                target['status'] = 'unknown'
                target['last_error'] = str(exc)
                state.put('target', key, target)
                raise
            target.update(status='submitted', response=response)
            state.put('target', key, target)
            print('Submitted', key, flush=True)
        finally:
            api.close()


def signature(raw):
    with Image.open(io.BytesIO(raw)) as image:
        image = image.convert('RGB').resize((32, 32), Image.Resampling.LANCZOS)
        return list(image.tobytes())


def verify(state, profiles):
    """Ozon/WB rehost images; compare pixels, not their transformed CDN URLs. One bounded pass."""
    lookup = {(p.platform, p.ref): p for p in profiles}
    with httpx.Client(timeout=75, follow_redirects=True) as http:
        signatures = {}
        def sig(url):
            if url not in signatures:
                response = http.get(url)
                response.raise_for_status()
                signatures[url] = signature(response.content)
            return signatures[url]
        for key, target in state.rows('target'):
            if target['status'] not in ('submitted', 'unknown', 'submitting', 'rollback_submitting', 'rollback_submitted'):
                continue
            rollback = target['status'].startswith('rollback_')
            wanted = target.get('backup', []) if rollback else target.get('after', [])
            api = Api(lookup[(target['platform'], target['profile'])])
            try:
                item = live_item(api, target)
                live = gallery(item or {}, target['platform'])
                if len(live) != len(wanted) or not wanted:
                    continue
                errors = [sum(abs(a-b) for a,b in zip(sig(x), sig(y), strict=True))/(32*32*3*255) for x,y in zip(live,wanted,strict=True)]
                target['verification'] = {'mean_pixel_errors': errors, 'live_images': live}
                if all(e < 0.035 for e in errors):
                    target['status'] = 'rolled_back' if rollback else 'verified'
                state.put('target', key, target)
            finally:
                api.close()


def rollback(state, profiles):
    lookup = {(p.platform, p.ref): p for p in profiles}
    for key, target in state.rows('target'):
        if target['status'] not in ('submitted', 'verified', 'unknown', 'submitting'):
            continue
        if not target.get('backup'):
            raise RuntimeError('Missing rollback backup: '+key)
        api = Api(lookup[(target['platform'], target['profile'])])
        try:
            target['status'] = 'rollback_submitting'
            state.put('target', key, target)
            replace(api, target, target['backup'])
            target['status'] = 'rollback_submitted'
            state.put('target', key, target)
        finally:
            api.close()


def report(state):
    rows = [r for _,r in state.rows('target')]
    counts = {s: sum(r['status']==s for r in rows) for s in sorted({r['status'] for r in rows})}
    profiles = state.get('meta', 'profiles', [])
    complete = bool(profiles) and all(state.get('scan', p['platform']+':'+p['ref'], {}).get('complete') for p in profiles)
    output = {'prints_requested': len(state.get('meta','ids',[])), 'prints_found': len({r['print_id'] for r in rows}),
        'catalogues_complete': complete,
        'prints_not_found' if complete else 'prints_not_matched_yet': sorted(set(state.get('meta','ids',[]))-{r['print_id'] for r in rows}),
        'galleries_to_generate': len({(r['print_id'],r['color']) for r in rows}),
        'targets': len(rows), 'by_status': counts, 'scans': dict(state.rows('scan')), 'warnings':state.get('meta','warnings',[])}
    (state.folder/'plan.json').write_text(json.dumps({'summary':output,'targets':rows},ensure_ascii=False,indent=2),encoding='utf-8')
    blocks=[]
    labels = {'female':'Девушки','male':'Мужчины'}
    choices=[]
    for print_id in state.get('meta','ids',[]):
        target = next((r for r in rows if r['print_id']==print_id), {})
        preview = state.get('source_preview',print_id,{})
        picked = state.get('gender',print_id,'')
        options='<option value="">Выберите моделей</option>'+''.join('<option value="'+g+'"'+(' selected' if picked==g else '')+'>'+label+'</option>' for g,label in labels.items())
        photo = target.get('before',[]) or ([preview['image']] if preview.get('image') else [])
        choices.append('<section class="choice"><h2>'+html.escape(print_id)+'</h2>'+('<img loading="lazy" src="'+html.escape(photo[0],quote=True)+'">' if photo else '')+'<p>'+html.escape(target.get('title') or preview.get('title',''))+'</p><select data-print="'+print_id+'">'+options+'</select></section>')
    picker='<h2>Выбор моделей для каждого принта</h2><p>Выбирайте, кто носит футболку. Анализ пола не запускается.</p><div class="tools"><select id="bulk"><option value="female">Девушки</option><option value="male">Мужчины</option></select><button id="fill">Заполнить только пустые</button><button id="export">Скачать выбор в genders.json</button><label>Загрузить выбор <input id="import" type="file" accept=".json"></label><span id="gender-count"></span></div><div id="choices">'+''.join(choices)+'</div>'
    for print_id, r in state.rows('generated'):
        for color, urls in r.get('images',{}).items():
            blocks.append('<section><h2>'+html.escape(print_id+' / '+color)+'</h2><p>'+html.escape(json.dumps(r.get('print_sources',{}).get(color,{}),ensure_ascii=False))+'</p><div>'+''.join('<a href="'+html.escape(u,quote=True)+'" target="_blank"><img loading="lazy" src="'+html.escape(u,quote=True)+'"></a>' for u in urls)+'</div></section>')
    page='<!doctype html><html lang="ru"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1"><title>Замена фото во всех ЛК</title><style>body{font:15px system-ui;margin:20px;background:#f6f4f1;overflow-wrap:anywhere}section{background:white;padding:16px;margin:18px 0}section div,#choices{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(220px,100%),1fr));gap:12px}img{width:100%;height:auto}.choice img{height:260px;object-fit:contain}.tools{display:flex;gap:12px;flex-wrap:wrap}button,select,input{font:inherit;max-width:100%;padding:8px}pre{white-space:pre-wrap}</style><h1>Фото на выбранных моделях</h1><p>Спина пустая; главный кадр спереди. Просмотр не публикует изменения. Картинки грузятся из S3.</p>'+picker+'<h2>Прогресс и готовые кадры</h2><pre>'+html.escape(json.dumps(output,ensure_ascii=False,indent=2))+'</pre>'+''.join(blocks)
    page+='''<script>const inputs=[...document.querySelectorAll('[data-print]')],counter=document.querySelector('#gender-count');function count(){counter.textContent='Выбрано '+inputs.filter(e=>e.value).length+' из '+inputs.length}document.querySelector('#fill').onclick=()=>{for(const e of inputs)if(!e.value)e.value=document.querySelector('#bulk').value;count()};for(const e of inputs)e.onchange=count;document.querySelector('#export').onclick=()=>{const genders=Object.fromEntries(inputs.filter(e=>e.value).map(e=>[e.dataset.print,e.value]));const u=URL.createObjectURL(new Blob([JSON.stringify({genders},null,2)],{type:'application/json'}));const a=document.createElement('a');a.href=u;a.download='genders.json';a.click();setTimeout(()=>URL.revokeObjectURL(u),1000)};document.querySelector('#import').onchange=async e=>{try{let d=JSON.parse(await e.target.files[0].text());d=d.genders||d;for(const x of inputs)if(['female','male'].includes(d[x.dataset.print]))x.value=d[x.dataset.print];count()}catch(e){alert('Не удалось прочитать JSON выбора')}};count();</script></html>'''
    (state.folder/'review.html').write_text(page,encoding='utf-8')
    print(json.dumps(output,ensure_ascii=False,indent=2),flush=True)


def main(argv=None):
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('command',choices=['plan','generate','review','publish','verify','rollback','status'])
    parser.add_argument('--selection',type=Path,default=DEFAULT_SELECTION)
    parser.add_argument('--run',type=Path,default=DEFAULT_RUN)
    parser.add_argument('--profiles-dir',type=Path,default=ROOT/'printflow/data')
    parser.add_argument('--no-extract-missing',action='store_true',help='Fail instead of extracting a missing fabric-specific print')
    parser.add_argument('--gender',choices=['female','male'],help='Exactly one model gender per print')
    parser.add_argument('--genders',type=Path,help='Per-print choices exported from review.html')
    args=parser.parse_args(argv)
    state=State(args.run)
    ids=selected_ids(args.selection)
    frozen=state.get('meta','ids')
    if frozen and frozen!=ids:
        raise ValueError('Selection changed; use a new --run directory')
    state.put('meta','ids',ids)
    source_prints = args.selection.parent.parent/'prints.json'
    if source_prints.exists() and not state.get('meta','previews_loaded'):
        for p in read_json(source_prints).get('prints',[]):
            if p['id'] in ids and p.get('preview'):
                state.put('source_preview',p['id'],{'title':p['title'],'image':Path(p['preview']['file']).as_uri()})
        state.put('meta','previews_loaded',True)
    if not state.get('meta','run_id'):
        import uuid
        state.put('meta','run_id',uuid.uuid4().hex)
    try:
        if args.command in ('status','review'):
            return
        profiles,warnings=load_profiles(args.profiles_dir)
        state.put('meta','warnings',warnings)
        frozen_profiles=state.get('meta','profiles')
        public_profiles=[{'platform':p.platform,'ref':p.ref,'name':p.name} for p in profiles]
        if frozen_profiles and frozen_profiles!=public_profiles:
            raise ValueError('Cabinet list changed; use a new --run directory')
        state.put('meta','profiles',public_profiles)
        if args.command=='plan':
            errors=[]
            for profile in profiles:
                try:
                    scan_profile(state,profile,set(ids))
                except Exception as exc:
                    errors.append(profile.platform+' / '+profile.name+': '+str(exc))
            if errors:
                raise RuntimeError('Incomplete scans: '+'; '.join(errors))
        elif args.command=='generate':
            assert_coverage(state,profiles)
            choices=read_json(args.genders) if args.genders else {}
            choices=choices.get('genders',choices)
            found=sorted({r['print_id'] for _,r in state.rows('target')})
            chosen={p:choices.get(p) or args.gender or state.get('gender',p) for p in found}
            if any(v not in ('female','male') for v in chosen.values()):
                raise ValueError('Choose models in review.html and pass --genders, or supply --gender; no generation started')
            for p,g in chosen.items():
                previous=state.get('generated',p,{})
                if previous and previous.get('model_gender')!=g:
                    raise ValueError('Model choice changed after generation; use a new --run: '+p)
            for p,g in chosen.items():
                state.put('gender',p,g)
            for print_id in found:
                asyncio.run(generate_one(state,print_id,settings(),gender=chosen[print_id],extract_missing=not args.no_extract_missing))
        elif args.command=='publish':
            publish(state,profiles,settings())
        elif args.command=='verify':
            verify(state,profiles)
        elif args.command=='rollback':
            rollback(state,profiles)
    finally:
        report(state)
        state.close()


if __name__=='__main__':
    main()
