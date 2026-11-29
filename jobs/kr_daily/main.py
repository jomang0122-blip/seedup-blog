# -*- coding: utf-8 -*-
"""
SeedUP 국내증시 데일리 자동 발행 파이프라인
실행: python jobs/kr_daily/main.py [--dry-run] [--date YYYYMMDD] [--force]
"""
import argparse
import io
import json
import sys
from datetime import datetime
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding="utf-8", errors="replace")

from dotenv import load_dotenv
load_dotenv()

from data_collector import collect_all
from ai_writer import generate_post, insert_breadth_block, insert_stock_prices
from shared.utils import (
    DISCLAIMER, md_to_html, apply_color_spans,
    fetch_naver_index_trading_value_today, record_trading_value_snapshot,
    record_breadth_snapshot,
)
from shared.validator import validate_post, apply_corrections, apply_structural_fixes, assert_market_keywords, assert_structure_complete, assert_no_english_holiday_name, strip_ungrounded_dart_section
from shared.blog_publisher import publish_post, check_today_post

REPO_ROOT = Path(__file__).parent.parent.parent
LOG_DIR  = REPO_ROOT / "logs"
LOG_DIR.mkdir(exist_ok=True)


def log(msg: str):
    ts = datetime.now().strftime("%H:%M:%S")
    print(f"[{ts}] {msg}")


def save_log(data: dict, post: dict, result: dict, validation_issues: list = None):
    date_str = data.get("date", datetime.today().strftime("%Y-%m-%d")).replace("-", "")
    log_file = LOG_DIR / f"kr_daily_{date_str}.json"
    record = {
        "date": data.get("date"),
        "published_at": datetime.now().isoformat(),
        "title": post["title"],
        "search_description": post.get("search_description", ""),
        "url": result.get("url", ""),
        "char_count": post["char_count"],
        "kospi_close": data.get("kospi", {}).get("close"),
        "kospi_change_pct": data.get("kospi", {}).get("change_pct"),
        "validation_issues": validation_issues or [],
    }
    log_file.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    log(f"로그 저장: {log_file.name}")


def is_trading_day(date_str: str) -> bool:
    """오늘(또는 지정일)이 국내 증시 거래일인지 판정.

    ⚠️ 2026-08-31 실사고: 예전엔 fdr.DataReader("KS11")로 그날 실제 거래
    데이터가 있는지 확인하는 방식이었는데, 이게 KRX를 직접 부르는 게 아니라
    제3자(FinanceData)가 GitHub에 관리하는 캐시 파일을 읽는 구조였다. 그
    관리자가 당일 데이터를 아직 안 올리면 정상 거래일도 "데이터 없음"으로
    오판됐다(실제로 정상 거래일인 8/31에 그 캐시가 8/28에서 멈춰있어 휴장으로
    오판, 잘못된 휴장 안내 초안이 만들어짐). 외부 데이터 가용성에 의존하지
    않도록, 요일·공휴일 캘린더만으로 순수 계산하는 방식으로 교체했다 —
    실제 거래 데이터를 조회하지 않으므로 이런 종류의 캐시 지연에 원천적으로
    영향받지 않는다.
    """
    import datetime as _dt
    import holidays

    if not date_str:
        target_date = _dt.date.today()
    elif isinstance(date_str, str):
        clean_str = date_str.replace("-", "")
        target_date = _dt.datetime.strptime(clean_str, "%Y%m%d").date()
    else:
        target_date = date_str

    # 1. 주말 체크 (토요일: 5, 일요일: 6)
    if target_date.weekday() >= 5:
        return False

    # 2. 한국 법정 공휴일 체크
    kr_holidays = holidays.KR(years=target_date.year)
    if target_date in kr_holidays:
        return False

    # 3. 근로자의 날(5/1) — holidays.KR()에는 법정공휴일만 있고 근로자의 날은
    #    없어서(법정공휴일이 아님) 별도 체크 필요. KRX는 이날 휴장한다.
    if target_date.month == 5 and target_date.day == 1:
        return False

    # 4. KRX 정기 특수 휴장일 (12월 31일 납회일)
    if target_date.month == 12 and target_date.day == 31:
        return False

    return True


