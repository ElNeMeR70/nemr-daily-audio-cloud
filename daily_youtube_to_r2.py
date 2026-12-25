#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ElNeMeR Cloud Daily Audio Sync (100% Serverless — Zero PC Required)
-------------------------------------------------------------------
- Runs daily via GitHub Actions cron (04:00 UTC / 06:00 AM Cairo).
- Policy: Max 1 NEW video per day per sheikh (published within last 36h in 'new_only' mode).
- If NO new video was published today: sends a Telegram alert asking whether to pull
  an older (archive) video from the channel or wait for a new upload!
- If mode='archive': pulls 1 older unsynced video from the channel.
- Supports manual single-URL mode (YouTube or TikTok) via workflow_dispatch.
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

import boto3
from botocore.config import Config

sys.stdout.reconfigure(encoding='utf-8')

ACCOUNT_ID = os.environ['R2_ACCOUNT_ID'].strip()
ACCESS_KEY = os.environ['R2_ACCESS_KEY_ID'].strip()
SECRET_KEY = os.environ['R2_SECRET_ACCESS_KEY'].strip()
BUCKET = os.environ.get('R2_BUCKET_NAME', 'digital-solutions-media').strip()
PUBLIC_BASE = os.environ.get(
    'R2_PUBLIC_BASE_URL',
    'https://pub-ec0807ba7c30446a840968c856a074b1.r2.dev',
).rstrip('/')

TG_TOKEN = os.environ.get('TELEGRAM_BOT_TOKEN', '').strip()
TG_CHAT = os.environ.get('TELEGRAM_CHAT_ID', '').strip()
ACTIONS_URL = 'https://github.com/ElNeMeR70/nemr-daily-audio-cloud/actions/workflows/daily_sync.yml'

s3 = boto3.client(
    's3',
    endpoint_url=f'https://{ACCOUNT_ID}.r2.cloudflarestorage.com',
    aws_access_key_id=ACCESS_KEY,
    aws_secret_access_key=SECRET_KEY,
    region_name='auto',
    config=Config(connect_timeout=20, read_timeout=180, retries={'max_attempts': 4, 'mode': 'adaptive'}),
)

CHANNELS = {
    'walid': {
        'name': 'الشيخ وليد إسماعيل',
        'handle_url': 'https://www.youtube.com/@waleedismail1',
        'videos_url': 'https://www.youtube.com/@waleedismail1/videos',
    },
    'amgad': {
        'name': 'الشيخ أمجد سمير',
        'handle_url': 'https://www.youtube.com/@amgad_samir',
        'videos_url': 'https://www.youtube.com/@amgad_samir/videos',
    },
}


def send_telegram(text: str):
    if not TG_TOKEN or not TG_CHAT:
        print(f'[TG SKIP - not configured] {text}', flush=True)
        return
    try:
        url = f'https://api.telegram.org/bot{TG_TOKEN}/sendMessage'
        payload = urllib.parse.urlencode({
            'chat_id': TG_CHAT,
            'text': text,
            'disable_web_page_preview': 'true',
        }).encode('utf-8')
        req = urllib.request.Request(url, data=payload, method='POST')
        with urllib.request.urlopen(req, timeout=15) as r:
            print(f'[TG OK] HTTP {r.status}', flush=True)
    except Exception as e:
        print(f'[TG WARN] {e}', flush=True)


def r2_get_json(key: str, default=None):
    try:
        obj = s3.get_object(Bucket=BUCKET, Key=key)
        return json.loads(obj['Body'].read().decode('utf-8'))
    except Exception as e:
        print(f'[WARN] r2_get_json({key}): {e}', flush=True)
        return default


def r2_put_json(key: str, data: dict, cache_sec: int = 300):
    body = json.dumps(data, ensure_ascii=False, separators=(',', ':')).encode('utf-8')
    s3.put_object(
        Bucket=BUCKET,
        Key=key,
        Body=body,
        ContentType='application/json; charset=utf-8',
        CacheControl=f'public, max-age={cache_sec}',
    )
    print(f'[R2 OK] Updated {key} ({len(body)} bytes)', flush=True)


