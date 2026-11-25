"""Render existing color-specific prints through template_mockup, into local storage."""

import argparse
import asyncio
import base64
import hashlib
import html
import io
import json
import random
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from dotenv import dotenv_values
from PIL import Image

from printflow.wb_studio.application.card_files import CardFiles
from printflow.wb_studio.application.template_mockup import FRAME_CANDIDATES, TemplatePipeline
from printflow.wb_studio.config import build_config
from printflow.wb_studio.domain.frame_plan import choose_frames
from printflow.wb_studio.domain.prompts import frame_plan_prompt
from printflow.wb_studio.infrastructure.generation import Generator
from printflow.wb_studio.infrastructure.images import data_url, numbered_photo, on_gray
from printflow.wb_studio.infrastructure.local import LocalStorage, template_storage
from printflow.wb_studio.infrastructure.template_library import BACK_HERO, TemplateLibrary


BILLING_CODES = {'credit_balance_exhausted', 'insufficient_quota', 'billing_hard_limit_reached'}


def billing_rejected(error):
    while error is not None:
        body = getattr(error, 'body', None)
        if isinstance(body, dict):
            detail = body.get('error', body)
            if isinstance(detail, dict) and detail.get('code') in BILLING_CODES:
                return True
        if getattr(error, 'code', None) in BILLING_CODES:
            return True
        if any(f'({code})' in str(error) for code in BILLING_CODES):
            return True
        error = error.__cause__
    return False


class BillingKeys:
    def __init__(self, env, state_path):
        primary = env.get('OPENAI_API_KEY', '')
        reserve = env.get('OPENAI_API_KEY_RESERV', '')
        self.reserve_env = {**env, 'OPENAI_API_KEY': reserve} if reserve and reserve != primary else None
        self.state_path = state_path
        self.identity = hashlib.sha256((primary + '\0' + reserve).encode()).hexdigest()
        saved = json.loads(state_path.read_text(encoding='utf-8')) if state_path.exists() else {}
        self.reserve_active = bool(self.reserve_env and saved.get('key_pair') == self.identity)

    async def call(self, primary, reserve, *args, **kwargs):
        if self.reserve_active:
            return await reserve(*args, **kwargs)
        try:
            return await primary(*args, **kwargs)
        except Exception as error:
            if reserve is None or not billing_rejected(error):
                raise
            if not self.reserve_active:
                temporary = self.state_path.with_suffix('.tmp')
                temporary.write_text(json.dumps({'key_pair': self.identity}), encoding='utf-8')
                temporary.replace(self.state_path)
                self.reserve_active = True
                print('Primary API balance exhausted; switched to reserve', flush=True)
            return await reserve(*args, **kwargs)


class GalleryGenerator(Generator):
    """Retry the identical image edit and keep the rejection budget in the job checkpoint."""

    def __init__(self, env, config, result, save, billing=None):
        super().__init__(env, config)
        self.result = result
        self.save = save
        self.billing = billing
        self.reserve = Generator(billing.reserve_env, config) if billing and billing.reserve_env else None

    async def billed_edit(self, files, prompt, **kwargs):
        if self.billing is None:
            return await super().edit(files, prompt, **kwargs)
        return await self.billing.call(super().edit, self.reserve.edit if self.reserve else None,
                                       files, prompt, **kwargs)

    async def chat_json(self, content, **kwargs):
        if self.billing is None:
            return await super().chat_json(content, **kwargs)
        return await self.billing.call(super().chat_json, self.reserve.chat_json if self.reserve else None,
                                       content, **kwargs)

    async def edit(self, files, prompt, **kwargs):
        if kwargs.get('purpose') != 'frame':
            return await self.billed_edit(files, prompt, **kwargs)
        digest = hashlib.sha256(prompt.encode())
        for name, raw, _ in files:
            digest.update(name.encode())
            digest.update(hashlib.sha256(raw).digest())
        key = digest.hexdigest()
        denied = self.result.setdefault('moderation_denials', {})
        maximum = self.result.get('moderation_attempt_limit', 4)
        while denied.get(key, 0) < maximum:
            count = denied.get(key, 0)
            if count:
                await asyncio.sleep(2 ** count)
            try:
                return await self.billed_edit(files, prompt, **kwargs)
            except Exception as error:
                if 'moderation_blocked' not in str(error):
                    raise
                denied[key] = count + 1
                self.save('moderation_retry' if count + 1 < maximum else 'moderation_blocked', self.result)
                if count + 1 == maximum:
                    raise
        raise ValueError('moderation_blocked: persisted retry limit exhausted')


