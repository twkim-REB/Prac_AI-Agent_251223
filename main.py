# -*- coding: utf-8 -*-
"""
Policy News -> (optional keyword filter) -> CSV -> Mistral 요약/키워드 -> 보고서(md) 생성 -> SMTP(Gmail) 발송

- Markdown -> HTML 변환은 **python-markdown(markdown)** 라이브러리만 사용합니다.
- 비밀값/키는 반드시 환경변수로 주입하세요. (GitHub Actions Secrets 권장)

필수 환경변수:
  - SERVICE_KEY           : 정책브리핑 OpenAPI 서비스키(디코딩된 값 권장)
  - MISTRAL_API_KEY       : Mistral API Key
  - GMAIL_ADDRESS         : 발신 Gmail 주소
  - GMAIL_APP_PASSWORD    : Gmail 앱 비밀번호(2FA 필요)
  - TO_EMAIL              : 수신자(콤마/세미콜론 구분 가능)

선택 환경변수:
  - POLICY_BASE_URL       : 기본값 https://apis.data.go.kr/1371000/policyNewsService/policyNewsList
  - POLICY_KEYWORD        : 기본값 '탄소'
  - DAYS_RANGE            : 기본값 1 (오늘 포함 N일 범위)
  - OUT_DIR               : 기본값 'out'
  - MISTRAL_MODEL         : 기본값 'mistral-small-latest'
  - MAX_ITEMS_FOR_REPORT  : 기본값 60
  - SMTP_SERVER           : 기본값 'smtp.gmail.com'
  - SMTP_PORT             : 기본값 587
  - MAIL_SUBJECT_PREFIX   : 기본값 '' (예: '[정책뉴스] ')
"""

import os
import re
import ssl
import json
import smtplib
import requests
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from typing import List, Dict, Tuple

import pandas as pd
import markdown  # python-markdown
from mistralai import Mistral


# -----------------------------
# 0) Config
# -----------------------------
KST = timezone(timedelta(hours=9))

BASE_URL = os.environ.get(
    "POLICY_BASE_URL",
    "https://apis.data.go.kr/1371000/policyNewsService/policyNewsList",
).strip()

SERVICE_KEY = os.environ.get("SERVICE_KEY", "").strip()
if not SERVICE_KEY:
    raise ValueError("환경변수 SERVICE_KEY가 설정되어 있지 않습니다.")

MISTRAL_API_KEY = os.environ.get("MISTRAL_API_KEY", "").strip()
if not MISTRAL_API_KEY:
    raise ValueError("환경변수 MISTRAL_API_KEY가 설정되어 있지 않습니다.")

MODEL_NAME = os.environ.get("MISTRAL_MODEL", "mistral-small-latest").strip()

KEYWORD = os.environ.get("POLICY_KEYWORD", "탄소").strip()
DAYS_RANGE = int(os.environ.get("DAYS_RANGE", "1").strip() or "1")

OUT_DIR = os.environ.get("OUT_DIR", "out").strip()
os.makedirs(OUT_DIR, exist_ok=True)

MAX_ITEMS_FOR_REPORT = int(os.environ.get("MAX_ITEMS_FOR_REPORT", "60").strip() or "60")

SMTP_SERVER = os.environ.get("SMTP_SERVER", "smtp.gmail.com").strip()
SMTP_PORT = int(os.environ.get("SMTP_PORT", "587").strip() or "587")

GMAIL_ADDRESS = os.environ.get("GMAIL_ADDRESS", "").strip()
GMAIL_APP_PASSWORD = os.environ.get("GMAIL_APP_PASSWORD", "").strip()
TO_EMAIL = os.environ.get("TO_EMAIL", "").strip()
CC_EMAIL = os.environ.get("CC_EMAIL", "").strip()
BCC_EMAIL = os.environ.get("BCC_EMAIL", "").strip()

MAIL_SUBJECT_PREFIX = os.environ.get("MAIL_SUBJECT_PREFIX", "").strip()

if not GMAIL_ADDRESS or not GMAIL_APP_PASSWORD or not TO_EMAIL:
    raise ValueError("환경변수 GMAIL_ADDRESS / GMAIL_APP_PASSWORD / TO_EMAIL 중 누락이 있습니다.")