def _verify_trading_today_live() -> bool | None:
    """네이버 실시간 지수 API로 '오늘 실제로 거래가 있었는지' 교차 확인.

    is_trading_day()는 순수 달력 계산이라 외부 데이터 지연엔 안전하지만,
    "holidays 라이브러리가 아직 모르는 신규 지정 임시공휴일"처럼 달력 판단
    자체가 틀릴 수 있는 드문 경우까지는 못 잡는다(2026-09-01 총괄 논의).
    네이버의 실시간 값(localTradedAt)을 오늘 날짜와 대조해 이 틈을 보완한다.

    조회 자체가 실패하면(네트워크 등) None을 반환해 "확인 불가"로 처리하고,
    이 경우 판정을 막지 않는다 — 교차검증은 어디까지나 보조 신호이지, 그
    자체가 새로운 단일 장애점이 되면 안 된다(2026-08-31 실사고와 같은 함정
    반복 방지)."""
    try:
        import requests
        resp = requests.get(
            "https://m.stock.naver.com/api/index/KOSPI/basic",
            headers={"User-Agent": "Mozilla/5.0"}, timeout=10,
        )
        traded_at = resp.json().get("localTradedAt", "")
        today_str = datetime.today().strftime("%Y-%m-%d")
        return traded_at[:10] == today_str
    except Exception:
        return None


_WD_KR = ["월", "화", "수", "목", "금", "토", "일"]


def _kr_holiday_name(d) -> str:
    """휴장 사유 이름 조회 — 실제 휴장 판정은 is_trading_day()가 담당.

    language='ko'를 명시하지 않으면 holidays 라이브러리가 실행 환경(로컬 vs
    GitHub Actions 러너)의 로케일에 따라 영문 이름을 반환하는 경우가 있다
    (2026-08-17 실사고: "Alternative holiday for Liberation Day"가 반환되어
    assert_no_english_holiday_name()이 발행을 막고 크래시함 — 안전장치는
    의도대로 작동했으나 애초에 한글을 강제하는 게 근본 해결책)."""
    try:
        import holidays as _hol
        name = _hol.KR(years=d.year, language="ko").get(d)
        if name:
            return name
    except Exception:
        pass
    if d.month == 5 and d.day == 1:
        return "근로자의 날"
    if d.month == 12 and d.day == 31:
        return "연말 휴장일"
    return "임시 휴장"


def _next_kr_open(d):
    """다음 국내 증시 개장 예상일 — 주말·공휴일·근로자의날·연말휴장 건너뜀."""
    from datetime import timedelta
    try:
        import holidays as _hol
        kr = _hol.KR(years=[d.year, d.year + 1])
    except Exception:
        kr = {}
    nd = d + timedelta(days=1)
    while nd.weekday() >= 5 or nd in kr or (nd.month, nd.day) in [(5, 1), (12, 31)]:
        nd += timedelta(days=1)
    return nd


def _last_kr_index_snapshot():
    """직전 거래일 KOSPI/KOSDAQ 종가·등락률.

    2026-09-10: FDR 지수 데이터가 09-08부터 멈춰 네이버로 교체했다. 예전 구조
    그대로 뒀다면 다음 휴장일 안내의 "직전 거래일 요약" 표에 09-07 값이 실린
    채 발행됐을 것이다 — 휴장 안내는 몇 달에 한 번만 타는 경로라 사고가 나도
    한참 뒤에야 발견된다(교훈 B071).

    등락률은 직접 계산하지 않고 네이버가 준 값을 그대로 쓴다.
    """
    from shared.utils import fetch_naver_index_history
    rows = []
    last_date = None
    for index, name in [("KOSPI", "KOSPI"), ("KOSDAQ", "KOSDAQ")]:
        try:
            hist = fetch_naver_index_history(index, days=5)
            if hist:
                last = hist[-1]
                rows.append((name, last["close"], last["change_pct"]))
                last_date = datetime.strptime(last["date"], "%Y-%m-%d").date()
        except Exception as e:
            print(f"  [경고] {name} 직전 거래일 조회 실패: {e}")
            continue
    return rows, last_date


