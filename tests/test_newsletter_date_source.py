import json
from datetime import date

import pytest
from test_openai_adapter import StubOpenAINewsletterAdapter, _valid_response

from app.schemas import DateCandidate, NewsletterAnalysisRequest
from app.services.newsletter_date_source import (
    explicit_date_weekday_warning,
    source_date_warning,
    source_span,
)
from app.services.newsletter_extractor import _extract_candidate_backed_items, _extract_items
from app.services.newsletter_prompt import ANALYSIS_RESPONSE_SCHEMA, build_prompt_messages


def candidate(text, value, day):
    start = text.index(value)
    return DateCandidate(
        candidateId="source",
        originalText=value,
        normalizedDate=day,
        startOffset=start,
        endOffset=start + len(value),
    )


@pytest.mark.parametrize(
    "text,value,day,kind,expected",
    [
        (
            "신청 2025년 12월 17일",
            "2025년 12월 17일",
            "2026-12-17",
            "deadline",
            "SOURCE_DATE_CONFLICT",
        ),
        (
            "신청 2025년 12월 17일(수) ~ 19일(금)",
            "19일",
            "2026-12-19",
            "deadline",
            "SOURCE_DATE_CONFLICT",
        ),
        ("신청 2025년 12월 17일(수) ~ 19일(금)", "19일", "2025-12-19", "deadline", None),
        (
            "신청 2025년 12월 17일(수) ~ 19일(목)",
            "19일",
            "2025-12-19",
            "deadline",
            "SOURCE_WEEKDAY_CONFLICT",
        ),
        ("신청 9월 4일 ~ 9월 8일", "9월 4일", "2026-09-04", "deadline", "DEADLINE_RANGE_START"),
        ("운영 9월 4일 ~ 9월 8일", "9월 4일", "2026-09-04", "schedule", None),
        ("제출 9월 8일", "9월 8일", "2026-09-04", "deadline", "SOURCE_DATE_CONFLICT"),
        ("2025학년도 안내\n행사 2026년 1월 8일", "2026년 1월 8일", "2026-01-08", "schedule", None),
        ("기간 2025년 12월 29일 ~ 1월 2일", "1월 2일", "2026-01-02", "deadline", None),
        (
            "기간 2025년 12월 29일 ~ 2026년 1월 2일",
            "2026년 1월 2일",
            "2026-01-02",
            "deadline",
            None,
        ),
        ("발행 2025년 12월 17일\n행사 1월 8일", "1월 8일", "2026-01-08", "schedule", None),
        ("납부 12월 30일(화)", "12월 30일", "2026-12-30", "deadline", "SOURCE_WEEKDAY_CONFLICT"),
        ("납부 12월 30일(화)", "12월 30일", "2025-12-30", "deadline", None),
        (
            "납부 12월 30일(화)",
            "12월 30일(화)",
            "2026-12-30",
            "deadline",
            "SOURCE_WEEKDAY_CONFLICT",
        ),
        ("행사 2026.9.10.(목)", "2026.9.10", "2026-09-10", "schedule", None),
        ("행사 2026.9.10.\n(금) 안내", "2026.9.10", "2026-09-10", "schedule", None),
        ("행사 2026.11.6.(목)", "2026.11.6", "2026-11-06", "schedule", None),
    ],
)
def test_source_date_guards(text, value, day, kind, expected):
    assert source_date_warning(text, candidate(text, value, day), kind) == expected


def test_unresolved_source_candidate_is_preserved_without_inventing_year():
    text = "상담은 5/10에 진행됩니다."
    unresolved = candidate(text, "5/10", None)
    request = NewsletterAnalysisRequest(originalText=text, dateCandidates=[unresolved])

    assert request.date_candidates[0].original_text == "5/10"
    assert request.date_candidates[0].normalized_date is None
    assert "normalizedDate: null" in build_prompt_messages(request)[1]["content"]
    assert source_date_warning(text, unresolved, "schedule") == "UNRESOLVED_DATE_CANDIDATE"
    item = _extract_candidate_backed_items(text, request)[0]
    assert item.date_status == "ambiguous"
    assert item.datetime is None
    assert item.selected_date_candidate is None


def test_unresolved_candidates_in_same_evidence_keep_distinct_source_positions():
    text = "상담 5/10, 체험학습 5/12"
    first = candidate(text, "5/10", None)
    second = candidate(text, "5/12", None)
    second.candidate_id = "second"
    duplicate = first.model_copy(update={"candidate_id": "duplicate"})
    request = NewsletterAnalysisRequest(
        originalText=text, dateCandidates=[first, second, duplicate]
    )

    items = _extract_items(request)

    assert len(items) == 2
    assert all(item.date_status == "ambiguous" for item in items)


@pytest.mark.parametrize(
    "kind,expected", [("deadline", "DEADLINE_RANGE_START"), ("schedule", None)]
)
def test_range_start_with_weekday_and_parenthesized_opening_time(kind, expected):
    text = "신청기간: 2026.9.14.(월) (11:00부터 접수가능) ~ 9.18.(금) 15:00"
    value = candidate(text, "2026.9.14", "2026-09-14")
    assert source_date_warning(text, value, kind) == expected


def test_parentheses_without_range_do_not_reject_deadline():
    text = "마감: 2026.9.14.(월) (11:00까지 접수가능)"
    value = candidate(text, "2026.9.14", "2026-09-14")
    assert source_date_warning(text, value, "deadline") is None