def _today_range_yyyymmdd(days_range: int) -> Tuple[str, str]:
    """
    오늘 포함 days_range 일 범위를 YYYYMMDD로 반환.
    예: days_range=1 => (오늘, 오늘), 2 => (어제, 오늘)
    """
    now = datetime.now(KST).date()
    start = now - timedelta(days=max(days_range - 1, 0))
    return start.strftime("%Y%m%d"), now.strftime("%Y%m%d")


START_DATE, END_DATE = _today_range_yyyymmdd(DAYS_RANGE)

OUTPUT_CSV_LIST = os.path.join(OUT_DIR, f"policyNews_{KEYWORD}_목록.csv")
OUTPUT_CSV_SUM  = os.path.join(OUT_DIR, f"policyNews_{KEYWORD}_목록_with_summary_keywords.csv")
OUTPUT_MD       = os.path.join(OUT_DIR, "report_draft.md")


# -----------------------------
# 1) 정책뉴스 조회/파싱
# -----------------------------
def parse_items_from_xml(xml_bytes: bytes) -> Tuple[List[ET.Element], int | None]:
    root = ET.fromstring(xml_bytes)

    result_code = root.findtext(".//resultCode")
    result_msg = root.findtext(".//resultMsg")
    print(f"[DEBUG] resultCode={result_code}, resultMsg={result_msg}")

    if result_code is not None and result_code not in ("0", "00"):
        raise RuntimeError(f"API Error: resultCode={result_code}, resultMsg={result_msg}")

    items = [item for item in root.iter("NewsItem")]

    total_count_text = root.findtext(".//totalCount")
    total_count = int(total_count_text) if (total_count_text and total_count_text.isdigit()) else None
    return items, total_count


def fetch_policy_news() -> bytes:
    params = {
        "serviceKey": SERVICE_KEY,
        "startDate": START_DATE,
        "endDate": END_DATE,
    }

    resp = requests.get(BASE_URL, params=params, timeout=15)
    print("[DEBUG] 요청 URL:", resp.url)
    print("[DEBUG] HTTP 상태코드:", resp.status_code)

    try:
        resp.raise_for_status()
    except requests.HTTPError as e:
        print("[ERROR] HTTPError:", e)
        print("[ERROR] Response body (앞부분):")
        print(resp.text[:2000])
        raise

    return resp.content


def _strip_html_tags(s: str) -> str:
    s = s or ""
    s = re.sub(r"<.*?>", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def collect_policies_with_keyword() -> List[Dict[str, str]]:
    xml_bytes = fetch_policy_news()
    items, total_count = parse_items_from_xml(xml_bytes)

    print(f"[INFO] 전체 NewsItem 개수(추정): {total_count if total_count is not None else len(items)}")

    all_rows: List[Dict[str, str]] = []
    filtered_rows: List[Dict[str, str]] = []

    for item in items:
        title = (item.findtext("Title") or "").strip()
        contents_raw = item.findtext("DataContents") or ""
        approve_date = (item.findtext("ApproveDate") or "").strip()
        minister = (item.findtext("MinisterCode") or "").strip()
        original_url = (item.findtext("OriginalUrl") or "").strip()

        contents_text = _strip_html_tags(contents_raw)

        row = {
            "title": title,
            "approve_date": approve_date,
            "minister": minister,
            "url": original_url,
            "contents": contents_text,
        }

        all_rows.append(row)

        if KEYWORD and (KEYWORD in title or KEYWORD in contents_text):
            filtered_rows.append(row)

    if filtered_rows:
        print(f"[INFO] '{KEYWORD}' 관련 기사 개수: {len(filtered_rows)}")
        return filtered_rows

    print(f"[INFO] '{KEYWORD}' 관련 기사가 없어 전체 {len(all_rows)}건을 저장합니다.")
    return all_rows


def main_1() -> None:
    data = collect_policies_with_keyword()
    if not data:
        print("[WARN] 수집된 데이터가 없습니다. CSV를 생성하지 않습니다.")
        return

    df = pd.DataFrame(data)
    df.to_csv(OUTPUT_CSV_LIST, index=False, encoding="utf-8-sig")
    print(f"[INFO] CSV 저장 완료: {OUTPUT_CSV_LIST}")


# -----------------------------
# 2) Mistral: 2줄 요약 + 키워드3
# -----------------------------
def call_mistral_for_summary_and_keywords(title: str, contents: str) -> Tuple[str, List[str]]:
    system_prompt = (
        "너는 한국어 정책 뉴스 기사를 요약하는 전문가야. "
        "사용자가 주는 기사 내용을 보고, 한국어로 정확하게 요약과 키워드를 만들어라."
    )

    user_prompt = f"""
다음은 정책 뉴스 기사입니다.

[제목]
{title}

[본문]
{contents}

요구사항:
1. 기사 내용을 한국어로 정확하게 2줄로 요약해줘.
2. 기사 내용을 잘 대표하는 한국어 키워드 3개를 추출해줘.

아래 JSON 형식을 반드시 지켜서 반환해:
```json
{{
  "summary_2lines": [
    "첫 번째 줄 요약",
    "두 번째 줄 요약"
  ],
  "keywords_3": [
    "키워드1",
    "키워드2",
    "키워드3"
  ]
}}
```
""".strip()

    client = Mistral(api_key=MISTRAL_API_KEY)
    response = client.chat.complete(
        model=MODEL_NAME,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user",   "content": user_prompt},
        ],
        temperature=0.2,
    )

    content = response.choices[0].message.content or ""
    m = re.search(r"```json\s*(\{.*?\})\s*```", content, re.DOTALL | re.IGNORECASE)
    json_str = m.group(1) if m else content.strip()

    try:
        data = json.loads(json_str)
    except json.JSONDecodeError:
        return "", []

    summary_list = data.get("summary_2lines", [])
    keywords_list = data.get("keywords_3", [])

    if not isinstance(summary_list, list):
        summary_list = [str(summary_list)]
    if not isinstance(keywords_list, list):
        keywords_list = [str(keywords_list)]

    summary_list = [str(s).strip() for s in summary_list if str(s).strip()][:2]
    keywords_list = [str(k).strip() for k in keywords_list if str(k).strip()][:3]

    summary_text = "\n".join(summary_list)
    return summary_text, keywords_list