def build_kr_holiday_post(today_d) -> dict:
    """국내 증시 휴장 안내 포스팅 — AI 없이 Python 템플릿 (환각 원천 차단)."""
    reason = _kr_holiday_name(today_d)
    next_open = _next_kr_open(today_d)

    def _md(d):
        return f"{d.month}월 {d.day}일({_WD_KR[d.weekday()]})"

    date_kor = f"{str(today_d.year)[2:]}년 {today_d.month}월 {today_d.day}일"
    title = f"[{date_kor} 국내증시 휴장] {reason} 휴장 안내"

    rows, last_date = _last_kr_index_snapshot()
    index_rows = "\n".join(
        f"| {name} | {close:,.2f} | {pct:+.2f}% |" for name, close, pct in rows
    )
    last_date_str = _md(last_date) if last_date else "직전 거래일"

    md_body = f"""📌 **오늘 국내증시 핵심**
오늘({_md(today_d)}) 국내 증시는 {reason}로 휴장합니다. 다음 개장은 {_md(next_open)}이며, 데일리 시황은 개장일 오후에 다시 찾아뵙겠습니다.

### 📅 휴장 안내

| 구분 | 내용 |
|------|------|
| 휴장일 | {_md(today_d)} |
| 휴장 사유 | {reason} |
| 다음 개장일 | {_md(next_open)} |
| 다음 데일리 시황 | {_md(next_open)} 오후 발행 예정 |

### 📊 직전 거래일 요약 ({last_date_str} 마감)

| 지수 | 종가 | 등락률 |
|------|------|--------|
{index_rows}

휴장일에는 새로운 거래 데이터가 없어 시황 분석을 생략합니다. 편안한 휴일 보내세요!"""

    content = apply_color_spans(md_to_html(md_body)) + "\n" + DISCLAIMER
    return {
        "title": title,
        "content": content,
        "char_count": len(content),
        "labels": ["국내증시", "데일리", "휴장", "시황"],
    }


