#!/usr/bin/env python3
"""Accounting briefing prototype. Uses Responses API + web_search, no third-party Python packages.
Manual testing first; scheduled runs are enabled by editing the workflow later.
"""
import argparse
import datetime as dt
import html
import json
import os
import pathlib
import re
import sys
import urllib.error
import urllib.request
import urllib.parse
import time
import email.utils
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from zoneinfo import ZoneInfo

ROOT = pathlib.Path(__file__).resolve().parent
TZ = ZoneInfo('Asia/Seoul')
API = 'https://api.openai.com/v1/responses'
CATEGORIES = {'fss': '금융감독원 일일 브리핑', 'ifrs': 'K-IFRS·내부회계 일일 브리핑', 'security': '보안시장 주간 동향'}


def most_recent_ifrs_post_date(today):
    """Look at *published* IFRS entries; tolerate missing/invalid history safely."""
    posts_path = ROOT / 'posts.json'
    try:
        posts = json.loads(posts_path.read_text(encoding='utf-8'))
    except FileNotFoundError:
        return None
    except (OSError, ValueError, json.JSONDecodeError):
        print('IFRS_WINDOW_WARNING: unable to read posts.json; using default window', flush=True)
        return None
    if not isinstance(posts, list):
        return None
    dates = []
    for post in posts:
        if not isinstance(post, dict) or post.get('category') != 'ifrs':
            continue
        try:
            day = dt.date.fromisoformat(str(post.get('date', '')))
        except ValueError:
            continue
        if day < today:
            dates.append(day)
    return max(dates) if dates else None

def time_range(kind, now):
    if kind == 'ifrs':
        # On Monday include Friday through Sunday. On other days use yesterday.
        # If a successful report was not published recently, catch up on missed days,
        # capped at seven days to avoid unbounded, expensive historical searches.
        today = now.date()
        end_date = today - dt.timedelta(days=1)
        baseline_days = 3 if today.weekday() == 0 else 1
        start_date = today - dt.timedelta(days=baseline_days)
        last_post = most_recent_ifrs_post_date(today)
        if last_post is not None:
            gap_start = last_post + dt.timedelta(days=1)
            if gap_start < start_date:
                earliest = end_date - dt.timedelta(days=6)
                start_date = max(gap_start, earliest)
        print(f'IFRS_WINDOW: mode={"monday-weekend" if today.weekday() == 0 else "daily"}, '
              f'last_post={last_post.isoformat() if last_post else "none"}, '
              f'catchup={start_date.isoformat()}..{end_date.isoformat()}', flush=True)
        return start_date.isoformat(), end_date.isoformat()
    if kind == 'fss':
        # Keep existing seven-day catch-up until official FSS API is connected.
        yesterday = now.date() - dt.timedelta(days=1)
        return (yesterday - dt.timedelta(days=6)).isoformat(), yesterday.isoformat()
    monday = now.date() - dt.timedelta(days=now.weekday() + 7)
    return monday.isoformat(), (monday + dt.timedelta(days=6)).isoformat()