def normalize_ar(text: str) -> str:
    t = re.sub(r'[^\w\u0600-\u06FF]+', ' ', text or '').strip().lower()
    t = re.sub(r'[إأآا]', 'ا', t)
    t = re.sub(r'ى', 'ي', t)
    t = re.sub(r'ة', 'ه', t)
    return re.sub(r'\s+', ' ', t)


def resolve_channel_id(handle_url: str) -> str | None:
    try:
        req = urllib.request.Request(handle_url, headers={'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) Chrome/124.0'})
        html = urllib.request.urlopen(req, timeout=20).read().decode('utf-8', 'ignore')
        m = re.search(r'"externalId":"(UC[a-zA-Z0-9_-]{20,})"', html) or re.search(r'channel_id=(UC[a-zA-Z0-9_-]{20,})', html)
        if m:
            return m.group(1)
    except Exception as e:
        print(f'[WARN] resolve_channel_id({handle_url}): {e}', flush=True)
    return None


def fetch_latest_videos(sheikh_key: str, limit: int = 15):
    cfg = CHANNELS[sheikh_key]
    videos = []
    cid = resolve_channel_id(cfg['handle_url'])
    if cid:
        rss_url = f'https://www.youtube.com/feeds/videos.xml?channel_id={cid}'
        try:
            xml_bytes = urllib.request.urlopen(urllib.request.Request(rss_url, headers={'User-Agent': 'Mozilla/5.0'}), timeout=20).read()
            root = ET.fromstring(xml_bytes)
            ns = {'atom': 'http://www.w3.org/2005/Atom', 'yt': 'http://www.youtube.com/xml/schemas/2015'}
            for entry in root.findall('atom:entry', ns)[:limit]:
                vid_el = entry.find('yt:videoId', ns)
                title_el = entry.find('atom:title', ns)
                pub_el = entry.find('atom:published', ns)
                if vid_el is not None and title_el is not None:
                    vid = vid_el.text.strip()
                    videos.append({
                        'id': vid,
                        'title': title_el.text.strip(),
                        'url': f'https://www.youtube.com/watch?v={vid}',
                        'published': pub_el.text.strip() if pub_el is not None else '',
                    })
            if videos:
                print(f'[RSS OK] {sheikh_key}: fetched {len(videos)} recent videos from {cid}', flush=True)
                return videos
        except Exception as e:
            print(f'[WARN] RSS fetch failed for {sheikh_key}: {e}', flush=True)
    return videos


def is_published_recently(pub_iso: str, hours: int = 36) -> bool:
    if not pub_iso:
        return True
    try:
        dt = datetime.datetime.fromisoformat(pub_iso.replace('Z', '+00:00'))
        age = datetime.datetime.now(datetime.timezone.utc) - dt
        return age.total_seconds() <= hours * 3600
    except Exception:
        return True