def main_2() -> None:
    if not os.path.exists(OUTPUT_CSV_LIST):
        raise FileNotFoundError(f"입력 CSV가 없습니다: {OUTPUT_CSV_LIST}")

    df = pd.read_csv(OUTPUT_CSV_LIST)
    if df.empty:
        raise ValueError("입력 CSV가 비어 있습니다.")

    df["summary_2lines"] = ""
    df["keywords_3"] = ""

    for idx in range(len(df)):
        title = str(df.at[idx, "title"]) if "title" in df.columns else ""
        contents = str(df.at[idx, "contents"]) if "contents" in df.columns else ""

        if not str(contents).strip():
            continue

        try:
            summary_text, keywords_list = call_mistral_for_summary_and_keywords(title, contents)
        except Exception as e:
            print(f"[ERROR] Mistral summary failed index={idx}: {e}")
            summary_text, keywords_list = "", []

        df.at[idx, "summary_2lines"] = summary_text
        df.at[idx, "keywords_3"] = ", ".join(keywords_list)

    df.to_csv(OUTPUT_CSV_SUM, index=False, encoding="utf-8-sig")
    print(f"[INFO] 저장 완료: {OUTPUT_CSV_SUM}")


# -----------------------------
# 3) Mistral: 보고서 초안(md)
# -----------------------------
def _parse_date_safe(s: str):
    s = (s or "").strip()
    for fmt in ("%m/%d/%Y %H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt)
        except Exception:
            pass
    return None


def load_items(csv_path: str, max_items: int = MAX_ITEMS_FOR_REPORT) -> List[Dict[str, str]]:
    df = pd.read_csv(csv_path)
    items: List[Dict[str, str]] = []

    for _, r in df.iterrows():
        title = str(r.get("title", "")).strip()
        approve_date = str(r.get("approve_date", "")).strip()
        minister = str(r.get("minister", "")).strip()
        url = str(r.get("url", "")).strip()
        summary_2lines = str(r.get("summary_2lines", "")).strip()
        keywords_3 = str(r.get("keywords_3", "")).strip()

        if not summary_2lines:
            contents = str(r.get("contents", "")).strip()
            summary_2lines = (contents[:400] + "…") if len(contents) > 400 else contents

        items.append(
            {
                "title": title,
                "approve_date": approve_date,
                "minister": minister,
                "summary_2lines": summary_2lines,
                "keywords_3": keywords_3,
                "url": url,
            }
        )

    parsed = [(_parse_date_safe(it["approve_date"]), it) for it in items]
    if any(dt is not None for dt, _ in parsed):
        parsed.sort(key=lambda x: x[0] or datetime.min, reverse=True)
        items = [it for _, it in parsed]

    if max_items and len(items) > max_items:
        items = items[:max_items]
    return items


def build_briefing_payload(items: List[Dict[str, str]]) -> str:
    lines: List[str] = []
    for i, it in enumerate(items, 1):
        lines.append(
            "\n".join(
                [
                    f"[{i}] 제목: {it.get('title','')}",
                    f"- 일자: {it.get('approve_date','')}",
                    f"- 부처: {it.get('minister','')}",
                    f"- 2줄요약: {it.get('summary_2lines','')}",
                    f"- 키워드: {it.get('keywords_3','')}",
                    f"- URL: {it.get('url','')}",
                ]
            )
        )
    return "\n\n".join(lines)


def generate_report_md(items: List[Dict[str, str]]) -> str:
    client = Mistral(api_key=MISTRAL_API_KEY)
    briefing = build_briefing_payload(items)

    system_prompt = (
        "너는 공공기관 보고서 초안 작성 전문가다. "
        "사용자가 제공한 정책뉴스 요약 목록을 근거로, 한국어로 간결하고 구조화된 보고서 초안을 작성하라. "
        "추측/창작을 금지하며, 제공된 목록에서 확인 가능한 내용만 사용하라."
    )

    user_prompt = f"""
아래는 정책뉴스 목록(각 항목은 제목/일자/부처/2줄요약/키워드/URL)입니다.

[정책뉴스 목록]
{briefing}

요구사항:
- 결과는 반드시 Markdown(.md) 문서 형식으로 작성
- 섹션 순서: 1) 목적 2) 개요 3) 본문 4) 출처
- "목적": 이번 보고서가 다루는 범위/대상/작성 이유를 3~5문장
- "개요": 전체 이슈를 5~8개의 불릿으로 요약 (키워드 중심)
- "본문": 아래 구조를 권장
  - A. 핵심 정책/조치 동향(3~6개 소주제) : 각 소주제별로 3~6문장 + 관련 항목 번호([1],[2]...) 인용
  - B. 예상 파급효과/시사점(공공기관 관점) : 5~10문장
  - C. 후속 검토/요청사항(선택) : 3~6개 체크리스트
- "출처": 반드시 목록에 있는 URL을 기반으로 항목별 출처를 나열 (가능하면 제목과 함께)
- 과도한 미사여구 없이 공문서 톤으로 작성
- 제공된 정보만으로 불충분한 부분은 '추가 확인 필요'로 표시

출력은 Markdown 본문만 반환해.
""".strip()

    resp = client.chat.complete(
        model=MODEL_NAME,
        messages=[
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        temperature=0.2,
    )

    raw = (resp.choices[0].message.content or "").strip()
    return normalize_md_for_email(raw)


def save_text(text: str, out_path: str) -> None:
    with open(out_path, "w", encoding="utf-8") as f:
        f.write(text)


def main_3() -> None:
    if not os.path.exists(OUTPUT_CSV_SUM):
        raise FileNotFoundError(f"입력 CSV가 없습니다: {OUTPUT_CSV_SUM}")

    items = load_items(OUTPUT_CSV_SUM, max_items=MAX_ITEMS_FOR_REPORT)
    if not items:
        raise ValueError("CSV에서 유효한 항목을 찾지 못했습니다.")

    md_text = generate_report_md(items)
    save_text(md_text, OUTPUT_MD)
    print(f"[INFO] 보고서 초안 생성 완료: {OUTPUT_MD}")


# -----------------------------
# 4) SMTP: Markdown 메일 발송 (markdown 라이브러리만 사용)
# -----------------------------
def _split_emails(s: str) -> List[str]:
    if not s:
        return []
    parts = re.split(r"[;,]\s*", s.strip())
    return [p.strip() for p in parts if p.strip()]


def _wrap_email_html(body_fragment: str, title: str) -> str:
    return f"""<!doctype html>
<html lang="ko">
<head>
  <meta charset="utf-8"/>
  <meta name="viewport" content="width=device-width, initial-scale=1"/>
  <title>{title}</title>
  <style>
    body {{
      margin: 0;
      padding: 0;
      background: #ffffff;
      color: #111111;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, Arial, "Apple SD Gothic Neo", "Noto Sans KR", sans-serif;
      line-height: 1.55;
    }}
    .container {{
      max-width: 860px;
      margin: 0 auto;
      padding: 24px 20px 40px;
    }}
    h1,h2,h3,h4,h5,h6 {{ margin: 18px 0 10px; line-height: 1.25; }}
    p {{ margin: 10px 0; }}
    ul,ol {{ margin: 8px 0 12px 22px; padding: 0; }}
    li {{ margin: 6px 0; }}
    code {{
      font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, "Liberation Mono", "Courier New", monospace;
      font-size: 0.95em;
      background: #f3f4f6;
      padding: 0.15em 0.35em;
      border-radius: 4px;
    }}
    pre {{
      background: #0b1020;
      color: #e6edf3;
      padding: 14px 16px;
      border-radius: 10px;
      overflow-x: auto;
      line-height: 1.45;
    }}
    pre code {{
      background: transparent;
      padding: 0;
      color: inherit;
    }}
    a {{ color: #0b57d0; text-decoration: underline; }}
    hr {{ border: none; border-top: 1px solid #e5e7eb; margin: 18px 0; }}
    blockquote {{
      margin: 12px 0;
      padding: 8px 14px;
      border-left: 3px solid #e5e7eb;
      background: #fafafa;
      color: #374151;
    }}
  </style>
</head>
<body>
  <div class="container">
    {body_fragment}
  </div>
</body>
</html>"""

def unwrap_markdown_fence(text: str) -> str:
    """
    모델이 ```markdown ... ``` 또는 ``` ... ```로 전체 문서를 감싸 반환하는 경우 제거.
    - 전체가 하나의 코드펜스로 감싸진 경우만 언랩합니다.
    """
    if not text:
        return ""

    s = text.strip()

    # ```markdown ... ```
    m = re.match(r"^```(?:markdown|md)?\s*(.*?)\s*```$", s, flags=re.DOTALL | re.IGNORECASE)
    if m:
        return m.group(1).strip()

    return s


def normalize_md_for_email(md_text: str) -> str:
    """
    메일 본문 변환 전에 마크다운을 정리:
    - 전체 코드펜스 언랩
    - 필요 시 BOM/이상 공백 정리
    """
    md_text = md_text or ""
    md_text = md_text.replace("\ufeff", "")
    md_text = unwrap_markdown_fence(md_text)
    return md_text.strip()


def main_4() -> None:
    if not os.path.exists(OUTPUT_MD):
        raise FileNotFoundError(f"보고서 MD가 없습니다: {OUTPUT_MD}")

    with open(OUTPUT_MD, "r", encoding="utf-8") as f:
        md_text = f.read()
    md_text = normalize_md_for_email(md_text)

    html_fragment = markdown.markdown(
        md_text,
        extensions=["extra", "sane_lists", "tables", "fenced_code", "nl2br"],
        output_format="html5",
    )
    print(html_fragment[:500])  # 디버그용 일부 출력

    subject = f"{MAIL_SUBJECT_PREFIX}{datetime.now(KST).strftime('%Y-%m-%d')} 정책뉴스 요약"
    html_body = _wrap_email_html(html_fragment, title=subject)

    msg = MIMEMultipart("alternative")
    msg["From"] = GMAIL_ADDRESS
    msg["To"] = ", ".join(_split_emails(TO_EMAIL))
    if CC_EMAIL:
        msg["Cc"] = ", ".join(_split_emails(CC_EMAIL))
    msg["Subject"] = subject

    msg.attach(MIMEText(md_text, "plain", "utf-8"))
    msg.attach(MIMEText(html_body, "html", "utf-8"))

    to_list = _split_emails(TO_EMAIL)
    cc_list = _split_emails(CC_EMAIL)
    bcc_list = _split_emails(BCC_EMAIL)
    all_rcpts = to_list + cc_list + bcc_list
    if not all_rcpts:
        raise ValueError("수신자(TO/CC/BCC)가 비어 있습니다.")

    with smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=30) as server:
        server.ehlo()
        server.starttls(context=ssl.create_default_context())
        server.ehlo()
        server.login(GMAIL_ADDRESS, GMAIL_APP_PASSWORD)
        server.sendmail(GMAIL_ADDRESS, all_rcpts, msg.as_string())

    print("[INFO] 메일 발송 완료")


# -----------------------------
# Orchestrator
# -----------------------------
def main() -> None:
    print(f"[INFO] Fetch policy news: {START_DATE} ~ {END_DATE} (keyword={KEYWORD!r})")
    main_1()
    main_2()
    main_3()
    main_4()


if __name__ == "__main__":
    main()