def mothers_templates(path):
    with sqlite3.connect(path.resolve().as_uri() + '?mode=ro', uri=True) as db:
        records = db.execute("SELECT value FROM state WHERE kind='gender_generated'").fetchall()
    pool = {}
    for (raw,) in records:
        for frame in json.loads(raw).get('template_frames', []):
            if frame.get('gender') != 'female' or not frame.get('source_id') or not frame.get('files'):
                continue
            files = dict(frame['files'])
            sample = files.get('white') or files['black'].replace('/black/', '/white/')
            files.update(white=sample, black=files.get('black') or sample.replace('/white/', '/black/'))
            pool[frame['source_id']] = {**frame, 'files': files}
    return list(pool.values())


async def select_plan(library, female_pool, generator, job, art, slots):
    seed = str(job['design_number'])
    rng = random.Random(seed)
    female = rng.sample([f for f in female_pool if f['draw']], FRAME_CANDIDATES - 2)
    female += rng.sample([f for f in female_pool if not f['draw']], 2)
    male = library.candidates('male', seed, FRAME_CANDIDATES)
    female_photos = await asyncio.gather(*(library.storage.get(f['bucket'], f['files']['white']) for f in female))
    male_photos = await asyncio.gather(*(library.shot(shot, 'white') for shot in male))
    title = job['rows'][0]['title']
    prompt = frame_plan_prompt(4, title) + (
        '\nIMAGE 1 is the existing print, not a template. The numbered photos show candidates. '
        f'Indexes 0–{len(female)-1} are female and the remaining indexes are male. '
        'Choose audience male or female by who would wear the print, not who it mentions. '
        'Include audience in the JSON. All four selected photos must be for that audience, '
        'with three clear front views and exactly one back, never first.'
    )
    content = [{"type": "text", "text": prompt},
               {"type": "image_url", "image_url": {"url": data_url(on_gray(art)), "detail": "high"}}]
    for index, photo in enumerate([*female_photos, *male_photos]):
        content.append({"type": "image_url", "image_url": {
            "url": data_url(numbered_photo(photo, index)), "detail": "low"}})
    async with slots:
        answer = await generator.chat_json(content, model=generator.analysis_model, retries=False, purpose='frame_plan')
    gender = answer.get('audience')
    if gender not in ('female', 'male'):
        raise ValueError('Model did not select a single audience')
    offset = 0 if gender == 'female' else len(female)
    count = len(female) if gender == 'female' else len(male)
    backs = ({i for i, f in enumerate(female) if not f['draw']} if gender == 'female' else
             {i for i, s in enumerate(male) if s.slot == 4 or (s.slot == 1 and s.series in BACK_HERO['male'])})
    allowed = range(offset, offset + count)
    photos = [{**p, 'index': p['index'] - offset} for p in answer.get('photos', [])
              if isinstance(p, dict) and type(p.get('index')) is int and p['index'] in allowed
              and p['index'] - offset not in backs]
    photos += [{'index': i, 'view': 'back', 'chest_clear': False} for i in sorted(backs)]
    order = [i - offset for i in answer.get('order', []) if type(i) is int and i in allowed]
    chosen = choose_frames({'photos': photos, 'order': order}, 4, count)
    if not chosen or sum(not item['draw'] for item in chosen) != 1:
        raise ValueError('No valid plan with three front frames and one back for the selected audience')
    plan = []
    for index, item in enumerate(chosen):
        candidate = item['index']
        if gender == 'female':
            frame = female[candidate]
            if frame['draw'] != item['draw']:
                raise ValueError('Selected view disagrees with the mothers template bank')
            plan.append({**frame, 'series': 10000 + index, 'slot': 1 if item['draw'] else 4})
        else:
            shot = male[candidate]
            plan.append({'gender': gender, 'series': shot.series, 'slot': shot.slot, 'draw': item['draw']})
    return gender, plan, str(answer.get('reason', ''))[:300]