def test_prompt_covers_observed_live_failures():
    prompt = build_prompt_messages(NewsletterAnalysisRequest(originalText="안내"))[0]["content"]
    for rule in (
        "온라인 조사/설문 참여 기간은 응답 제출 deadline 하나",
        "읽기 행동을 누락하는 것은 다르다",
        "보호자가 '이체하기'로 작성하지 않는다",
        "이상/이하와 초과/미만은 서로 바꾸지 않는다",
        "신청과 납부는 각각 연도를 검증한다",
    ):
        assert rule in prompt


def test_utf16_offsets_and_repeated_dates():
    text = "😀 신청 9월 4일\n발행 9월 4일"
    value = candidate(text, "9월 4일", "2026-09-04")
    value.start_offset += 1
    value.end_offset += 1
    assert source_span(text, value) == (5, 10)
    value.start_offset = 0
    value.end_offset = 0
    assert source_span(text, value) is None


def test_source_conflict_preserves_actions_and_summary_without_extra_call():
    text = "신청 기간: 2025년 12월 17일(수) ~ 19일(금)"
    value = candidate(text, "19일", "2026-12-19")
    raw = _valid_response()
    raw["items"][0].update(
        type="deadline",
        datetime="2026-12-19",
        selectedDateCandidate={
            "index": 0,
            "candidateId": "source",
            "originalText": "19일",
            "normalizedDate": "2026-12-19",
        },
    )
    adapter = StubOpenAINewsletterAdapter([{"output_text": json.dumps(raw)}])
    result = adapter.analyze(NewsletterAnalysisRequest(originalText=text, dateCandidates=[value]))
    assert len(adapter.payloads) == 1
    assert result.items[0].date_status == "ambiguous"
    assert result.items[0].datetime is None
    assert (
        result.items[0].checklist_items[0].content
        == raw["items"][0]["checklistItems"][0]["content"]
    )
    assert result.summary == raw["summary"]
    assert result.meta["dateValidationWarnings"][0]["code"] == "SOURCE_DATE_CONFLICT"
    assert value.normalized_date == date(2026, 12, 19)


def test_weekday_conflict_downgrades_wrong_year_but_preserves_content():
    text = "앨범비 납부 기간: 12월 29일(월) ~ 30일(화)"
    value = candidate(text, "30일", "2026-12-30")
    raw = _valid_response()
    raw["items"][0].update(
        type="deadline",
        datetime="2026-12-30",
        selectedDateCandidate={
            "index": 0,
            "candidateId": "source",
            "originalText": "30일",
            "normalizedDate": "2026-12-30",
        },
    )
    result = StubOpenAINewsletterAdapter([{"output_text": json.dumps(raw)}]).analyze(
        NewsletterAnalysisRequest(originalText=text, dateCandidates=[value])
    )
    assert result.items[0].date_status == "ambiguous"
    assert result.items[0].checklist_items
    assert result.meta["dateValidationWarnings"] == [
        {"itemIndex": 0, "code": "SOURCE_WEEKDAY_CONFLICT"}
    ]


def test_explicit_date_survives_weekday_typo_with_nonblocking_warning():
    text = "창의과학대회 일시: 2026.11.6.(목)"
    value = candidate(text, "2026.11.6", "2026-11-06")
    assert explicit_date_weekday_warning(text, value) == "SOURCE_WEEKDAY_TYPO"
    raw = _valid_response()
    raw["items"][0].update(
        type="schedule",
        datetime="2026-11-06",
        selectedDateCandidate={
            "index": 0,
            "candidateId": "source",
            "originalText": "2026.11.6",
            "normalizedDate": "2026-11-06",
        },
    )
    result = StubOpenAINewsletterAdapter([{"output_text": json.dumps(raw)}]).analyze(
        NewsletterAnalysisRequest(originalText=text, dateCandidates=[value])
    )
    assert result.items[0].date_status == "confirmed"
    assert result.items[0].datetime == "2026-11-06"
    assert result.meta["dateValidationWarnings"] == [
        {"itemIndex": 0, "code": "SOURCE_WEEKDAY_TYPO"}
    ]


def test_analysis_schema_is_strict_compatible_at_every_object():
    def check(node):
        if not isinstance(node, dict):
            return
        if node.get("type") == "object" or "object" in node.get("type", []):
            assert node["additionalProperties"] is False
            assert set(node["required"]) == set(node["properties"])
        for child in node.values():
            if isinstance(child, dict):
                check(child)
            elif isinstance(child, list):
                for nested in child:
                    check(nested)

    check(ANALYSIS_RESPONSE_SCHEMA)
    payload = StubOpenAINewsletterAdapter([])._analysis_payload([])
    assert payload["text"]["format"]["strict"] is True


def test_prompt_includes_time_coverage_and_verified_source_context():
    text = "교육일시: 2026.10.3.(토) 9:00~12:00"
    request = NewsletterAnalysisRequest(
        originalText=text, dateCandidates=[candidate(text, "2026.10.3", "2026-10-03")]
    )
    system, user = build_prompt_messages(request)
    assert "YYYY-MM-DDTHH:MM:SS" in system["content"]
    assert "첫 번째 신청 마감을 찾았다고 멈추지 않는다" in system["content"]
    assert "자료 목록이나 영상 링크 소개만으로 시청 과제를 만들지 않는다" in system["content"]
    assert "sourceContext:" in user["content"]
    assert text in user["content"]
