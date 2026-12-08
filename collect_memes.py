"""영포티 밈 사전: 일일 수집 + AI 요약 파이프라인.

필요한 환경변수
  YOUTUBE_API_KEY, GEMINI_API_KEY, SUPABASE_URL, SUPABASE_SERVICE_KEY
  (선택) NCP_APIGW_API_KEY_ID, NCP_APIGW_API_KEY  -> 없으면 네이버 검증을 건너뜀
  (선택) GEMINI_MODEL  -> 비워두면 내 키로 쓸 수 있는 최신 flash 모델을 자동 선택

의존성: pip install requests python-dotenv
"""
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone

import requests

try:  # 로컬에서는 .env 파일을 읽고, GitHub Actions에서는 Secrets 환경변수를 그대로 사용
    from dotenv import load_dotenv
    load_dotenv()
except ImportError:
    pass

YT_KEY = os.environ["YOUTUBE_API_KEY"]
GEMINI_KEY = os.environ["GEMINI_API_KEY"]
GEMINI_MODEL = os.environ.get("GEMINI_MODEL")  # 비워두면 자동 선택, 한도 초과 시 다른 모델로 자동 전환
SB_URL = os.environ["SUPABASE_URL"].rstrip("/")
SB_KEY = os.environ["SUPABASE_SERVICE_KEY"]
NCP_ID = os.environ.get("NCP_APIGW_API_KEY_ID")
NCP_SECRET = os.environ.get("NCP_APIGW_API_KEY")

KST = timezone(timedelta(hours=9))
YT = "https://www.googleapis.com/youtube/v3"
NAVER_URL = "https://naverapihub.apigw.ntruss.com/search-trend/v1/search"
YOUNG_AGES = ["2", "3", "4"]        # 13~29세
OLD_AGES = ["5", "6", "7", "8"]     # 30~49세
REFERENCE = "날씨"                   # 연령대 간 비교용 기준 검색어
MIN_SHORTS_PER_MEME = 3            # 밈 1개당 확보할 최소 쇼츠 개수

# 브이로그·언박싱·뉴스·일상 리뷰 등 밈과 무관한 포괄 장르/노이즈 필터
NOISE_WORDS = (
    "브이로그", "vlog", "언박싱", "unboxing", "하울", "haul",
    "먹방", "리뷰", "공부법", "루틴", "코디", "메이크업", "뉴스",
    "하이라이트", "예고", "공식mv", "mv", "사건", "사고", "날씨", "중계"
)
MEME_QUERIES = [
    "요즘 유행 밈",
    "10대 밈",
    "20대 밈",
    "틱톡 밈",
    "릴스 유행",
    "쇼츠 챌린지",
    "요즘 드립",
]


def log(msg):
    print(msg, flush=True)


def normalize_key(text):
    return re.sub(r"[\s\W_]+", "", (text or "").lower())


def sb_headers(extra=None):
    headers = {
        "apikey": SB_KEY,
        "Content-Type": "application/json",
    }
    if not SB_KEY.startswith("sb_"):
        headers["Authorization"] = f"Bearer {SB_KEY}"
    if extra:
        headers.update(extra)
    return headers


# ---------- 0. 기존 DB 밈 조회 (중복 방지용) ----------
def fetch_existing_titles():
    try:
        r = requests.get(
            f"{SB_URL}/rest/v1/memes",
            params={"select": "title", "limit": "2000"},
            headers=sb_headers(),
            timeout=30,
        )
        r.raise_for_status()
        rows = r.json()
        return {normalize_key(x.get("title", "")) for x in rows if x.get("title")}
    except Exception as e:
        log(f"[경고] 기존 밈 목록 조회 실패(중복 검사 일부 제한): {e}")
        return set()


# ---------- 1. 유튜브 수집 ----------
def iso_seconds(d):
    m = re.fullmatch(r"PT(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", d)
    h, mi, s = (int(x or 0) for x in m.groups()) if m else (0, 0, 0)
    return h * 3600 + mi * 60 + s


def yt_get(path, **params):
    r = requests.get(f"{YT}/{path}", params={"key": YT_KEY, **params}, timeout=30)
    r.raise_for_status()
    return r.json()


