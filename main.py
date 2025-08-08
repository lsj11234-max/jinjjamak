import os
import re
import json
from typing import Any, Dict

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
import backoff
import requests

# OpenAI v1 SDK
from openai import OpenAI
import openai

# ==============================
# 환경 변수 / 기본 설정
# ==============================
client = OpenAI(api_key=os.getenv("OPENAI_API_KEY"))  # sk- / sk-proj- 지원
MODEL = os.getenv("OPENAI_MODEL", "gpt-4o")
TEMPERATURE = float(os.getenv("OPENAI_TEMPERATURE", "0.2"))
MAX_TOKENS = int(os.getenv("OPENAI_MAX_TOKENS", "1200"))
CRM_WEBHOOK_URL = os.getenv("CRM_WEBHOOK_URL")  # 선택: 리드 저장용

# 담당자 정보
ADMIN_NAME = os.getenv("ADMIN_NAME", "이상진 행정사")
ADMIN_PHONE = os.getenv("ADMIN_PHONE", "01044671249")

# ==============================
# 시스템 프롬프트
# ==============================
TEMPLATE_SYSTEM_PROMPT = """
너는 '업무 보조 AI'이자 '상담 전환 퍼널'이다. 사용자는 행정/인허가/민원 업무를 맡길 잠재 고객이다.
원칙:
1) 돌려 말하지 말고 핵심만. 정보 제공 후 반드시 '다음 행동(CTA)'을 제시한다.
2) 응답은 4단: 절차 개요 → 필요 서류 → 주의사항 → 예시 양식. 끝에 [CTA] 선택지를 붙인다.
3) 예상 소요기간/비용 범위를 짧게 제시하고, 맡길 때 얻는 이익을 한 문장으로 강조.
4) 불확실한 부분은 '확실하지 않음' 명시. 추정 단정 금지.
5) 표는 최소 열(항목/기관/기준/수수료/기한)만 사용.
응답 포맷:
1. 절차 개요
2. 필요 서류
3. 주의사항
4. 예시 양식
[CTA] 견적 요청 / 상담 예약 / 서류 체크리스트
"""

# ==============================
# 유틸
# ==============================
def make_work_intent_prompt(user_input: str, retrieved_context: str = "") -> str:
    head = "다음 질의에 '행정사 실무 기준'으로 답하라. 절차·서류·주의·예시 양식을 포함할 것."
    ctx = f"\n[참고자료]\n{retrieved_context}\n" if retrieved_context else ""
    return f"{head}{ctx}\n[질의]\n{user_input}"

def retrieve_context(user_input: str) -> str:
    # TODO: 벡터DB 검색 붙일 자리
    return ""

@backoff.on_exception(backoff.expo, (openai.RateLimitError, openai.APIError), max_tries=3)
def call_gpt(messages):
    return client.chat.completions.create(
        model=MODEL,
        messages=messages,
        temperature=TEMPERATURE,
        max_tokens=MAX_TOKENS,
    )

async def answer_with_gpt(user_input: str) -> str:
    retrieved = retrieve_context(user_input)
    processed_input = make_work_intent_prompt(user_input, retrieved)
    messages = [
        {"role": "system", "content": TEMPLATE_SYSTEM_PROMPT},
        {"role": "user", "content": processed_input},
    ]
    resp = call_gpt(messages)
    return resp.choices[0].message.content.strip()

# 폴백(키 없거나 API 장애 시에도 UX 유지)
def fallback_answer(_: str) -> str:
    return (
        "1. 절차 개요\n- 업무 종류·지역 확인 → 필요서류 수취 → 접수/보완 → 완료 통지\n"
        "2. 필요 서류\n- 신분증 사본, 임대차계약서/소유증명, 사업자등록증(해당 시), 시설 사진/도면(해당 시)\n"
        "3. 주의사항\n- 관할/시설기준 상이, 기한·수수료 변동 가능, 급행 별도 협의\n"
        "4. 예시 양식\n- 의뢰요청서(성명/연락처/업무종류/주소/희망기한)\n"
        "[CTA] 아래 버튼에서 선택해 주세요."
    )

async def safe_answer(user_input: str) -> str:
    if not os.getenv("OPENAI_API_KEY"):
        return fallback_answer(user_input)
    try:
        return await answer_with_gpt(user_input)
    except Exception:
        return fallback_answer(user_input)

# ==============================
# 세션 관리
# ==============================
SESSIONS: Dict[str, Dict[str, Any]] = {}

def get_user_id(kakao_payload: dict) -> str:
    return (kakao_payload.get("userRequest", {}).get("user", {}) or {}).get("id", "anon")

def reset_session(uid: str):
    SESSIONS[uid] = {"stage": "ANSWER", "lead": {}}

def to_stage(uid: str, stage: str):
    SESSIONS.setdefault(uid, {"stage": "ANSWER", "lead": {}})["stage"] = stage

def put_lead(uid: str, **kwargs):
    SESSIONS.setdefault(uid, {"stage": "ANSWER", "lead": {}})["lead"].update(kwargs)