async def render(job, source, output, storage, env, slots, female_pool, dry_run=False, retry_moderated=False, billing=None):
    rows = {row['color']: row for row in job['rows']}
    config = build_config(rows, 'template_mockup', 1)
    config.update(template_regular_fit=True, template_mix_required=True)
    design = job['design_number']
    folder = output / str(design)
    checkpoint = folder / 'result.json'
    result = json.loads(checkpoint.read_text(encoding='utf-8')) if checkpoint.exists() else {}
    if result.get('ready') and not dry_run:
        return result
    if result.get('stage') == 'moderation_blocked' and not (dry_run or retry_moderated):
        raise ValueError('Previously rejected by image moderation')
    if result and (result.get('planning') != 'audience-and-frames-v1' or result['config'] != config):
        raise ValueError('Planning or configuration changed; use a separate output directory')
    result.update(config=config, planning='audience-and-frames-v1',
                  text={'title': next(iter(rows.values()))['title']})

    def save(stage, value):
        folder.mkdir(parents=True, exist_ok=True)
        value['stage'] = stage
        temporary = checkpoint.with_suffix('.tmp')
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding='utf-8')
        temporary.replace(checkpoint)

    arts = {color: source / row['id'] / 'print-reference.png' for color, row in rows.items()}
    missing = [str(path) for path in arts.values() if not path.is_file()]
    if missing:
        raise FileNotFoundError('Missing existing color-specific print: ' + ', '.join(missing))
    if dry_run:
        return {'design': design, 'colors': config['colors'], 'mothers_templates': len(female_pool)}

    library = TemplateLibrary.from_env(storage, env)
    if result.get('stage') == 'moderation_blocked' and 'moderation_denials' not in result:
        result['moderation_attempt_limit'] = 3  # The legacy runner had already sent the first request.
        save('moderation_retry', result)
    generator = GalleryGenerator(env, config, result, save, billing)
    if 'template_frames' not in result:
        art = arts.get('white') or arts['black']
        gender, plan, reason = await select_plan(library, female_pool, generator, job, art.read_bytes(), slots)
        result.update(audience=gender, template_frames=plan, frame_plan_reason=reason)
        save('frames_planned', result)
    gender = result['audience']
    if gender == 'female':
        await library.register_frozen_plan(result['template_frames'], gender, config['colors'])

    files = CardFiles(LocalStorage(output / 'files'), {key: key for key in ('prints', 'mockups', 'temporary')},
                      str(design), result, save)
    for color, art in arts.items():
        await files.put('prints', f'prints/{color}.png', art.read_bytes())
    cards = SimpleNamespace(env=env, templates=library, photo_slots=slots,
                            with_photo_timeout=lambda request: asyncio.wait_for(request, 1350))
    pipeline_job = SimpleNamespace(design_number=0, payload={
        'config': config, 'source': {'url': f'existing-print-{gender}-v2'},
    })
    try:
        await TemplatePipeline(cards, pipeline_job, generator, files).gallery({'audience': gender})
    except Exception as error:
        if 'moderation_blocked' in str(error):
            save('moderation_blocked', result)
        raise
    if any(len(result.get('images', {}).get(color, [])) != config['photos_per_color'] for color in rows):
        raise RuntimeError('Incomplete gallery')
    result['ready'] = True
    save('ready_for_review', result)
    return result