def instructions(kind, start, end):
    prefix = f'한국시간 기준 검색대상기간: {start} ~ {end}. 이 기간에 공식 발표된 자료만 포함하고 더 오래된 발표는 넣지 마라. 원문의 실제 발표일을 확인하라. 금융감독원 브리핑은 기존대로 최근 7일을 검색하며 이미 게시된 원문은 중복 제외한다.\\n'
    if kind == 'fss':
        domain = '금융감독원 공식 보도자료를 우선 확인. 모든 보도자료 중 회계·감사·공시·감리·내부회계 관련 자료를 우선 배치하고, 그 외 중요한 금융감독원 발표도 누락하지 않도록 한다.'
    elif kind == 'ifrs':
        domain = ('검색을 하나의 광범위한 질의에 의존하지 말고 아래 공식 출처를 기관별로 별도 검색하라: '
                  '① 한국회계기준원 kasb.or.kr(회계기준 제·개정·공개초안·보도자료), '
                  '② 금융위원회 fsc.go.kr 및 금융감독원 fss.or.kr(회계·감리·공시·내부회계 감독), '
                  '③ IFRS Foundation ifrs.org(기준서 발표·IASB 프로젝트), '
                  '④ 한국공인회계사회 kicpa.or.kr(공식 감사·내부회계 발표). '
                  '각 기관별로 검색대상기간의 공지·보도자료가 실제 게시됐는지 확인하라. '
                  'K-IFRS 1118, 1115, 1002, 1116, 연결내부회계 및 ITGC 실무 관련 신규 발표를 우선 분석하라. '
                  '기존 기준서 설명이나 이전 발표를 어제 발표한 것으로 오인하지 마라. '
                  '기관 공식 발표일과 기준서 효력발생일을 엄격히 구분하고, 대상기간 발표일을 증명하지 못하면 포함하지 마라.')
    else:
        domain = '국내외 CCTV/IP카메라, VMS/NVR, AI 영상분석, VSaaS, 출입통제, 이미지센서, 입찰/RFP, 규제 및 경쟁사(Axis, Hanwha Vision, Hikvision, Dahua, i-PRO, Genetec, Milestone) 동향을 확인하고 제조사 관점의 시사점을 분석한다.'
    if kind == 'ifrs':
        domain += (
            ' 분석 품질 기준(필수): 원문 발표일과 시행일/적용시점을 명확하게 구분하라. '
            '최종 개정·시행 중인지, 공개초안·의견조회·행정예고·보도자료인지 상태를 명시하라. '
            '각 항목 summary는 ①무엇이 공식 발표됐는지 ②변경 전후의 차이가 원문에 명확한 경우 그 차이 '
            '③시행 시기·대상·경과규정(원문에 있는 경우)을 담은 구체적인 사실 3~5문장으로 작성하라. '
            'implication은 ①영향받는 기업/부서/프로세스 ②회계정책·재무제표·주석·결산·연결·내부회계 설계/운영평가 '
            '중 직접 관련되는 부분 ③권장 점검 문서와 증빙(통제기술서, RCM, IPE, 평가조서, 결산체크리스트 등) '
            '④실제 검토 일정 또는 확인해야 할 결정사항을 3~5문장으로 작성하라. '
            '내부회계관리제도는 설계/운영, 중간/기말 평가, 변경통제, ITGC와 업무통제, MRC, IPE를 구분하라. '
            '준거기준이나 법적 의무를 원문이 뒷받침하지 않으면 단정하지 마라. '
            '회계·감사·내부회계 실무에 구체적 영향을 주지 않는 일반 금융시장·소비자보호·은행 영업 뉴스는 제외하라. '
            '회계 기준서 해설, IFRS 1118, 재고자산, 수익인식, 종속기업 손상/환입은 실제 새 발표가 있는 경우에만 다뤄라. '
            '출처에서 확인되지 않은 조문번호, 위반금액, 시행일, 제재 결과, 통제 의무를 만들어내지 마라. '
            '보도자료의 의견이나 계획을 법령 개정 확정으로 표현하지 마라. '
            '검증되지 않은 부분은 특정 주장을 새로 만들지 말고 \'원문에서 확인되지 않습니다\'라고 명시하라. '
            '항목 수보다 근거와 구체성을 우선하라. 동일 사안의 여러 기관 재배포는 원문 기준 한 항목만 수록하라. '
        )
    return (prefix + domain + '\n웹 검색을 사용해 실제 원문 링크를 찾아라. 출처가 없는 문서는 절대 생성하지 마라. 불확실한 내용은 제외하라. '
            '동일 사건 중복 제거. 대상기간에 근거 있는 자료가 없다면 items를 빈 배열로 반환하라. '
            '출처 웹 주소는 실제 원문 URL을 그대로 사용하라. 현재 운영 목적은 시험용 자동 브리핑이다. '
            '반드시 JSON 객체만 반환하고 마크다운 코드펜스를 사용하지 마라. '
            '스키마: {"title":"한국어 브리핑 제목","summary":"두 문장 이내 전체 요약",'
            '"items":[{"title":"제목","date":"YYYY-MM-DD","summary":"사실 요약 2~4문장",'
            '"implication":"실무 영향 및 검토 사항","url":"https://공식출처-원문"}]}.'
            '품질 우선, 검증된 자료가 있으면 1~10건으로 정리하고 미확인 자료를 억지로 채우지 않는다. ''반드시 모든 문장을 정중한 보고서 문체(~습니다, ~합니다, ~입니다)로 종결하라. 해라체(~다, ~한다, ~했다, ~필요가 있다)로 끝내지 마라. ''summary와 implication에는 출처 도메인, URL, 마크다운 링크를 삽입하지 마라. 링크는 url 필드에만 넣어라.')


