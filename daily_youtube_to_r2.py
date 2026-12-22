#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ElNeMeR Cloud Daily Audio Sync (100% Serverless — Zero PC Required)
-------------------------------------------------------------------
Automatically fetches the latest sermon/video from YouTube for:
  1) Sheikh Walid Ismail  (@waleedismail1) -> R2 walid_ismail/audio/ + walid_ismail/catalog.json
  2) Sheikh Amgad Samir   (@amgad_samir)   -> R2 amgad_samir/ + amgad_samir/latest_sermons.json

Also supports manual single-URL mode (paste any YouTube URL + choose sheikh).
Converts to crisp M4A (AAC 64kbps Mono + faststart), uploads to Cloudflare R2,
and updates each app's live JSON catalog with zero duplicates.
"""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import tempfile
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

s3 = boto3.client(
    's3',
    endpoint_url=f'https://{ACCOUNT_ID}.r2.cloudflarestorage.com',
    aws_access_key_id=ACCESS_KEY,
    aws_secret_access_key=SECRET_KEY,
    region_name='auto',
    config=Config(
        connect_timeout=20,
        read_timeout=180,
        retries={'max_attempts': 4, 'mode': 'adaptive'},
    ),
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
        req = urllib.request.Request(
            handle_url,
            headers={'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 Chrome/124.0'},
        )
        html = urllib.request.urlopen(req, timeout=20).read().decode('utf-8', 'ignore')
        m = re.search(r'"externalId":"(UC[a-zA-Z0-9_-]{20,})"', html)
        if m:
            return m.group(1)
        m2 = re.search(r'channel_id=(UC[a-zA-Z0-9_-]{20,})', html)
        if m2:
            return m2.group(1)
    except Exception as e:
        print(f'[WARN] resolve_channel_id({handle_url}): {e}', flush=True)
    return None


def fetch_latest_videos(sheikh_key: str, limit: int = 10):
    """Fetch recent videos via YouTube RSS feed first (super fast, no bot check), fallback to yt-dlp."""
    cfg = CHANNELS[sheikh_key]
    videos = []

    cid = resolve_channel_id(cfg['handle_url'])
    if cid:
        rss_url = f'https://www.youtube.com/feeds/videos.xml?channel_id={cid}'
        try:
            req = urllib.request.Request(rss_url, headers={'User-Agent': 'Mozilla/5.0'})
            xml_bytes = urllib.request.urlopen(req, timeout=20).read()
            root = ET.fromstring(xml_bytes)
            ns = {
                'atom': 'http://www.w3.org/2005/Atom',
                'yt': 'http://www.youtube.com/xml/schemas/2015',
            }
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

    # Fallback: yt-dlp flat-playlist
    cmd = [
        'yt-dlp',
        '--flat-playlist',
        '--playlist-end', str(limit),
        '--dump-json',
        cfg['videos_url'],
    ]
    p = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='ignore')
    for line in p.stdout.splitlines():
        try:
            obj = json.loads(line)
            vid = obj.get('id')
            if vid:
                videos.append({
                    'id': vid,
                    'title': (obj.get('title') or '').strip(),
                    'url': f'https://www.youtube.com/watch?v={vid}',
                    'published': '',
                })
        except Exception:
            pass
    print(f'[YT-DLP LIST] {sheikh_key}: fetched {len(videos)} videos', flush=True)
    return videos


def download_and_convert_m4a(video_url: str, work_dir: str):
    """Downloads audio from YouTube with yt-dlp and converts cleanly to AAC 64k Mono M4A (+faststart)."""
    cookie_args = []
    cookie_file = os.environ.get('YT_COOKIES_FILE', '').strip()
    if cookie_file and os.path.isfile(cookie_file) and os.path.getsize(cookie_file) > 50:
        cookie_args = ['--cookies', cookie_file]

    # 1. Get metadata first
    meta_cmd = [
        'yt-dlp',
        '--no-playlist',
        '--dump-single-json',
        *cookie_args,
        video_url,
    ]
    mp = subprocess.run(meta_cmd, capture_output=True, text=True, encoding='utf-8', errors='ignore')
    if mp.returncode != 0:
        raise RuntimeError(f'yt-dlp metadata failed: {mp.stderr[-400:]}')
    meta = json.loads(mp.stdout)
    vid = meta['id']
    title = (meta.get('title') or f'audio_{vid}').strip()
    duration_sec = int(meta.get('duration') or 0)
    is_live = bool(meta.get('is_live'))
    if is_live:
        raise RuntimeError(f'Skipping active live stream: {title}')
    if duration_sec > 0 and duration_sec < 65:
        raise RuntimeError(f'Skipping short clip (<65s): {title} ({duration_sec}s)')

    raw_tpl = os.path.join(work_dir, f'{vid}.%(ext)s')
    dl_cmd = [
        'yt-dlp',
        '--no-playlist',
        '-f', 'bestaudio[ext=m4a]/bestaudio/best',
        *cookie_args,
        '-o', raw_tpl,
        video_url,
    ]
    dp = subprocess.run(dl_cmd, capture_output=True, text=True, encoding='utf-8', errors='ignore')
    if dp.returncode != 0:
        raise RuntimeError(f'yt-dlp download failed: {dp.stderr[-400:]}')

    downloaded = [
        os.path.join(work_dir, f)
        for f in os.listdir(work_dir)
        if f.startswith(vid + '.') and not f.endswith('.part')
    ]
    if not downloaded:
        raise RuntimeError(f'Downloaded file not found for {vid}')
    raw_file = downloaded[0]

    m4a_path = os.path.join(work_dir, f'final_{vid}.m4a')
    ff_cmd = [
        'ffmpeg', '-hide_banner', '-y',
        '-i', raw_file,
        '-vn',
        '-c:a', 'aac',
        '-b:a', '64k',
        '-ac', '1',
        '-ar', '44100',
        '-movflags', '+faststart',
        m4a_path,
    ]
    fp = subprocess.run(ff_cmd, capture_output=True, text=True, encoding='utf-8', errors='ignore')
    if fp.returncode != 0 or not os.path.exists(m4a_path) or os.path.getsize(m4a_path) < 8192:
        raise RuntimeError(f'ffmpeg convert failed: {fp.stderr[-400:]}')

    if duration_sec == 0:
        m = re.search(r'Duration:\s*(\d+):(\d+):(\d+(?:\.\d+)?)', fp.stderr)
        if m:
            duration_sec = int(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + float(m.group(3)))

    size_bytes = os.path.getsize(m4a_path)
    print(f'[M4A OK] {title} | {duration_sec}s | {size_bytes / (1024*1024):.2f} MB', flush=True)
    return {
        'id': vid,
        'title': title,
        'duration_sec': duration_sec,
        'size_bytes': size_bytes,
        'm4a_path': m4a_path,
    }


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
    topics = ['خطب الجمعة والدروس', 'مواعظ ورقائق']
    return series, topics


def sync_walid(manual_url: str | None = None, max_new: int = 1):
    print('\n================ SYNC: SHEIKH WALID ISMAIL ================', flush=True)
    cat_key = 'walid_ismail/catalog.json'
    catalog = r2_get_json(cat_key)
    if not catalog or 'tracks' not in catalog:
        raise RuntimeError('walid_ismail/catalog.json missing on R2!')

    tracks = catalog['tracks']
    existing_ids = {t.get('id', '') for t in tracks}
    existing_titles = {normalize_ar(t.get('title', '')) for t in tracks}

    candidates = [{'id': '', 'title': '', 'url': manual_url}] if manual_url else fetch_latest_videos('walid', limit=12)
    added = 0

    with tempfile.TemporaryDirectory() as tmp:
        for cand in candidates:
            if added >= max_new:
                break
            vid = cand.get('id', '')
            if vid and f'yt_{vid}' in existing_ids:
                print(f'[SKIP] Already synced: yt_{vid} ({cand.get("title")})', flush=True)
                continue
            if cand.get('title') and normalize_ar(cand['title']) in existing_titles:
                print(f'[SKIP] Duplicate title: {cand["title"]}', flush=True)
                continue

            try:
                info = download_and_convert_m4a(cand['url'], tmp)
            except Exception as e:
                print(f'[SKIP/ERR] {cand["url"]}: {e}', flush=True)
                continue

            track_id = f'yt_{info["id"]}'
            if track_id in existing_ids:
                print(f'[SKIP] Already exists: {track_id}', flush=True)
                continue

            r2_key = f'walid_ismail/audio/{track_id}.m4a'
            s3.upload_file(
                info['m4a_path'],
                BUCKET,
                r2_key,
                ExtraArgs={
                    'ContentType': 'audio/mp4',
                    'CacheControl': 'public, max-age=31536000, immutable',
                },
            )
            category = classify_walid(info['title'])
            new_track = {
                'id': track_id,
                'title': info['title'],
                'category': category,
                'speaker': 'الشيخ وليد إسماعيل',
                'episode': None,
                'audio_url': f'{PUBLIC_BASE}/{r2_key}',
                'duration_sec': info['duration_sec'],
                'size_bytes': info['size_bytes'],
            }
            tracks.insert(0, new_track)
            existing_ids.add(track_id)
            existing_titles.add(normalize_ar(info['title']))
            added += 1
            print(f'[ADDED WALID] {track_id} -> {info["title"]}', flush=True)

    if added > 0:
        cat_counts = {}
        for t in tracks:
            c = t.get('category', 'دروس وتعليقات فكرية')
            cat_counts[c] = cat_counts.get(c, 0) + 1
        catalog['total_tracks'] = len(tracks)
        catalog['updated_at'] = datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
        catalog['categories'] = [
            {'name': k, 'count': v}
            for k, v in sorted(cat_counts.items(), key=lambda x: -x[1])
        ]
        r2_put_json(cat_key, catalog, cache_sec=300)
    else:
        print('[INFO] Walid Ismail already up-to-date.', flush=True)
    return added


def sync_amgad(manual_url: str | None = None, max_new: int = 1):
    print('\n================ SYNC: SHEIKH AMGAD SAMIR ================', flush=True)
    manifest_key = 'amgad_samir/latest_sermons.json'
    manifest = r2_get_json(manifest_key, default={'version': 1, 'total_sermons': 0, 'sermons': []})
    sermons = manifest.get('sermons', [])

    existing_yt_ids = {s.get('youtube_id', '') for s in sermons if s.get('youtube_id')}
    existing_keys = {s.get('r2_key', '') for s in sermons}
    existing_titles = {normalize_ar(s.get('title', '')) for s in sermons}
    max_id = max([int(s.get('id', 10000)) for s in sermons if str(s.get('id', '')).isdigit()] or [20000])

    candidates = [{'id': '', 'title': '', 'url': manual_url}] if manual_url else fetch_latest_videos('amgad', limit=12)
    added = 0

    with tempfile.TemporaryDirectory() as tmp:
        for cand in candidates:
            if added >= max_new:
                break
            vid = cand.get('id', '')
            if vid and (vid in existing_yt_ids or f'amgad_samir/yt_{vid}.m4a' in existing_keys):
                print(f'[SKIP] Already synced: yt_{vid} ({cand.get("title")})', flush=True)
                continue
            if cand.get('title') and normalize_ar(cand['title']) in existing_titles:
                print(f'[SKIP] Duplicate title: {cand["title"]}', flush=True)
                continue

            try:
                info = download_and_convert_m4a(cand['url'], tmp)
            except Exception as e:
                print(f'[SKIP/ERR] {cand["url"]}: {e}', flush=True)
                continue

            r2_key = f'amgad_samir/yt_{info["id"]}.m4a'
            if r2_key in existing_keys:
                print(f'[SKIP] Already exists: {r2_key}', flush=True)
                continue

            s3.upload_file(
                info['m4a_path'],
                BUCKET,
                r2_key,
                ExtraArgs={
                    'ContentType': 'audio/mp4',
                    'CacheControl': 'public, max-age=31536000, immutable',
                },
            )
            series, topics = classify_amgad(info['title'])
            max_id += 1
            new_sermon = {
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
                'youtube_id': info['id'],
            }
            sermons.insert(0, new_sermon)
            existing_yt_ids.add(info['id'])
            existing_keys.add(r2_key)
            existing_titles.add(normalize_ar(info['title']))
            added += 1
            print(f'[ADDED AMGAD] {r2_key} -> {info["title"]}', flush=True)

    if added > 0:
        manifest['version'] = manifest.get('version', 1)
        manifest['last_updated'] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        manifest['total_sermons'] = len(sermons)
        manifest['sermons'] = sermons
        r2_put_json(manifest_key, manifest, cache_sec=300)
    else:
        print('[INFO] Amgad Samir already up-to-date.', flush=True)
    return added


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--target', choices=['both', 'walid', 'amgad'], default='both')
    parser.add_argument('--url', default='', help='Optional single YouTube URL')
    parser.add_argument('--max-new', type=int, default=1, help='Max new sermons per sheikh per run')
    args = parser.parse_args()

    manual_url = args.url.strip() or None
    if manual_url and args.target == 'both':
        raise SystemExit('When providing --url, set --target to walid or amgad.')

    total_added = 0
    if args.target in ('both', 'walid'):
        total_added += sync_walid(manual_url=manual_url, max_new=args.max_new)
    if args.target in ('both', 'amgad'):
        total_added += sync_amgad(manual_url=manual_url, max_new=args.max_new)

    print(f'\n=== CLOUD SYNC COMPLETE: {total_added} new M4A track(s) published to Cloudflare R2 ===', flush=True)


if __name__ == '__main__':
    main()
