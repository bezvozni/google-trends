"""Signals from a DataForSEO Google result page and Google Ads figures; no network."""

import re

# Places where a buyer finds a person: freelance marketplaces and agency directories.
PEOPLE_DOMAINS = (
    'fiverr.com',
    'upwork.com',
    'freelancer.com',
    'peopleperhour.com',
    'toptal.com',
    'guru.com',
    'contra.com',
    'legiit.com',
    'workana.com',
    'truelancer.com',
    'clutch.co',
    'goodfirms.co',
    'designrush.com',
    'sortlist.com',
    'themanifest.com',
    'bark.com',
    'thumbtack.com',
    'yelp.com',
    'agencyspotter.com',
    'superside.com',
)
# Pages that only list jobs or pay: demand for work, not a buyer.
JOB_DOMAINS = (
    'indeed.com',
    'glassdoor.com',
    'ziprecruiter.com',
    'simplyhired.com',
    'salary.com',
    'payscale.com',
    'naukri.com',
    'monster.com',
)
# App stores and well-known generator / editor products.
TOOL_DOMAINS = (
    'apps.apple.com',
    'play.google.com',
    'apps.microsoft.com',
    'chromewebstore.google.com',
    'capcut.com',
    'canva.com',
    'invideo.io',
    'runwayml.com',
    'kapwing.com',
    'veed.io',
    'synthesia.io',
    'heygen.com',
    'pika.art',
    'klingai.com',
    'higgsfield.ai',
    'openai.com',
    'sora.com',
    'deepmind.google',
    'gemini.google.com',
    'lumalabs.ai',
    'flexclip.com',
    'clipchamp.com',
    'descript.com',
    'pictory.ai',
    'vidnoz.com',
    'hailuoai.video',
    'vidu.com',
    'filmora.wondershare.com',
    'wondershare.com',
    'adobe.com',
    'fliki.ai',
    'kling.ai',
    'creatify.ai',
    'arcads.ai',
    'invideo.ai',
    'leonardo.ai',
    'krea.ai',
    'pollo.ai',
    'perchance.org',
    'flow.google.com',
    'labs.google',
    'aistudio.google.com',
    'grok.com',
    'x.ai',
    'veo3.ai',
    'dreamina.capcut.com',
    'opus.pro',
)
# Video, social and forum pages: people talking about the query, neither a seller nor a tool.
MEDIA_DOMAINS = (
    'youtube.com',
    'reddit.com',
    'tiktok.com',
    'instagram.com',
    'facebook.com',
    'quora.com',
    'medium.com',
    'x.com',
    'wikipedia.org',
)
SERVICE_WORDS = re.compile(
    r'\b(agenc(y|ies)|production (company|companies|house|studio)|video production|'
    r'studios?|services?|hire|for hire|freelance(r|rs)?|consult\w*|get a (free )?quote|'
    r'book a (call|demo call)|our (work|clients|team)|portfolio|done[- ]for[- ]you|experts?)\b',
    re.I,
)
TOOL_WORDS = re.compile(
    r'\b(free|generators?|maker|apps?|apk|download|online|no sign[- ]?up|no login|'
    r'text[- ]to[- ]video|image[- ]to[- ]video|try (it )?(now|free)|in seconds|ai tool|editor online)\b',
    re.I,
)
JOB_WORDS = re.compile(r'\b(jobs?|salary|salaries|hiring now|careers?|apply now)\b', re.I)


def on(domain, names):
    domain = (domain or '').lower().removeprefix('www.')
    return any(domain == n or domain.endswith('.' + n) for n in names)


def kind(item):
    """`person`, `tool`, `jobs` or `other` for one organic result or ad."""
    domain = item.get('domain') or ''
    url = (item.get('url') or '').lower()
    text = ' '.join(str(item.get(k) or '') for k in ('title', 'description'))
    if on(domain, PEOPLE_DOMAINS):
        return 'person'
    if on(domain, JOB_DOMAINS) or 'linkedin.com/jobs' in url:
        return 'jobs'
    if on(domain, TOOL_DOMAINS):
        return 'tool'
    if on(domain, MEDIA_DOMAINS):
        return 'other'
    service, tool = bool(SERVICE_WORDS.search(text)), bool(TOOL_WORDS.search(text))
    if service and not tool:
        return 'person'
    if tool and not service:
        return 'tool'
    if JOB_WORDS.search(text):
        return 'jobs'
    return 'other'