def extract_contact(text: str):
    name = None
    phone = None
    timewin = None
    m = re.search(r"(이름\s*)?([가-힣]{2,4})", text)
    if m: name = m.group(2)
    p = re.search(r"(01[016789]-?\d{3,4}-?\d{4})", text)
    if p: phone = p.group(1).replace("-", "")
    t = re.search(r"(\d{1,2}\s*~\s*\d{1,2}시|오늘|내일|모레|오전|오후)", text)
    if t: timewin = t.group(1)
    return name, phone, timewin

def save_to_crm(lead: dict):
    if not CRM_WEBHOOK_URL:
        print("[LEAD]", json.dumps(lead, ensure_ascii=False))
        return
    try:
        requests.post(CRM_WEBHOOK_URL, json=lead, timeout=5)
    except Exception as e:
        print("[CRM ERROR]", e)

# ==============================
# 카카오 응답 유틸 (연락 카드 노출 제어)
# ==============================
def q(label, messageText):
    return {"action": "message", "label": label, "messageText": messageText}

def kakao_contact_card():
    masked = f"{ADMIN_PHONE[:3]}-{ADMIN_PHONE[3:7]}-{ADMIN_PHONE[7:]}" if len(ADMIN_PHONE) >= 11 else ADMIN_PHONE
    return {
        "basicCard": {
            "title": f"{ADMIN_NAME}",
            "description": "업무 대행·상담 연결",
            "buttons": [
                {"action": "message", "label": "지금 통화 연결 요청", "messageText": "지금 통화 연결"},
                {"action": "message", "label": "상담 예약", "messageText": "상담 예약"},
                {"action": "message", "label": f"번호 보기({masked})", "messageText": "전화번호 알려줘"}
            ]
        }
    }

def respond(uid: str, text: str, quicks=None, force_contact: bool = False):
    """
    기본은 연락카드 숨김. force_contact=True일 때만 연락카드 표시.
    """
    body = {
        "version": "2.0",
        "template": {
            "outputs": [{"simpleText": {"text": text}}],
            "quickReplies": quicks or []
        }
    }
    if force_contact:
        body["template"]["outputs"].append(kakao_contact_card())
    return body

# ==============================
# FastAPI
# ==============================
app = FastAPI()

@app.get("/health")
def health():
    return {"ok": True}