def download_and_convert_m4a(video_url: str, work_dir: str):
    cookie_args = []
    cookie_file = os.environ.get('YT_COOKIES_FILE', '').strip()
    if cookie_file and os.path.isfile(cookie_file) and os.path.getsize(cookie_file) > 50:
        cookie_args = ['--cookies', cookie_file]

    meta_cmd = ['yt-dlp', '--no-playlist', '--dump-single-json', *cookie_args, video_url]
    mp = subprocess.run(meta_cmd, capture_output=True, text=True, encoding='utf-8', errors='ignore')
    if mp.returncode != 0:
        err_txt = mp.stderr[-350:]
        if '403' in err_txt or 'Sign in to confirm' in err_txt:
            raise RuntimeError(
                'حظر يوتيوب IP سيرفر GitHub السحابي (HTTP 403). '
                'بوت جهازك (@Audio_Publisher1_bot) سيسحبها تلقائياً من خطك المنزلي، أو اضغط /sync في تيليجرام.'
            )
        raise RuntimeError(f'yt-dlp metadata failed: {err_txt}')
    meta = json.loads(mp.stdout)
    vid = meta['id']
    extractor = (meta.get('extractor_key') or 'youtube').lower()
    prefix_id = 'tt' if 'tiktok' in extractor else 'yt'
    title = (meta.get('title') or f'audio_{vid}').strip()
    duration_sec = int(meta.get('duration') or 0)
    if meta.get('is_live'):
        raise RuntimeError(f'Skipping active live stream: {title}')
    if duration_sec > 0 and duration_sec < 65:
        raise RuntimeError(f'Skipping short clip (<65s): {title} ({duration_sec}s)')

    raw_tpl = os.path.join(work_dir, f'{vid}.%(ext)s')
    dl_cmd = ['yt-dlp', '--no-playlist', '-f', 'bestaudio[ext=m4a]/bestaudio/best', *cookie_args, '-o', raw_tpl, video_url]
    dp = subprocess.run(dl_cmd, capture_output=True, text=True, encoding='utf-8', errors='ignore')
    if dp.returncode != 0:
        raise RuntimeError(f'yt-dlp download failed: {dp.stderr[-350:]}')

    downloaded = [os.path.join(work_dir, f) for f in os.listdir(work_dir) if f.startswith(vid + '.') and not f.endswith('.part')]
    if not downloaded:
        raise RuntimeError(f'Downloaded file not found for {vid}')
    raw_file = downloaded[0]

    m4a_path = os.path.join(work_dir, f'final_{prefix_id}_{vid}.m4a')
    ff_cmd = [
        'ffmpeg', '-hide_banner', '-y', '-i', raw_file,
        '-vn', '-c:a', 'aac', '-b:a', '64k', '-ac', '1', '-ar', '44100', '-movflags', '+faststart',
        m4a_path,
    ]
    fp = subprocess.run(ff_cmd, capture_output=True, text=True, encoding='utf-8', errors='ignore')
    if fp.returncode != 0 or not os.path.exists(m4a_path) or os.path.getsize(m4a_path) < 8192:
        raise RuntimeError(f'ffmpeg convert failed: {fp.stderr[-350:]}')

    size_bytes = os.path.getsize(m4a_path)
    return {'id': f'{prefix_id}_{vid}', 'raw_vid': vid, 'title': title, 'duration_sec': duration_sec, 'size_bytes': size_bytes, 'm4a_path': m4a_path}


def classify_walid(title: str) -> str:
    if any(k in title for k in ['ملحد', 'إلحاد', 'ربوبي', 'لاديني', 'لا ديني', 'علمانية', 'العلمانية']):
        return 'مناظرات الإلحاد والشبهات'
    if any(k in title for k in ['شيعي', 'الشيعة', 'إيران', 'حزب الله', 'النجف', 'الصحابة', 'عائشة', 'الحسين', 'السنة']):
        return 'مناظرات وحوارات الدافع'
    if any(k in title for k in ['مناظرة', 'مواجهة', 'حوار', 'متصل', 'نقاش']):
        return 'حوارات واتصالات مباشرة'
    return 'دروس وتعليقات فكرية'


def classify_amgad(title: str):
    if 'قدوتك' in title or 'مريم' in title or 'آسية' in title:
        series = 'سلسلة قدوتكِ'
    elif 'الفاتحة' in title or 'اهدنا' in title:
        series = 'سلسلة اهدنا تدبر سورة الفاتحة'
    elif 'رياض الصالحين' in title:
        series = 'شرح رياض الصالحين'
    elif 'لازم تتحرر' in title:
        series = 'سلسلة لازم تتحرر'
    elif 'جمعة' in title or 'خطبة' in title:
        series = 'خطب الجمعة المنبرية'
    else:
        series = 'خطب ودروس حصرية'
    return series, ['خطب الجمعة والدروس', 'مواعظ ورقائق']