SITE_NAMES = {
    'youtube': 'youtube.com',
    'reddit': 'reddit.com',
    'tiktok': 'tiktok.com',
    'instagram': 'instagram.com',
    'facebook': 'facebook.com',
    'linkedin': 'linkedin.com',
    'quora': 'quora.com',
    'medium': 'medium.com',
    'x': 'x.com',
}


def site(item):
    """The result's own domain. Google may hide it behind a google.com/goto redirect (seen in
    DataForSEO answers of 2026-12-09); then the visible breadcrumb or site name tells it."""
    domain = (item.get('domain') or '').lower()
    if domain not in ('google.com', 'www.google.com') or '/goto' not in (item.get('url') or ''):
        return domain
    crumb = (item.get('breadcrumb') or '').split(' ')[0]
    if crumb.startswith(('https://', 'http://')):
        return crumb.split('//', 1)[1].split('/')[0].lower()
    name = (item.get('website_name') or '').split('·')[0].strip().lower()
    return SITE_NAMES.get(name, name)


def ad_text(item):
    extra = item.get('extra') or {}
    return dict(
        domain=site(item),
        url=item.get('url'),
        title=item.get('title'),
        description=item.get('description') or extra.get('description'),
    )


def serp(payload):
    """Organic top 10, ads and page features from a /serp/google/organic/live/advanced answer."""
    task = payload['tasks'][0]
    if task.get('status_code') != 20000:
        raise ValueError(f"task status {task.get('status_code')}: {task.get('status_message')}")
    result = (task.get('result') or [None])[0] or {}
    items = result.get('items') or []
    organic = sorted((i for i in items if i.get('type') == 'organic'), key=lambda i: i.get('rank_group') or 99)[:10]
    ads = [ad_text(i) for i in items if i.get('type') == 'paid']
    return dict(
        keyword=result.get('keyword') or task.get('data', {}).get('keyword'),
        organic=[
            dict(domain=site(i), url=i.get('url'), title=i.get('title'), description=i.get('description'))
            for i in organic
        ],
        ads=ads,
        item_types=sorted(set(result.get('item_types') or [])),
        cost=task.get('cost') or 0.0,
    )


def volumes(payload):
    """keyword -> Google Ads figures from /keywords_data/google_ads/search_volume/live."""
    task = payload['tasks'][0]
    if task.get('status_code') != 20000:
        raise ValueError(f"task status {task.get('status_code')}: {task.get('status_message')}")
    return {
        r['keyword']: {
            k: r.get(k)
            for k in ('search_volume', 'cpc', 'competition_index', 'low_top_of_page_bid', 'high_top_of_page_bid')
        }
        for r in task.get('result') or []
    }


def features(page, ads_figures=None):
    """Numbers for one query; shares are of the organic results actually returned."""
    kinds = [kind(i) for i in page['organic']]
    n = len(kinds) or 1
    ad_kinds = [kind(a) for a in page['ads']]
    f = dict(
        person_share=kinds.count('person') / n,
        tool_share=kinds.count('tool') / n,
        jobs_share=kinds.count('jobs') / n,
        marketplace=sum(on(i['domain'], PEOPLE_DOMAINS) for i in page['organic']),
        ads=len(page['ads']),
        ads_person=ad_kinds.count('person'),
        ads_tool=ad_kinds.count('tool'),
        local_pack=int('local_pack' in page['item_types']),
    )
    f['score'] = f['person_share'] - f['tool_share'] + 0.1 * (f['ads_person'] - f['ads_tool'])
    figures = ads_figures or {}
    for key in ('search_volume', 'cpc', 'competition_index', 'high_top_of_page_bid'):
        f[key] = figures.get(key)
    return f


def auc(pos, neg):
    """Chance that a random positive scores above a random negative (ties count half)."""
    pairs = [(p, q) for p in pos for q in neg if p is not None and q is not None]
    if not pairs:
        return None
    return sum(1.0 if p > q else 0.5 if p == q else 0.0 for p, q in pairs) / len(pairs)