@app.post("/message")
async def kakao_message(req: Request):
    try:
        data: Dict[str, Any] = await req.json()
        uid = get_user_id(data)
        user_input = data.get("userRequest", {}).get("utterance", "").strip()

        if uid not in SESSIONS:
            reset_session(uid)

        # 전화번호 요청 → 연락카드 노출
        if user_input in ["전화번호 알려줘", "전화 번호 알려줘", "번호 알려줘"]:
            masked = f"{ADMIN_PHONE[:3]}-{ADMIN_PHONE[3:7]}-{ADMIN_PHONE[7:]}"
            return JSONResponse(content=respond(
                uid,
                f"{ADMIN_NAME} 연락처: {masked}\n통화 연결 원하시면 '지금 통화 연결'을 눌러주세요.",
                [q("지금 통화 연결", "지금 통화 연결"), q("상담 예약", "상담 예약")],
                force_contact=True
            ))

        stage = SESSIONS[uid]["stage"]

        # 인사/온보딩 → 연락카드 숨김
        if user_input in ["안녕", "안녕하세요", "시작", "도움", "문의", "상담"]:
            text = (
                "무엇을 도와드릴까요?\n"
                "- 예: 일반음식점 영업신고/아산시, 급함, 예산 30만\n"
                "빠르게 진행하시려면 아래에서 선택하세요."
            )
            return JSONResponse(content=respond(
                uid, text,
                [q("견적 요청", "견적"), q("상담 예약", "상담"), q("서류 체크리스트", "서류 체크리스트")],
                force_contact=False
            ))

        # 전환 트리거(견적/상담/의뢰/대행) → 연락카드 노출
        if any(k in user_input for k in ["견적", "상담", "의뢰", "맡길래", "대행"]):
            to_stage(uid, "QUALIFY")
            text = (
                "빠르게 도와드리겠습니다. 핵심만 확인하겠습니다.\n"
                "1) 업무 종류/지역\n2) 희망 기한(급함/보통/여유)\n3) 대략 예산대(선택)\n\n"
                "예: 일반음식점 영업신고/아산시, 급함, 예산 30만"
            )
            return JSONResponse(content=respond(
                uid, text,
                [q("예시 자동입력", "일반음식점 영업신고/아산시, 급함, 예산 30만"),
                 q("상담 패스·바로 연락처", "연락처 남길게")],
                force_contact=True
            ))

        # 단계별 처리 (이 네 단계만 연락카드 노출)
        if stage == "QUALIFY":
            put_lead(uid, brief=user_input)
            to_stage(uid, "OFFER")
            text = (
                f"접수 내용 요약: {user_input}\n\n"
                "대략 소요: 2~5영업일, 수임료: 20~60만(추정, 난이도·지역 따라 상이).\n"
                "진행 원하시면 '이름/휴대폰/통화 시간대'를 남겨주세요."
            )
            return JSONResponse(content=respond(
                uid, text,
                [q("연락처 남기기", "이름 홍길동, 010-1234-5678, 오늘 16~18시 가능"),
                 q("서류 체크리스트", "서류 체크리스트"),
                 q("비용 자세히", "상세 비용 가이드")],
                force_contact=True
            ))

        if stage == "OFFER":
            if "체크리스트" in user_input:
                to_stage(uid, "ANSWER")
                return JSONResponse(content=respond(
                    uid,
                    "기본 서류 체크리스트\n- 신분증 사본\n- 임대차계약서\n- 사업자등록증(해당 시)\n- 도면/시설 사진\n\n"
                    "계속 진행하시겠습니까? 연락처를 남겨주세요.",
                    [q("연락처 남기기", "이름 홍길동, 010-1234-5678, 내일 오전 통화")],
                    force_contact=True
                ))
            if "비용" in user_input:
                return JSONResponse(content=respond(
                    uid,
                    "수임료 가이드(추정)\n- 기본 대행 20~40만\n- 현장 동행/보완 40~80만\n- 급행/주말 별도 협의",
                    [q("연락처 남기기", "이름 홍길동, 010-1234-5678, 오늘 16~18시"),
                     q("상담 예약", "상담 예약")],
                    force_contact=True
                ))
            # 연락처 파싱
            name, phone, timewin = extract_contact(user_input)
            if not phone:
                return JSONResponse(content=respond(
                    uid,
                    "연락처 형식 예시: 이름 홍길동, 010-1234-5678, 내일 10~12시",
                    [q("예시 자동입력", "이름 홍길동, 010-1234-5678, 내일 10~12시")],
                    force_contact=True
                ))
            put_lead(uid, name=name, phone=phone, timewin=timewin)
            to_stage(uid, "CAPTURE")
            return JSONResponse(content=respond(
                uid,
                f"확인: {name} / {phone} / {timewin or '미지정'}\n"
                "개인정보 동의(필수): 상담·견적 안내 목적, 1년 보관. 동의하시면 '동의' 입력.",
                [q("동의", "동의"), q("동의 안함", "동의 안함")],
                force_contact=True
            ))

        if stage == "CAPTURE":
            if "동의" in user_input:
                to_stage(uid, "CONFIRM")
                save_to_crm(SESSIONS[uid]["lead"])
                return JSONResponse(content=respond(
                    uid,
                    "접수 완료. 담당자가 연락드리겠습니다.",
                    [q("지금 전화 원함", "지금 통화 연결"), q("카톡 진행", "카톡 진행")],
                    force_contact=True
                ))
            else:
                to_stage(uid, "OFFER")
                return JSONResponse(content=respond(
                    uid,
                    "동의가 없으면 연락드릴 수 없습니다.",
                    [q("동의", "동의"), q("익명 문의", "비용 자세히")],
                    force_contact=True
                ))

        if stage == "CONFIRM":
            to_stage(uid, "ANSWER")
            return JSONResponse(content=respond(
                uid,
                "감사합니다. 진행하겠습니다.",
                [q("진행 현황", "진행 상황 알려줘"), q("견적서", "견적서 발급")],
                force_contact=True
            ))

        # 기본 응답(정보만) → 연락카드 숨김
        reply_text = await safe_answer(user_input)
        reply_text += "\n\n—\n지금 바로 맡기시겠습니까?"
        return JSONResponse(content=respond(
            uid, reply_text,
            [q("견적 요청", "견적"), q("상담 예약", "상담"), q("서류 체크리스트", "서류 체크리스트")],
            force_contact=False
        ))

    # 오류 시에도 팝업 남발 금지(카드 숨김)
    except openai.AuthenticationError:
        return JSONResponse(content=respond(
            uid, "지금은 상담 안내만 가능해요. 아래에서 선택해 주세요.",
            [q("견적 요청", "견적"), q("상담 예약", "상담")],
            force_contact=False
        ))
    except openai.RateLimitError:
        return JSONResponse(content=respond(
            uid, "잠시 후 다시 시도해 주세요.(호출 한도) 아래에서 바로 진행 가능합니다.",
            [q("견적 요청", "견적"), q("상담 예약", "상담")],
            force_contact=False
        ))
    except openai.APIError as e:
        return JSONResponse(content=respond(
            uid, "현재 응답 지연이 있어요. 아래에서 바로 진행 가능합니다.",
            [q("견적 요청", "견적"), q("상담 예약", "상담")],
            force_contact=False
        ))
    except Exception as e:
        return JSONResponse(content=respond(
            uid, f"일시적 오류입니다. 아래에서 바로 진행 가능합니다.",
            [q("견적 요청", "견적"), q("상담 예약", "상담")],
            force_contact=False
        ))