def run(dry_run: bool = False, date: str = None, force: bool = False):
    from shared.utils import publish_paused
    _pause = publish_paused("kr_daily")
    if _pause and not force:
        log(f"[일시 중단] kr_daily 발행 중단 상태 — 사유: {_pause} (data/publish_pause.json). 글 생성·발행 없이 정상 종료")
        return
    log("=" * 50)
    log(f"SeedUP 국내증시 데일리  {'[DRY-RUN]' if dry_run else '[LIVE]'}")
    log("=" * 50)

    if date is None:
        today = datetime.today().strftime("%Y%m%d")
        calendar_trading = is_trading_day(today)
        live_trading = None if force else _verify_trading_today_live()

        if not calendar_trading:
            today_d = datetime.today().date()
            if today_d.weekday() >= 5:
                log(f"  오늘({today})은 주말입니다 — 발행 생략")
                sys.exit(0)

            if not force and live_trading is True:
                log(f"  [오류] 달력상 휴장({_kr_holiday_name(today_d)})으로 판정됐는데, 네이버 실시간"
                    " 데이터는 오늘 거래 중으로 나옵니다 — 공휴일 라이브러리 오류 가능성. 확신 없이"
                    " 휴장 안내를 자동 발행하지 않고 중단 (--force로 강제 진행 가능)")
                sys.exit(1)

            log(f"  오늘({today})은 휴장일 — 휴장 안내 발행 모드")
            post = build_kr_holiday_post(today_d)
            assert_no_english_holiday_name(post["title"] + post["content"])
            log(f"  제목: {post['title']}")

            if dry_run:
                log("▶ [DRY-RUN] 발행 생략 — 미리보기")
                print(f"\n제목: {post['title']}\n\n{post['content'][:500]}...(이하 생략)")
                return

            if not force:
                try:
                    kst_today = datetime.today().strftime("%Y-%m-%d")
                    existing = check_today_post(kst_today, label_filter="국내증시 휴장]")
                    if existing:
                        log(f"  오늘 휴장 안내 이미 발행됨 — 생략: {existing['url']}")
                        sys.exit(0)
                except Exception as e:
                    log(f"  [경고] 중복 체크 실패 (발행은 계속): {e}")

            try:
                result = publish_post(
                    title=post["title"], content=post["content"],
                    labels=post["labels"], status="LIVE",
                )
                log(f"  휴장 안내 발행 완료: {result['url']}")
            except Exception as e:
                log(f"  [오류] 휴장 안내 발행 실패: {e}")
                sys.exit(1)
            return

        if not force and live_trading is False:
            log(f"  [오류] 달력상 거래일인데, 네이버 실시간 데이터엔 오늘({today}) 거래 데이터가 없습니다"
                " — holidays 라이브러리가 아직 모르는 신규 지정 임시공휴일일 가능성. 확신 없이 정상"
                " 시황으로 진행하지 않고 중단합니다. 실제 사유를 확인한 뒤 수동으로 발행해주세요"
                " (--force로 강제 진행 가능, 2026-09-01 총괄 논의로 추가된 안전장치)")
            sys.exit(1)
    else:
        if not is_trading_day(date):
            log(f"  [오류] 지정한 날짜({date})는 거래일이 아닙니다(주말·공휴일) — 백필 중단")
            sys.exit(1)

    log("▶ Step 1: 시장 데이터 수집")
    try:
        data = collect_all(date)
        kospi = data.get("kospi", {})
        log(f"  KOSPI: {kospi.get('close', 'N/A')} ({kospi.get('change_pct', 0):+.2f}%)")
        log(f"  급등 TOP1: {data['top_gainers'][0]['name'] if data['top_gainers'] else '없음'}")
        log(f"  특징주 뉴스: {len(data.get('crawled_news_features', []))}건")
    except Exception as e:
        log(f"  [오류] 데이터 수집 실패: {e}")
        sys.exit(1)

    if not data.get("kospi", {}).get("close"):
        log("  [오류] KOSPI 지수 누락 — 품질 게이트: 발행 중단")
        sys.exit(1)

    if not data.get("kosdaq", {}).get("close"):
        log("  [오류] KOSDAQ 지수 누락 — 품질 게이트: 발행 중단")
        sys.exit(1)

    log("▶ Step 1b: 거래대금 스냅샷 기록 (kr_monthly용 — 실패해도 발행은 계속)")
    snap_date = data.get("date", datetime.today().strftime("%Y-%m-%d"))
    for idx in ("KOSPI", "KOSDAQ"):
        try:
            value = fetch_naver_index_trading_value_today(idx)
            if value is not None:
                record_trading_value_snapshot(idx, snap_date, value)
                log(f"  {idx} 거래대금 기록: {value/1e12:,.2f}조원")
            else:
                log(f"  [경고] {idx} 거래대금 조회 실패 — 이번 날짜는 건너뜀")
        except Exception as e:
            log(f"  [경고] {idx} 거래대금 스냅샷 실패(무시하고 계속): {e}")
    try:
        record_breadth_snapshot(snap_date, data.get("market_breadth", {}))
        mb = data.get("market_breadth", {})
        log("  시장폭 기록: " + (", ".join(
            f"{k} 상승 {v['up']}·하락 {v['down']}" for k, v in mb.items()) or "데이터 없음"))
    except Exception as e:
        log(f"  [경고] 시장폭 스냅샷 실패(무시하고 계속): {e}")

    log("▶ Step 2: AI 블로그 포스팅 생성 + 검증 (반복서술·근거없는 창작 시 재생성, 최대 3회)")
    post = None
    validation_issues = []
    prev_issues = None
    for attempt in range(3):
        try:
            candidate = generate_post(data, prev_issues=prev_issues)
            if not candidate["title"] or not candidate["content"]:
                raise ValueError("제목 또는 본문이 비어 있습니다.")
            log(f"  제목: {candidate['title']}")
            log(f"  글자수: {candidate['char_count']}자")
        except Exception as e:
            log(f"  [오류] 글 생성 실패: {e}")
            sys.exit(1)

        try:
            assert_market_keywords(candidate["content"], ["코스피", "KOSPI"], "국내증시(코스피)")
        except ValueError as e:
            log(f"  [경고] {e}")
            if attempt < 2:
                log(f"  [재시도 {attempt + 1}/3] 다른 시장 콘텐츠 의심 — 글 재생성")
                continue
            log("  [오류] 3회 모두 시장 키워드 검증 실패 — 발행 중단")
            sys.exit(1)

        try:
            assert_structure_complete(candidate["content"], candidate["required_sections"], "국내증시 데일리")
        except ValueError as e:
            log(f"  [경고] {e}")
            if attempt < 2:
                log(f"  [재시도 {attempt + 1}/3] 본문 구조 불완전(생성 중간에 잘림 추정) — 글 재생성")
                continue
            log("  [오류] 3회 모두 본문 구조 불완전 — 발행 중단")
            sys.exit(1)

        log("▶ Step 3: 수치 검증 에이전트")
        try:
            validation = validate_post(data, candidate)
        except Exception as e:
            log(f"  [경고] 검증 실패 (발행은 계속): {e}")
            post = candidate
            break

        if validation["approved"]:
            log("  검증 통과 — 수치 이상 없음")
            post = candidate
            break

        validation_issues = validation["issues"]
        log(f"  오류 {len(validation['issues'])}개 발견")
        for issue in validation["issues"]:
            log(f"     [{issue['type']}] {issue['description']}")

        if validation.get("needs_regenerate") and attempt < 2:
            log(f"  [재시도 {attempt + 1}/3] 반복서술·근거없는 뉴스창작 감지 — 글 재생성")
            prev_issues = validation["issues"]
            continue

        candidate = apply_corrections(candidate, validation)
        corr_log = candidate.pop("_correction_log", {"applied": [], "skipped": []})
        log(f"  수정 후 제목: {candidate['title']}")
        log(f"  본문 자동교정: 적용 {len(corr_log['applied'])}건 / 건너뜀 {len(corr_log['skipped'])}건")

        # 3번째(마지막) 시도에서 재생성이 필요했던 근거없는 창작·반복서술이 그대로
        # 남으면 — 문제 있는 글을 강행 발행하지 말고 중단한다 (2026-08-07 실사고).
        # ⚠️ corr_log["skipped"] 유무로 판단하면 안 된다 — content_repetition처럼
        # apply_corrections()의 corrections(원본→수정 문자열) 목록에 애초에 항목이
        # 안 잡히는 이슈는 "건너뜀"조차 안 되어 skipped가 비어있는 채로 그냥
        # 통과해버린다(2026-08-20 kr_daily 실사고: SK하이닉스 "40조 자사주 매입"
        # 근거없는 서술이 3회차에도 content_repetition으로만 잡히고 corrections
        # 항목이 없어 skipped=0건 → 그대로 발행됨). needs_regenerate만으로 판단한다.
        if validation.get("needs_regenerate"):
            log(f"  [오류] 3회차까지 재생성 필요 판정 해소 안 됨(자동교정 {len(corr_log['skipped'])}건 실패) — 발행 중단")
            sys.exit(1)

        post = candidate
        break

    if post is None:
        log("  [오류] 3회 모두 검증 실패 — 발행 중단")
        sys.exit(1)

    log("▶ Step 3-1: 구조 검증 (색상 태그 중첩·면책조항 누락)")
    post["content"], structural_issues = apply_structural_fixes(post["content"])
    post["char_count"] = len(post["content"])
    if structural_issues:
        validation_issues.extend(structural_issues)
        for si in structural_issues:
            log(f"     [{si['type']}] {si['description']}")
    else:
        log("  구조 이상 없음")

    post["content"], dart_issues = strip_ungrounded_dart_section(post["content"], data.get("dart_disclosures", {}))
    post["char_count"] = len(post["content"])
    if dart_issues:
        validation_issues.extend(dart_issues)
        for di in dart_issues:
            log(f"     [{di['type']}] {di['description']}")

    log("▶ Step 3-2: 시장 내부 체력 표 삽입 (코드가 직접 조립 — 수치검증 이후라 검증 AI 오판 없음)")
    before_len = len(post["content"])
    post["content"] = insert_breadth_block(post["content"], data)
    post["char_count"] = len(post["content"])
    log("  삽입 완료" if post["char_count"] > before_len else "  생략 (시장폭 데이터 없음 또는 위치 못 찾음)")

    log("▶ Step 3-3: 특징주 종가 표기 (코드가 수집값 그대로 — 수치검증 이후)")
    post["content"] = insert_stock_prices(post["content"], data)
    post["char_count"] = len(post["content"])

    if dry_run:
        log("▶ [DRY-RUN] 발행 생략 — 미리보기")
        print("\n" + "─" * 60)
        print(f"제목: {post['title']}")
        print(f"라벨: {post['labels']}")
        print(f"\n{post['content'][:500]}...(이하 생략)")
        print("─" * 60)
        log("DRY-RUN 완료")
        return

    log("▶ Step 4: 중복 발행 체크")
    if force:
        log("  --force 지정 — 중복 체크 생략")
    else:
        try:
            kst_today = datetime.today().strftime("%Y-%m-%d")
            existing = check_today_post(kst_today, label_filter="국내증시]")
            if existing:
                log(f"  오늘 이미 발행됨 — 중복 발행 생략: {existing['url']}")
                sys.exit(0)
            log("  중복 없음 — 발행 진행")
        except Exception as e:
            log(f"  [경고] 중복 체크 실패 (발행은 계속): {e}")

    log("▶ Step 5: Blogger 발행")
    try:
        result = publish_post(
            title=post["title"],
            content=post["content"],
            labels=post["labels"],
            status="LIVE",
        )
        log(f"  발행 완료!")
        log(f"  URL: {result['url']}")
        if post.get("search_description"):
            log(f"  [검색설명 — Blogger 편집화면에 수동 입력 필요] {post['search_description']}")
        save_log(data, post, result, validation_issues)
    except Exception as e:
        log(f"  [오류] 발행 실패: {e}")
        sys.exit(1)

    log("=" * 50)
    log("전체 파이프라인 완료")
    log("=" * 50)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="SeedUP 국내증시 데일리 자동 발행")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--date", type=str, default=None)
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    run(dry_run=args.dry_run, date=args.date, force=args.force)