def sync_sheikh(sheikh_key: str, mode: str = 'new_only', manual_url: str | None = None):
    label = CHANNELS[sheikh_key]['name']
    print(f'\n================ SYNC: {label} (mode={mode}) ================', flush=True)

    if sheikh_key == 'walid':
        cat_key = 'walid_ismail/catalog.json'
        catalog = r2_get_json(cat_key)
        tracks = catalog['tracks']
        existing_ids = {t.get('id', '') for t in tracks}
        existing_titles = {normalize_ar(t.get('title', '')) for t in tracks}
    else:
        cat_key = 'amgad_samir/latest_sermons.json'
        manifest = r2_get_json(cat_key, default={'version': 1, 'total_sermons': 0, 'sermons': []})
        sermons = manifest.get('sermons', [])
        existing_ids = {f'yt_{s.get("youtube_id", "")}' for s in sermons if s.get('youtube_id')} | {s.get('r2_key', '') for s in sermons}
        existing_titles = {normalize_ar(s.get('title', '')) for s in sermons}
        max_id = max([int(s.get('id', 10000)) for s in sermons if str(s.get('id', '')).isdigit()] or [20000])

    candidates = [{'id': '', 'title': '', 'url': manual_url, 'published': ''}] if manual_url else fetch_latest_videos(sheikh_key, limit=15)

    # Filter unsynced candidates
    unsynced = []
    for c in candidates:
        vid = c.get('id', '')
        if vid and (f'yt_{vid}' in existing_ids or f'amgad_samir/yt_{vid}.m4a' in existing_ids):
            continue
        if c.get('title') and normalize_ar(c['title']) in existing_titles:
            continue
        unsynced.append(c)

    if not manual_url and mode == 'new_only':
        recent_unsynced = [c for c in unsynced if is_published_recently(c.get('published', ''), hours=36)]
        if not recent_unsynced:
            next_old = unsynced[0]['title'] if unsynced else 'لا يوجد'
            msg = (
                f'ℹ️ {label}\n'
                f'مافيش فيديو جديد نزل النهاردة على يوتيوب.\n\n'
                f'📌 أقرب فيديو قديم غير مرفوع:\n«{next_old}»\n\n'
                f'تحب أسحب فيديو قديم من القناة ولا نستنى الجديد؟\n'
                f'لسحب فيديو قديم فوراً اضغط Run workflow واختر (archive):\n{ACTIONS_URL}'
            )
            print(f'[NO NEW TODAY] {label} -> Notifying Telegram.', flush=True)
            send_telegram(msg)
            return 0
        unsynced = recent_unsynced

    # Max 1 video per day per sheikh!
    last_err = None
    with tempfile.TemporaryDirectory() as tmp:
        for cand in unsynced:
            try:
                info = download_and_convert_m4a(cand['url'], tmp)
            except Exception as e:
                last_err = str(e)
                print(f'[SKIP/ERR] {cand["url"]}: {e}', flush=True)
                continue

            r2_key = f'walid_ismail/audio/{info["id"]}.m4a' if sheikh_key == 'walid' else f'amgad_samir/{info["id"]}.m4a'
            s3.upload_file(
                info['m4a_path'], BUCKET, r2_key,
                ExtraArgs={'ContentType': 'audio/mp4', 'CacheControl': 'public, max-age=31536000, immutable'},
            )
            if sheikh_key == 'walid':
                tracks.insert(0, {
                    'id': info['id'],
                    'title': info['title'],
                    'category': classify_walid(info['title']),
                    'speaker': 'الشيخ وليد إسماعيل',
                    'episode': None,
                    'audio_url': f'{PUBLIC_BASE}/{r2_key}',
                    'duration_sec': info['duration_sec'],
                    'size_bytes': info['size_bytes'],
                })
                cat_counts = {}
                for t in tracks:
                    cat_counts[t.get('category', 'دروس وتعليقات فكرية')] = cat_counts.get(t.get('category', 'دروس وتعليقات فكرية'), 0) + 1
                catalog['total_tracks'] = len(tracks)
                catalog['updated_at'] = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                catalog['categories'] = [{'name': k, 'count': v} for k, v in sorted(cat_counts.items(), key=lambda x: -x[1])]
                r2_put_json(cat_key, catalog)
                total_now = len(tracks)
            else:
                series, topics = classify_amgad(info['title'])
                max_id += 1
                sermons.insert(0, {
                    'id': max_id,
                    'title': info['title'],
                    'r2_key': r2_key,
                    'size': info['size_bytes'],
                    'duration_ms': info['duration_sec'] * 1000,
                    'series_name': series,
                    'topics': topics,
                    'artwork_url': 'https://i1.sndcdn.com/artworks-wiM2pgTbHEhBOlEF-Dn1RMQ-t500x500.png',
                    'created_at': datetime.datetime.now(datetime.timezone.utc).isoformat(),
                    'playback_count': 1500,
                    'likes_count': 420,
                    'youtube_id': info['raw_vid'],
                })
                manifest['last_updated'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
                manifest['total_sermons'] = len(sermons)
                manifest['sermons'] = sermons
                r2_put_json(cat_key, manifest)
                total_now = len(sermons)

            mb = info['size_bytes'] / (1024 * 1024)
            send_telegram(
                f'✅ تم سحب ورفع صوتية M4A جديدة تلقائياً!\n'
                f'👤 {label}\n'
                f'🎙️ {info["title"]}\n'
                f'📦 الحجم: {mb:.2f} MB | الإجمالي بالتطبيق: {total_now}'
            )
            return 1

    if last_err:
        send_telegram(f'⚠️ تعذر سحب صوتية {label} اليوم من السحابة:\n{last_err[:220]}')
    return 0


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--target', choices=['both', 'walid', 'amgad'], default='both')
    parser.add_argument('--mode', choices=['new_only', 'archive'], default='new_only')
    parser.add_argument('--url', default='')
    args = parser.parse_args()

    manual_url = args.url.strip() or None
    if manual_url and args.target == 'both':
        raise SystemExit('When providing --url, set --target to walid or amgad.')

    added = 0
    if args.target in ('both', 'walid'):
        added += sync_sheikh('walid', mode=args.mode, manual_url=manual_url)
    if args.target in ('both', 'amgad'):
        added += sync_sheikh('amgad', mode=args.mode, manual_url=manual_url)

    # Daily Automatic R2 Server Report to Telegram
    try:
        w_cat = r2_get_json('walid_ismail/catalog.json') or {}
        a_cat = r2_get_json('amgad_samir/latest_sermons.json') or {}
        total_b = 0
        total_f = 0
        for page in s3.get_paginator('list_objects_v2').paginate(Bucket=BUCKET):
            for o in page.get('Contents', []):
                total_b += o.get('Size', 0)
                total_f += 1
        gb = total_b / (1024 ** 3)
        send_telegram(
            f'📊 التقرير اليومي التلقائي لسيرفر Cloudflare R2:\n'
            f'🎙️ وليد إسماعيل: {len(w_cat.get("tracks", []))} صوتية\n'
            f'🕌 أمجد سمير: {len(a_cat.get("sermons", []))} خطبة\n'
            f'💾 المساحة المستهلكة: {gb:.2f} GB / 10 GB ({total_f} ملف)\n'
            f'✨ المضاف اليوم: {added} صوتية جديدة'
        )
    except Exception as e:
        print(f'[WARN] daily report: {e}', flush=True)

    print(f'\n=== CLOUD SYNC COMPLETE: {added} new M4A published ===', flush=True)


if __name__ == '__main__':
    main()