def is_noise_title(title):
    low = (title or "").lower()
    return any(w in low for w in NOISE_WORDS)


def fetch_comments_for_videos(videos):
    for v in videos:
        if v.get("comments"):
            continue
        try:
            c = yt_get(
                "commentThreads",
                part="snippet",
                videoId=v["id"],
                order="relevance",
                maxResults=20,
                textFormat="plainText",
            )
            v["comments"] = [
                x["snippet"]["topLevelComment"]["snippet"]["textDisplay"][:200]
                for x in c.get("items", [])
            ]
        except requests.HTTPError:
            v["comments"] = []


def collect_youtube(max_videos=35):
    ids = []
    since_7d = (datetime.now(timezone.utc) - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for q in MEME_QUERIES:
        try:
            found = yt_get(
                "search", part="id", type="video", videoDuration="short",
                order="viewCount", regionCode="KR", relevanceLanguage="ko",
                publishedAfter=since_7d, q=q, maxResults=20
            )
            ids += [i["id"]["videoId"] for i in found.get("items", [])]
        except requests.HTTPError as e:
            log(f"[경고] 유튜브 검색 실패({q}): {e}")

    try:
        popular = yt_get("videos", part="id", chart="mostPopular", regionCode="KR", maxResults=25)
        ids += [i["id"] for i in popular.get("items", [])]
    except requests.HTTPError as e:
        log(f"[경고] 유튜브 인기급상승 실패: {e}")

    ids = list(dict.fromkeys(ids))[:140]

    videos = []
    for i in range(0, len(ids), 50):
        data = yt_get("videos", part="snippet,contentDetails,statistics", id=",".join(ids[i:i + 50]))
        for v in data.get("items", []):
            title = v["snippet"]["title"]
            if iso_seconds(v["contentDetails"]["duration"]) <= 90 and not is_noise_title(title):
                videos.append({
                    "id": v["id"],
                    "title": title,
                    "url": f"https://www.youtube.com/shorts/{v['id']}",
                    "views": int(v["statistics"].get("viewCount", 0)),
                    "comments": [],
                })

    videos.sort(key=lambda x: x["views"], reverse=True)
    videos = videos[:max_videos]
    fetch_comments_for_videos(videos)
    return videos


def search_shorts_for_keyword(keyword, min_count=MIN_SHORTS_PER_MEME, pool_videos=None, used_ids=None):
    """특정 밈 키워드에 맞는 유튜브 쇼츠를 최소 min_count개 이상 수집."""
    used_ids = used_ids if used_ids is not None else set()
    matched = []
    seen_local = set()
    since_30d = (datetime.now(timezone.utc) - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%SZ")

    def add_video(v):
        vid = v["id"]
        if vid in seen_local:
            return
        seen_local.add(vid)
        matched.append({
            "id": vid,
            "title": v["title"],
            "url": f"https://www.youtube.com/shorts/{vid}",
            "views": v.get("views", 0),
            "comments": v.get("comments", []),
        })

    base_kw = re.sub(r"\([^)]*\)", "", keyword).strip() or keyword
    tokens = [t.lower() for t in {keyword, base_kw} if t.strip()]

    def has_match(text):
        low = (text or "").lower()
        return any(tok in low for tok in tokens)

    if pool_videos:
        for v in pool_videos:
            if has_match(v["title"]) or any(has_match(c) for c in v.get("comments", [])):
                add_video(v)

    candidate_ids = []
    queries = [f"{base_kw} 밈 쇼츠", f"{base_kw} 챌린지 릴스", f"{base_kw} 쇼츠"]
    for use_recent in (True, False):
        if len(matched) + len(candidate_ids) >= min_count * 3:
            break
        for q in queries:
            if len(matched) + len(candidate_ids) >= min_count * 3:
                break
            params = {
                "part": "id",
                "type": "video",
                "videoDuration": "short",
                "order": "viewCount" if use_recent else "relevance",
                "regionCode": "KR",
                "relevanceLanguage": "ko",
                "q": q,
                "maxResults": 10,
            }
            if use_recent:
                params["publishedAfter"] = since_30d
            try:
                res = yt_get("search", **params)
                for item in res.get("items", []):
                    vid = item.get("id", {}).get("videoId")
                    if vid and vid not in seen_local and vid not in candidate_ids:
                        candidate_ids.append(vid)
            except requests.HTTPError as e:
                log(f"  [경고] 키워드 쇼츠 검색 실패({q}): {e}")

    if candidate_ids:
        fetched = []
        for i in range(0, len(candidate_ids), 50):
            batch_ids = candidate_ids[i:i + 50]
            data = yt_get("videos", part="snippet,contentDetails,statistics", id=",".join(batch_ids))
            for v in data.get("items", []):
                title = v["snippet"]["title"]
                if iso_seconds(v["contentDetails"]["duration"]) <= 90 and not is_noise_title(title):
                    fetched.append({
                        "id": v["id"],
                        "title": title,
                        "views": int(v["statistics"].get("viewCount", 0)),
                        "comments": [],
                    })

        kw_first = [v for v in fetched if has_match(v["title"])]
        others = [v for v in fetched if not has_match(v["title"])]
        for v in kw_first + others:
            if len(matched) >= min_count + 2:
                break
            if v["id"] not in used_ids or len(matched) < min_count:
                add_video(v)

    matched.sort(key=lambda x: (1 if x["id"] in used_ids else 0, -x.get("views", 0)))
    for v in matched[:max(min_count, len(matched))]:
        used_ids.add(v["id"])
    return matched


# ---------- 2. 구글 트렌드 (보조 참고용) ----------
def collect_google_trends():
    try:
        r = requests.get("https://trends.google.co.kr/trending/rss?geo=KR", timeout=30)
        r.raise_for_status()
        titles = [i.findtext("title") for i in ET.fromstring(r.content).iter("item") if i.findtext("title")]
        return [t for t in titles if not is_noise_title(t)][:10]
    except Exception as e:
        log(f"[경고] 구글 트렌드 실패: {e}")
        return []


# ---------- 3. Gemini ----------
_MODELS = None
_DEAD = set()


def gemini_models():
    global _MODELS
    if _MODELS is not None:
        return _MODELS
    r = requests.get("https://generativelanguage.googleapis.com/v1beta/models",
                     headers={"x-goog-api-key": GEMINI_KEY}, params={"pageSize": 200}, timeout=30)
    r.raise_for_status()
    skip = ("image", "tts", "live", "audio", "embedding", "thinking", "exp", "robotics", "computer")
    cands = []
    for m in r.json().get("models", []):
        name = m["name"].split("/")[-1]
        if ("generateContent" in m.get("supportedGenerationMethods", [])
                and "flash" in name and not any(x in name for x in skip)):
            ver = tuple(int(x) for x in re.findall(r"\d+", name.split("flash")[0])) or (0,)
            lite = "lite" in name
            cands.append((lite, tuple(-v for v in ver), "preview" in name, name))
    cands.sort()
    _MODELS = ([GEMINI_MODEL] if GEMINI_MODEL else []) + [c[3] for c in cands if c[3] != GEMINI_MODEL]
    if not _MODELS:
        raise RuntimeError("사용 가능한 Gemini 모델을 찾지 못했습니다. 키를 확인해 주세요.")
    log(f"Gemini 모델 순서: {_MODELS[:5]}")
    return _MODELS


def gemini_json(prompt):
    body = {"contents": [{"parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json", "temperature": 0.3}}
    last = ""
    for model in gemini_models():
        if model in _DEAD:
            continue
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
        for attempt in range(3):
            try:
                r = requests.post(url, headers={"x-goog-api-key": GEMINI_KEY}, json=body, timeout=90)
            except (requests.Timeout, requests.ConnectionError):
                log(f"  {model} 응답 지연, 재시도({attempt + 1}/2)")
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code in (500, 502, 503, 504):
                log(f"  {model} {r.status_code}, 재시도({attempt + 1}/2)")
                time.sleep(5 * (attempt + 1))
                continue
            break
        else:
            r = None
        if r is None:
            last = f"{model}: 응답 없음"
            continue
        if r.status_code in (429, 404):
            last = f"{model} {r.status_code}: {r.text[:300]}"
            log(f"  {model} 사용 불가({r.status_code}) -> 다른 모델로 전환")
            _DEAD.add(model)
            continue
        if not r.ok:
            raise RuntimeError(f"Gemini 오류 {model} {r.status_code}: {r.text[:300]}")
        try:
            text = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            out = json.loads(re.sub(r"^```(?:json)?|```$", "", text.strip(), flags=re.M).strip())
        except (KeyError, IndexError, ValueError):
            last = f"{model}: 응답 형식 오류"
            log(f"  {model} 응답 형식 오류 -> 다른 모델로 전환")
            continue
        log(f"  Gemini 사용 모델: {model}")
        return out
    raise RuntimeError(f"모든 Gemini 모델이 실패했습니다. 마지막 오류: {last}")


def extract_keywords(videos, trends, existing_norm_titles):
    lines = [f"- {v['title']} | 댓글: {' / '.join(v['comments'][:6])}" for v in videos]
    existing_sample = ", ".join(sorted(existing_norm_titles)[:80]) or "없음"
    prompt = (
        "너는 현재 한국 10~20대(중고생·대학생·사회초년생) 숏폼(유튜브 쇼츠, 인스타 릴스, 틱톡)에서 "
        "실제로 바이럴 중인 최신 밈·챌린지·신조어/드립·유행 BGM 키워드를 골라내는 큐레이터다.\n"
        "제공된 쇼츠 제목·댓글과 보조 검색어를 바탕으로, 지금 10~20대가 따라 하거나 패러디하거나 "
        "댓글 드립으로 쓰는 '구체적인 밈·챌린지·신조어·음원' 키워드 6~10개를 뽑아라.\n\n"
        "[절대 뽑지 말아야 할 것]\n"
        "- 브이로그, 언박싱, 먹방, 리뷰, 일상, 게임, 코디, 메이크업, 루틴 등 포괄적인 장르/카테고리\n"
        "- 이미 유행이 한참 지나 식상해진 옛날 밈·유행어 (예: 갓생, 폼 미쳤다, 킹받네, 존버, 마라탕후루, 슬릭백 등)\n"
        "- 뉴스/사건/정치/날씨/스포츠 경기 결과, 단순 연예인 본명이나 방송 프로그램명\n"
        f"- 이미 등록된 밈과 겹치는 항목(정규화 기준 참고: {existing_sample})\n\n"
        "[선별 기준]\n"
        "- 최근 숏폼에서 파생·확산된 구체적 명칭·표현·챌린지·음원 밈 우선\n"
        "- 댓글에서 사람들이 밈으로 소비하거나 반응이 활발한 키워드 우선\n"
        "- 검색하기 좋은 깔끔한 키워드 형태(너무 긴 문장이나 이모지 제외)\n\n"
        '출력은 반드시 JSON 문자열 배열만: ["키워드1", "키워드2"]\n\n'
        f"[보조 검색어(참고만 할 것)]\n{', '.join(trends)}\n\n[최근 유튜브 쇼츠]\n" + "\n".join(lines)
    )
    out = gemini_json(prompt)
    cleaned = []
    for k in out:
        if not isinstance(k, str):
            continue
        kw = k.strip()
        if not kw or is_noise_title(kw):
            continue
        if normalize_key(kw) in existing_norm_titles:
            log(f"  [중복 제외] 기존 DB에 이미 있는 밈 후보: '{kw}'")
            continue
        if normalize_key(kw) not in {normalize_key(x) for x in cleaned}:
            cleaned.append(kw)
    return cleaned[:10]


# ---------- 4. 네이버 검증 (선택) ----------
def naver_call(groups, ages, start, end):
    body = {"startDate": start, "endDate": end, "timeUnit": "date", "ages": ages,
            "keywordGroups": [{"groupName": g, "keywords": [g]} for g in groups]}
    r = requests.post(NAVER_URL, json=body, timeout=30, headers={
        "X-NCP-APIGW-API-KEY-ID": NCP_ID, "X-NCP-APIGW-API-KEY": NCP_SECRET,
        "Content-Type": "application/json"})
    r.raise_for_status()
    return {x["title"]: [d["ratio"] for d in x["data"]] for x in r.json()["results"]}


def avg(xs):
    return sum(xs) / len(xs) if xs else 0.0


def naver_verify(keywords):
    """키워드별 {ratio_young_vs_old, trend_status, surge_ratio}."""
    if not (NCP_ID and NCP_SECRET):
        log("[안내] 네이버 키 없음 -> 네이버 검증 생략")
        return {}
    end = datetime.now(KST).date()
    start, end = (end - timedelta(days=30)).isoformat(), end.isoformat()
    result = {}
    for i in range(0, len(keywords), 4):
        batch = keywords[i:i + 4]
        groups = [REFERENCE] + batch
        try:
            young = naver_call(groups, YOUNG_AGES, start, end)
            old = naver_call(groups, OLD_AGES, start, end)
        except Exception as e:
            log(f"[경고] 네이버 호출 실패({batch}): {e}")
            continue
        ref_y, ref_o = avg(young.get(REFERENCE, [])) or 1, avg(old.get(REFERENCE, [])) or 1
        for k in batch:
            y, o = young.get(k, []), old.get(k, [])
            if not y:
                continue
            ny, no = avg(y[-7:]) / ref_y, avg(o[-7:]) / ref_o
            recent_3d = avg(y[-3:])
            prev_14d = avg(y[-17:-3])
            surge = round(recent_3d / prev_14d, 2) if prev_14d > 0 else None

            recent, prev = avg(y[-7:]), avg(y[-14:-7])
            if prev and recent > prev * 1.3:
                status = "떡상 중"
            elif prev and recent < prev * 0.7:
                status = "끝물"
            else:
                status = "절정"
            result[k] = {
                "ratio": round(ny / no, 2) if no else None,
                "trend_status": status,
                "surge_ratio": surge,
            }
    return result


# ---------- 5. 요약 + 저장 ----------
def summarize_all(items):
    blocks = []
    for it in items:
        blocks.append(
            f"### 키워드: {it['keyword']}\n관련 영상 제목/댓글:\n" + "\n".join(it["snippets"][:6])
            + f"\n네이버 지표(참고): {json.dumps(it['naver'], ensure_ascii=False)}")
    prompt = (
        "당신은 40대 직장인 독자에게 요즘 1020 밈을 자연스럽게 설명해주는 에디터입니다.\n"
        "아래 키워드 각각에 대해 JSON 배열로만 답하세요. 키워드 순서와 개수를 그대로 유지하세요.\n\n"
        "[작성 규칙]\n"
        "- '1줄 요약 / 2줄 요약 / 3줄 요약'이나 '뜻: / 유래: / 쓰는 상황:' 같은 항목별 끊어쓰기 포맷은 쓰지 마세요.\n"
        "- 대신 제공된 영상 제목과 댓글 맥락을 바탕으로, 자연스럽고 매끄러운 일반 설명 문단(2~3문장 정도)으로 작성하세요.\n"
        "- 영상 제목이나 댓글에 없는 구체적 설정·물건·규칙(예: 빨간색 물건 선택 같은 추측)은 절대 지어내지 마세요. 불확실한 유래는 '정확한 유래는 불분명합니다'처럼 자연스럽게 언급하세요.\n"
        "- 춤 챌린지 성격이면 어떤 비트/음악에 맞춰 춤을 추는 흐름인지 있는 그대로 설명하세요.\n\n"
        '[{"keyword": "입력한 키워드 그대로", "title": "밈 이름", '
        '"category": "유행어|챌린지|음원|먹거리|기타 중 하나", '
        '"summary": "자연스러운 일반 설명 문단 (줄바꿈 없이 한 문단 또는 자연스러운 문장들로 작성)", '
        '"difficulty": "안전|주의|금지 중 하나 (40대가 쓰면 어색하거나 무례할 위험도)", '
        '"trend_status": "떡상 중|절정|끝물 중 하나"}]\n\n' + "\n\n".join(blocks)
    )
    out = gemini_json(prompt)
    return {o["keyword"]: o for o in out if isinstance(o, dict) and "keyword" in o}


def save(row):
    r = requests.post(
        f"{SB_URL}/rest/v1/memes?on_conflict=title",
        headers=sb_headers({"Prefer": "resolution=merge-duplicates,return=minimal"}),
        json=row,
        timeout=30,
    )
    if not r.ok:
        raise RuntimeError(f"Supabase 저장 실패 {r.status_code}: {r.text[:300]}")


def main():
    existing_norm_titles = fetch_existing_titles()
    log(f"기존 등록 밈 {len(existing_norm_titles)}개 확인")

    videos = collect_youtube()
    log(f"유튜브 쇼츠 {len(videos)}개 수집")
    trends = collect_google_trends()
    log(f"구글 트렌드 {len(trends)}개 수집")
    keywords = extract_keywords(videos, trends, existing_norm_titles)
    log(f"밈 후보: {keywords}")
    naver = naver_verify(keywords)

    # 10~20대 검색 비율(ratio)이 높은 후보를 우선 정렬하되 과도한 하드 컷오프는 피함
    ranked_keywords = sorted(
        keywords,
        key=lambda kw: (
            0 if (naver.get(kw, {}).get("surge_ratio") is None or naver.get(kw, {}).get("surge_ratio") >= 0.5) else 1,
            -(naver.get(kw, {}).get("ratio") or 0.0),
        ),
    )
    log(f"정렬된 선정 키워드({len(ranked_keywords)}개): {ranked_keywords}")

    items, related_by_kw = [], {}
    used_video_ids = set()
    for kw in ranked_keywords:
        related = search_shorts_for_keyword(
            kw,
            min_count=MIN_SHORTS_PER_MEME,
            pool_videos=videos,
            used_ids=used_video_ids,
        )
        if len(related) < MIN_SHORTS_PER_MEME:
            log(f"  [제외] '{kw}' 관련 쇼츠 {len(related)}개 (최소 {MIN_SHORTS_PER_MEME}개 미달)")
            continue
        related_by_kw[kw] = related
        snippets = [f"{v['title']} | {' / '.join(v.get('comments', [])[:4])}" for v in related] or [kw]
        items.append({"keyword": kw, "snippets": snippets, "naver": naver.get(kw, {})})

    if not items:
        log("최소 쇼츠 기준을 충족하는 신규 밈이 없습니다.")
        sys.exit(0)

    summaries = summarize_all(items)
    log(f"요약 완료: {len(summaries)}/{len(items)}개")

    saved = 0
    seen_run_titles = set()
    for it in items:
        kw = it["keyword"]
        info = summaries.get(kw)
        if not info:
            log(f"[경고] '{kw}' 요약 결과 없음")
            continue

        norm_title = normalize_key(info["title"])
        if not norm_title or norm_title in existing_norm_titles or norm_title in seen_run_titles:
            log(f"  [중복 스킵] '{info['title']}' 이미 존재하거나 이번 실행에서 중복됨")
            continue

        try:
            n, related = naver.get(kw, {}), related_by_kw[kw]
            urls = [v["url"] for v in related]
            row = {
                "title": info["title"],
                "category": info["category"],
                "summary": info["summary"],
                "difficulty": info["difficulty"],
                "trend_status": n.get("trend_status") or info["trend_status"],
                "search_ratio_20s_vs_40s": n.get("ratio"),
                "shorts_url": urls[0],
                "shorts_urls": urls,
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            save(row)
            existing_norm_titles.add(norm_title)
            seen_run_titles.add(norm_title)
            saved += 1
            log(f"저장: {row['title']} (쇼츠 {len(urls)}개)")
        except Exception as e:
            log(f"[경고] '{kw}' 저장 실패: {e}")

    log(f"완료: {saved}/{len(items)}개 저장 (모두 is_published=false)")
    if saved == 0:
        sys.exit(1)


if __name__ == "__main__":
    main()