def review(jobs, source, output):
    def preview(path):
        with Image.open(path) as photo:
            photo.thumbnail((360, 480))
            buffer = io.BytesIO()
            photo.convert('RGB').save(buffer, 'WEBP', quality=76)
        return 'data:image/webp;base64,' + base64.b64encode(buffer.getvalue()).decode('ascii')

    sections = []
    for job in jobs:
        design = job['design_number']
        checkpoint = output / str(design) / 'result.json'
        result = json.loads(checkpoint.read_text(encoding='utf-8')) if checkpoint.exists() else {}
        if not result.get('ready'):
            continue
        for row in job['rows']:
            shots = []
            for index in range(1, 7):
                generated = output / 'files/mockups/printflow-wb' / str(design) / row['color'] / f'{index:02}.jpg'
                original = source / row['id'] / f'before-{index:02}.jpg'
                before = f'<img loading="lazy" alt="Было" src="{preview(original)}">' if original.exists() else ''
                shots.append(f'<figure><figcaption>Кадр {index}</figcaption>{before}'
                             f'<img loading="lazy" alt="Стало" src="{preview(generated)}"></figure>')
            gender = {'male': 'Мужские шаблоны', 'female': 'Женские шаблоны'}.get(result.get('audience'), '')
            reason = html.escape(result.get('frame_plan_reason', ''))
            sections.append(f'<article><h2>{html.escape(row["id"])} · {gender}</h2><p>{reason}</p><div class="grid">'
                            + ''.join(shots) + '</div></article>')
    output.mkdir(parents=True, exist_ok=True)
    path = output / 'review-portable.html'
    temporary = path.with_suffix('.tmp')
    temporary.write_text('''<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Template Mockup — проверка</title>
<style>body{font:16px system-ui;margin:20px}article{margin-bottom:24px;content-visibility:auto;contain-intrinsic-size:auto 720px}
.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(145px,100%),1fr));gap:12px}
figure{margin:0;min-width:0}img{display:block;width:100%;height:auto;margin:4px 0}h2{font-size:17px}</style>
<h1>Футболки на новых шаблонах</h1><p>В каждом кадре исходное фото сверху, результат снизу.</p>'''
                         + ''.join(sections) + '</html>', encoding='utf-8')
    temporary.replace(path)
    print(f'{len(sections)} galleries in {path.resolve()}', flush=True)


async def main(args):
    jobs = json.loads(args.manifest.read_text(encoding='utf-8-sig'))
    jobs = [job for job in jobs if job['design_number'] in args.design] if args.design else jobs
    if not jobs or (args.design and len(jobs) != len(set(args.design))):
        raise ValueError('No matching designs or an unknown design was requested')
    if args.report:
        review(jobs, args.source, args.output)
        return
    env = {key: value for key, value in dotenv_values(args.env).items() if value is not None}
    billing = BillingKeys(env, args.output.parent / 'generation-billing-state.json')
    storage = template_storage(env)
    female_pool = mothers_templates(args.mothers_state)
    if len({f['files']['white'].split('/')[1] for f in female_pool}) != len(female_pool):
        raise ValueError('The mothers template pool contains duplicate series')
    slots = asyncio.Semaphore(args.concurrency)
    queue = iter(jobs)
    failures = []

    async def consume():
        for job in queue:
            design = job['design_number']
            try:
                result = await render(job, args.source, args.output, storage, env, slots,
                                      female_pool, args.preflight, args.retry_moderated, billing)
                print(json.dumps(result if args.preflight else {'design': design, 'audience': result['audience'],
                                                                 'status': 'ready_for_review'},
                                 ensure_ascii=False), flush=True)
            except Exception as error:
                failures.append(design)
                print(f'{design}: {type(error).__name__}: {error}', flush=True)
                if billing_rejected(error):
                    raise

    try:
        await asyncio.gather(*(consume() for _ in range(min(len(jobs), max(1, args.concurrency // 2)))))
    finally:
        if not args.preflight and not args.skip_report:
            review(jobs, args.source, args.output)
    if failures:
        raise SystemExit(1)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ('manifest', 'source', 'output'):
        parser.add_argument(f'--{name}', type=Path, required=True)
    parser.add_argument('--env', type=Path, default=Path('.env'))
    parser.add_argument('--mothers-state', type=Path,
                        default=Path('outputs/mama-batch125-regular-20261123/state-before-male-mixed.db'))
    parser.add_argument('--design', type=int, action='append')
    parser.add_argument('--preflight', action='store_true')
    parser.add_argument('--report', action='store_true')
    parser.add_argument('--skip-report', action='store_true')
    parser.add_argument('--retry-moderated', action='store_true')
    parser.add_argument('--concurrency', type=int, choices=range(1, 41), default=2)
    asyncio.run(main(parser.parse_args()))