def request_ai(kind, start, end, extra_instructions=None):
    key = os.getenv('OPENAI_API_KEY')
    if not key:
        raise RuntimeError('OPENAI_API_KEY secret is missing')
    data = {'model': os.getenv('OPENAI_MODEL', 'gpt-6.1-sol'),
            'tools': [{'type': 'web_search', **({'filters': {'allowed_domains': ['fss.or.kr']}} if kind == 'fss' else {})}],
            'include': ['web_search_call.action.sources'],
            'tool_choice': 'auto',
            'input': extra_instructions if extra_instructions is not None else instructions(kind, start, end),
            'max_output_tokens': 6500}
    req = urllib.request.Request(API, data=json.dumps(data, ensure_ascii=False).encode(),
        headers={'Authorization': f'Bearer {key}', 'Content-Type': 'application/json'}, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            payload = json.load(r)
    except urllib.error.HTTPError as e:
        # Do not log Authorization header, key, or complete response body.
        raise RuntimeError(f'OpenAI API request failed (HTTP {e.code}); check model access, balance and permissions') from e
    if payload.get('status') not in ('completed', None):
        raise RuntimeError(f"API status: {payload.get('status')}; publishing stopped")
    pieces = [x.get('text','') for message in payload.get('output',[]) if message.get('type')=='message'
              for x in message.get('content',[]) if x.get('type') == 'output_text']
    text = '\n'.join(pieces).strip()
    if text.startswith('```'):
        text = re.sub(r'^```(?:json)?\s*|\s*```$', '', text, flags=re.I).strip()
    try:
        result = json.loads(text)
    except json.JSONDecodeError as e:
        raise RuntimeError('AI response was not valid JSON; no files published') from e
    if not isinstance(result, dict) or not isinstance(result.get('items'), list):
        raise RuntimeError('AI response has unexpected structure; no files published')
    # AI-generated URLs alone are insufficient: compare with sources actually consulted by the web tool.
    cited = set()
    for entry in payload.get('output', []):
        if entry.get('type') == 'web_search_call':
            action = entry.get('action') or {}
            for source in action.get('sources') or []:
                if isinstance(source, dict) and source.get('url'):
                    cited.add(source['url'])
        if entry.get('type') == 'message':
            for content in entry.get('content') or []:
                for annotation in content.get('annotations') or []:
                    if annotation.get('type') == 'url_citation' and annotation.get('url'):
                        cited.add(annotation['url'])
    if not cited:
        raise RuntimeError('Web search returned no traceable cited source URLs; no publication')
    result['_cited_urls'] = cited
    return result



# Sources verified against the official institutions' published webpages.
IFRS_FSC_FEEDS = {
    '금융위원회 보도자료': 'https://www.fsc.go.kr/about/fsc_bbs_rss/?fid=0111',
    '금융위원회 보도설명자료': 'https://www.fsc.go.kr/about/fsc_bbs_rss/?fid=0112',
}
IFRS_KASB_BOARD = 'https://www.kasb.or.kr/front/board/comm020List.do'
IFRS_KASB_DETAIL = 'https://www.kasb.or.kr/front/board/comm020View.do?seq={seq}'
IFRS_RELEVANCE = re.compile(
    r'회계|감사|재무제표|재무보고|공시|감리|증선위|내부통제|내부회계|K-?IFRS|IASB|IFRS|'
    r'기업회계기준|질의회신|손상차손|수익인식|연결재무제표|회계감사|감사인|외부감사|분식|'
    r'회계처리|재무정보|재무공시|감사보고서|감사품질|IFRS\s*18|K-?IFRS\s*1118', re.I)


def ifrs_fetch(url, tries=2, timeout=9):
    """Best-effort official fetch. Never treats a failed fetch as 'no news'."""
    for attempt in range(1, tries + 1):
        try:
            req = urllib.request.Request(url, headers={
                'User-Agent': 'Mozilla/5.0 (compatible; AccountingBriefing/1.0)',
                'Accept': 'application/xml, application/rss+xml, text/html, */*'})
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = resp.read(1_500_000)
                charset = resp.headers.get_content_charset() or 'utf-8'
                return data.decode(charset, errors='replace')
        except (OSError, ValueError, UnicodeError) as e:
            print(f'IFRS_DIRECT_RETRY: {urllib.parse.urlsplit(url).hostname} attempt={attempt}/{tries} error={type(e).__name__}', flush=True)
            if attempt < tries:
                time.sleep(1)
    return None


def ifrs_rss_date(value):
    value = (value or '').strip()
    try:
        if len(value) >= 10 and re.match(r'^\d{4}-\d\d-\d\d', value):
            return dt.date.fromisoformat(value[:10]).isoformat()
        parsed = email.utils.parsedate_to_datetime(value)
        if parsed:
            return parsed.astimezone(TZ).date().isoformat() if parsed.tzinfo else parsed.date().isoformat()
    except (ValueError, TypeError, OverflowError):
        pass
    return None


def ifrs_rss_candidates(xml_text, start, end):
    """RSS entries with a verifiable publication date and original HTTPS link."""
    root = ET.fromstring(xml_text)
    out = []
    for node in root.findall('.//item'):
        title = (node.findtext('title') or '').strip()
        url = (node.findtext('link') or '').strip()
        date = ifrs_rss_date(node.findtext('pubDate') or node.findtext('date'))
        if not (date and start <= date <= end and IFRS_RELEVANCE.search(title)):
            continue
        host = (urllib.parse.urlsplit(url).hostname or '').lower()
        if url.startswith('https://') and host in ('fsc.go.kr','www.fsc.go.kr'):
            out.append({'title': title, 'date': date, 'url': url, 'source': '금융위원회'})
    return out


class IFRSPlainText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
    def handle_data(self, data):
        self.parts.append(data)


def ifrs_plain(markup):
    parser = IFRSPlainText()
    parser.feed(markup)
    return ' '.join(' '.join(parser.parts).split())


def ifrs_kasb_candidates(markup, start, end, fetcher=ifrs_fetch):
    """Only accept KASB press releases after checking each detail page's own date."""
    out = []
    for row in re.findall(r'<tr\b[^>]*>(.*?)</tr>', markup, re.I | re.S)[:35]:
        plain = ifrs_plain(row)
        date_match = re.search(r'(?<!\d)(20\d\d-\d\d-\d\d)(?!\d)', plain)
        seq_match = re.match(r'\s*(\d{2,6})\b', plain)
        if not (date_match and seq_match and start <= date_match.group(1) <= end):
            continue
        if not IFRS_RELEVANCE.search(plain):
            continue
        url = IFRS_KASB_DETAIL.format(seq=seq_match.group(1))
        detail = fetcher(url)
        if not detail:
            continue
        detail_text = ifrs_plain(detail)
        # Confirm the same date in the actual official detail page.
        if not re.search(r'등록일\s*[:|]?\s*' + re.escape(date_match.group(1)), detail_text):
            continue
        title_match = re.search(r'\[(?:보도자료|보도참고자료)\][^\n]{5,150}', plain)
        title = title_match.group(0).split('다운로드')[0].strip() if title_match else plain[:130]
        out.append({'title': title[:150], 'date': date_match.group(1), 'url': url,
                    'source': '한국회계기준원'})
    return out


def ifrs_official_candidates(start, end):
    """Inspect actual official listings before asking web-search AI for context."""
    out, ok = [], 0
    for label, url in IFRS_FSC_FEEDS.items():
        body = ifrs_fetch(url)
        if body is None:
            print(f'IFRS_DIRECT: {label} unavailable', flush=True)
            continue
        try:
            entries = ifrs_rss_candidates(body, start, end)
        except ET.ParseError:
            print(f'IFRS_DIRECT: {label} invalid RSS payload', flush=True)
            continue
        ok += 1
        out.extend(entries)
        print(f'IFRS_DIRECT: {label} reachable, candidates={len(entries)}', flush=True)
    board = ifrs_fetch(IFRS_KASB_BOARD)
    if board is not None:
        ok += 1
        entries = ifrs_kasb_candidates(board, start, end)
        out.extend(entries)
        print(f'IFRS_DIRECT: 한국회계기준원 reachable, verified_details={len(entries)}', flush=True)
    else:
        print('IFRS_DIRECT: 한국회계기준원 unavailable', flush=True)
    uniq = {normalize_url(row['url']): row for row in out}
    print(f'IFRS_DIRECT_SUMMARY: sources_ok={ok}/3, dated_relevant={len(uniq)}', flush=True)
    return list(uniq.values()), ok


def request_ifrs_with_agency_fallback(start, end):
    """Official direct listing first; AI agency searches remain a strict fallback.

    Direct-source URLs are independently verified before being accepted as cited.
    Nothing is published unless check_url also confirms reachability.
    """
    direct, reachable_count = ifrs_official_candidates(start, end)
    if direct:
        # Model must work from explicit original documents. Do not invent dates.
        supplied = '\n'.join(f'- {row["date"]} | {row["source"]} | {row["title"]} | {row["url"]}' for row in direct[:15])
        prompt = (
            instructions('ifrs', start, end) +
            '\n다음은 공식기관 목록/RSS에서 직접 확인된 신규 발표 후보입니다. '
            '각 URL의 실제 원문을 웹 검색으로 확인하고 업무 관련성이 확인된 항목만 포함하세요. '
            '아래 제공된 URL이 아닌 다른 주소를 해당 후보의 원문으로 대체하지 마세요. '
            '목록의 날짜는 RSS/기관 게시물 표시일로서, 상세 원문의 실제 발표일과 다를 수 있습니다. '
            '본문 확인 없이 기준서 번호·시행일·적용대상을 추측하지 마세요.\n' + supplied)
        print(f'IFRS_DIRECT_REVIEW: {len(direct)} official dated candidate(s) forwarded to AI', flush=True)
        result = request_ai('ifrs', start, end, extra_instructions=prompt)
        # Direct candidate URLs are *not* automatically accepted if their article
        # cannot be reached during final validation; this only supplies citation provenance.
        result['_cited_urls'].update(row['url'] for row in direct)
        if result.get('items'):
            print(f'IFRS_DIRECT_REVIEW: AI returned {len(result["items"])} candidate(s)', flush=True)
            return result
    print('IFRS_SEARCH: starting independent official-agency web searches', flush=True)
    first = request_ai('ifrs', start, end)
    if first.get('items'):
        print(f'IFRS_SEARCH: primary returned {len(first["items"])} candidate(s)', flush=True)
        if direct:
            first['_cited_urls'].update(row['url'] for row in direct)
        return first
    print('IFRS_SEARCH: primary returned 0; running 2 targeted official-agency rescans', flush=True)
    agency_queries = [
        ('KASB_FSC_FSS', 'site:kasb.or.kr 및 site:fsc.go.kr 및 site:fss.or.kr 에서 회계기준 제개정, 증선위, 내부회계관리제도, 회계감리, 회계처리 위반 제재, 질의회신 관련 조회 기간 내 공식 자료를 각각 검색하라.'),
        ('IFRS_KICPA', 'site:ifrs.org 및 site:kicpa.or.kr 에서 IFRS 개정, IASB 발표, 외부감사 및 내부회계 공식 보도자료를 기관별로 검색하라.'),
    ]
    combined, urls = [], set(first.get('_cited_urls', set()))
    urls.update(row['url'] for row in direct)
    for label, focus in agency_queries:
        prompt = (instructions('ifrs', start, end) + '\n' + focus +
                  '\n발표일을 공식 원문에서 확인한 해당 기간 자료만 반환하라. 확인되지 않으면 빈 items를 반환하라.')
        result = request_ai('ifrs', start, end, extra_instructions=prompt)
        print(f'IFRS_SEARCH: {label} returned {len(result["items"])} candidate(s)', flush=True)
        combined.extend(result.get('items', []))
        urls.update(result.get('_cited_urls', set()))
    uniq = {}
    for item in combined:
        if isinstance(item, dict):
            key = (str(item.get('url','')), str(item.get('date','')))
            uniq.setdefault(key, item)
    print(f'IFRS_SEARCH: total {len(uniq)} unique candidate(s) after targeted rescans', flush=True)
    return {'title': 'K-IFRS·내부회계 일일 브리핑',
            'summary': ('공식기관의 신규 발표와 회계·내부회계 실무 영향을 분석했습니다.' if uniq else
                        '공식기관 조회 및 검색에서 검증 가능한 대상기간 신규 자료를 확인하지 못했습니다.'),
            'items': list(uniq.values()), '_cited_urls': urls}


def normalize_url(url):
    parts = urllib.parse.urlsplit(url)
    return (parts.scheme.lower(), (parts.hostname or '').lower(), parts.path.rstrip('/'), parts.query)


def check_url(url, kind, cited):
    try:
        parts = urllib.parse.urlsplit(url)
        host = (parts.hostname or '').lower()
        if parts.scheme != 'https' or not host or parts.username or parts.password or parts.port not in (None, 443):
            return False
        if kind == 'fss' and host != 'fss.or.kr' and not host.endswith('.fss.or.kr'):
            return False
        # Model must point to a URL actually surfaced by the web-search result.
        if normalize_url(url) not in {normalize_url(u) for u in cited}:
            return False
        req = urllib.request.Request(url, headers={'User-Agent':'Mozilla/5.0 (compatible; BriefingVerifier/1.0)'})
        with urllib.request.urlopen(req, timeout=12) as resp:
            final = urllib.parse.urlsplit(resp.geturl())
            final_host = (final.hostname or '').lower()
            if kind == 'fss' and final_host != 'fss.or.kr' and not final_host.endswith('.fss.or.kr'):
                return False
            mime = resp.headers.get('Content-Type','').lower()
            return 200 <= resp.status < 300 and ('text/html' in mime or 'application/pdf' in mime or 'application/octet-stream' in mime)
    except (ValueError, OSError, urllib.error.URLError):
        return False


def clean_items(items, start, end, kind, cited):
    usable, seen = [], set()
    for x in items:
        if not isinstance(x, dict):
            continue
        title, date, url = str(x.get('title','')).strip(), str(x.get('date','')).strip(), str(x.get('url','')).strip()
        if not (title and start <= date <= end and url.startswith('https://')):
            continue
        if any(ch in url for ch in '<>"\\') or ' ' in url:
            continue
        if url in seen or not check_url(url, kind, cited):
            continue
        seen.add(url)
        usable.append({k: str(x.get(k, '')).strip() for k in ('title','date','summary','implication','url')})
    return usable



# Restrict changes to sentence endings. Never change document titles, URLs or HTML attributes.
SENTENCE_ENDINGS = [
    ("해야 한다", "해야 합니다"),
    ("할 필요가 있다", "할 필요가 있습니다"),
    ("할 수 있다", "할 수 있습니다"),
    ("할 수 없다", "할 수 없습니다"),
    ("것으로 보인다", "것으로 보입니다"),
    ("필요가 있다", "필요가 있습니다"),
    ("필요가 없다", "필요가 없습니다"),
    ("않는다", "않습니다"),
    ("있다", "있습니다"),
    ("없다", "없습니다"),
    ("된다", "됩니다"),
    ("한다", "합니다"),
    ("이다", "입니다"),
    ("였다", "였습니다"),
    ("됐다", "됐습니다"),
    ("했다", "했습니다"),
    ("혔다", "혔습니다"),
    ("았다", "았습니다"),
    ("었다", "었습니다"),
    ("냈다", "냈습니다"),
    ("졌다", "졌습니다"),
    ("쳤다", "쳤습니다"),
    ("났다", "났습니다"),
    ("봤다", "봤습니다"),
    ("갔다", "갔습니다"),
]
def formalize(text):
    """Conservative, non-AI plain-style to polite style conversion."""
    value=str(text or "")
    # Only convert explicit declarative sentence endings.
    for old, new in SENTENCE_ENDINGS:
        value = re.sub(re.escape(old)+r'(?=\s*(?:[.!?]|$))', new, value)
    return value

def display_text(value):
    """Remove duplicated inline source links; the separate 원문 확인 button retains the URL."""
    value = str(value or '')
    value = re.sub(r'\s*\([^()\n]{1,100}\)\(https?://[^\s)]+\)', '', value)
    value = re.sub(r'\s*\(https?://[^\s)]+\)', '', value)
    value = re.sub(r'\s*https?://[^\s<>()]+', '', value)
    return formalize(re.sub(r'[ \t]{2,}', ' ', value).strip())


def page(kind, title, date, start, end, intro, items):
    rows = []
    for idx, x in enumerate(items, 1):
        rows.append(f'<article><div class="kicker">{idx:02} · {html.escape(x["date"])}</div>'
                    f'<h2>{html.escape(x["title"])}</h2>'
                    f'<p>{html.escape(display_text(x["summary"]))}</p>'
                    f'<div class="impact"><div class="impact-title">실무 영향 및 검토사항</div><p>{html.escape(display_text(x["implication"]))}</p></div>'
                    f'<a href="{html.escape(x["url"], quote=True)}" rel="noopener noreferrer" target="_blank">원문 확인 ↗</a></article>')
    body = '\n'.join(rows) if rows else '<article><h2>해당 기간에 확인된 신규 주요 자료가 없습니다.</h2><p>검색·수집 범위 내 결과이며 기관의 전체 발표 부재를 의미하지는 않습니다.</p></article>'
    return f'''<!doctype html><html lang="ko"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>{html.escape(title)}</title><style>:root{{--green:#0099A8;--green-deep:#007985;--orange:#FDB914;--gray:#808080;--line:#DFE9EA}}body{{font-family:system-ui,'Noto Sans KR',sans-serif;background:#f6f9f9;color:#20363c;margin:0;line-height:1.75}}main{{max-width:850px;margin:auto;padding:34px 20px 70px}}a{{color:#007985}}header{{position:sticky;top:0;z-index:100;border-top:5px solid var(--green);border-bottom:1px solid var(--line);background:rgba(255,255,255,.97);backdrop-filter:blur(6px);padding:14px 20px;box-shadow:0 2px 12px rgba(16,45,50,.05)}}header>div{{max-width:850px;margin:auto;display:flex;align-items:center;min-height:34px}}.kicker{{color:var(--green);font-size:12px;font-weight:800;letter-spacing:1px}}h1{{font-size:clamp(26px,4vw,38px);line-height:1.28}}article{{background:#fff;border:1px solid #e1ecee;border-radius:14px;padding:25px;margin:16px 0}}article h2{{font-size:20px;margin:8px 0}}.impact{{background:#F2F4F5;border:1px solid #E4E8E9;border-radius:10px;padding:16px 18px;margin:18px 0}}.impact-title{{font-size:13px;font-weight:800;color:#007985;margin-bottom:7px}}.impact p{{margin:0}}.meta{{color:var(--gray)}}.notice{{border-left:4px solid var(--orange);background:white;padding:12px 18px;color:#566}}.back{{display:inline-flex;align-items:center;gap:6px;text-decoration:none;font-weight:800;color:#0b636c}}.back:hover{{text-decoration:underline}}@media(max-width:600px){{header{{padding:12px 16px}}main{{padding:24px 16px 56px}}article{{padding:18px}}}}</style></head><body>
<header><div><a class="back" href="../index.html">← 회계 및 내부회계 AI브리핑</a></div></header><main><div class="kicker">{html.escape(CATEGORIES[kind])}</div>
<h1>{html.escape(title)}</h1><p class="meta">대상기간 {start} ~ {end} · 작성일 {date}</p><p>{html.escape(display_text(intro))}</p><div class="notice">AI가 공개자료를 바탕으로 작성한 요약입니다. 중요한 회계·법률 판단은 원문 및 전문가 검토가 필요합니다.</div>{body}</main></body></html>'''

def save(kind, now, start, end, result):
    items = clean_items(result['items'], start, end, kind, result.get('_cited_urls', set()))
    print(f'Validation: AI returned {len(result["items"])} candidate(s), {len(result.get("_cited_urls", []))} cited URL(s), {len(items)} passed.', flush=True)
    # Never publish a 'no news' article when we cannot prove coverage was complete.
    if not items:
        if kind == 'ifrs':
            print(f'NO_VERIFIED_ITEMS: no verified IFRS announcements in {start}..{end}; leaving website unchanged. This does not prove no announcements existed.', flush=True)
            return
        raise RuntimeError('SOURCE_UNAVAILABLE: no verified sources in the search window. This is not proof that no press releases were published; no publication.')
    # Do not re-publish previously published original source URLs.
    prior_urls = set()
    for old_page in (ROOT / 'briefings').glob(f'{kind}-*.html'):
        try:
            old_html = old_page.read_text(encoding='utf-8')
            prior_urls.update(html.unescape(u) for u in re.findall(r'href="(https://[^"]+)"', old_html))
        except OSError:
            pass
    before = len(items)
    items = [item for item in items if item['url'] not in prior_urls]
    print(f'Deduplication: removed {before-len(items)} already-published source(s).', flush=True)
    if not items:
        print('NO_NEW_ITEMS: verified sources were already published; leaving website unchanged.', flush=True)
        return
    title = f'{CATEGORIES[kind]} | {now.date().isoformat()}' if kind in ('fss','ifrs') else f'{CATEGORIES[kind]} | {start}~{end}'
    summary = formalize(str(result.get('summary', '')).strip())[:280]
    slug = f'{kind}-{now.date().isoformat()}'
    url = f'briefings/{slug}.html'
    posts_file = ROOT/'posts.json'
    try:
        posts = json.loads(posts_file.read_text(encoding='utf-8'))
        if not isinstance(posts, list):
            raise ValueError('not array')
    except FileNotFoundError:
        posts = []
    except (json.JSONDecodeError, ValueError) as e:
        raise RuntimeError('posts.json invalid; refusing overwrite') from e
    dst = ROOT / url
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text(page(kind, title, now.date().isoformat(), start, end, summary, items), encoding='utf-8')
    posts = [p for p in posts if p.get('url') != url]
    posts.append({'category':kind,'date':now.date().isoformat(),'title':title,'summary':summary,'url':url})
    posts.sort(key=lambda p:p.get('date',''),reverse=True)
    posts_file.write_text(json.dumps(posts, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    print(f'Created {url}: {len(items)} cited, HTTPS-reachable items. Publication dates/content still require editorial checking.')


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--kind', choices=[*CATEGORIES, 'weekly'], required=True)
    args = parser.parse_args()
    now = dt.datetime.now(TZ)
    kinds = ['ifrs','security'] if args.kind == 'weekly' else [args.kind]
    for kind in kinds:
        start,end = time_range(kind,now)
        print(f'Generating {kind}: {start} to {end}')
        result = request_ifrs_with_agency_fallback(start,end) if kind == 'ifrs' else request_ai(kind,start,end)
        save(kind,now,start,end,result)

if __name__ == '__main__':
    try:
        main()
    except Exception as e:
        print(f'ERROR: {e}', file=sys.stderr)
        sys.exit(1)
