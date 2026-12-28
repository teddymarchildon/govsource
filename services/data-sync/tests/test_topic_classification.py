import json

import pytest

import classify_topics


TOPICS = [
    {
        "slug": "health",
        "name": "Health",
        "description": "Federal health policy.",
    },
    {
        "slug": "taxes",
        "name": "Taxes",
        "description": "Federal tax policy.",
    },
]


def completed_response(classification=None, *, response_id="resp_test"):
    if classification is None:
        classification = {
            "primary_topic": "health",
            "topics": [
                {
                    "slug": "health",
                    "confidence": 0.94,
                    "rationale": "The rule governs health coverage.",
                }
            ],
        }
    return {
        "id": response_id,
        "status": "completed",
        "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120},
        "output": [
            {
                "type": "message",
                "content": [
                    {
                        "type": "output_text",
                        "text": json.dumps(classification),
                    }
                ],
            }
        ],
    }


def test_response_payload_uses_strict_canonical_topic_schema():
    payload = classify_topics.response_payload(
        model="gpt-6-luna",
        system_prompt="Classify records",
        record={"title": "Health coverage rule"},
        topic_slugs=["health", "taxes"],
    )

    assert payload["model"] == "gpt-6-luna"
    assert payload["reasoning"] == {"effort": "none"}
    assert payload["store"] is False
    output_format = payload["text"]["format"]
    assert output_format["strict"] is True
    assert output_format["schema"]["properties"]["primary_topic"]["enum"] == [
        "health",
        "taxes",
    ]
    assert output_format["schema"]["properties"]["topics"]["items"]["properties"][
        "slug"
    ]["enum"] == ["health", "taxes"]
    assert "must also appear once" in output_format["schema"]["properties"][
        "primary_topic"
    ]["description"]


def test_system_prompt_requires_primary_topic_in_topics_array():
    prompt = classify_topics.build_system_prompt(TOPICS)

    assert "topics array must include the primary topic exactly once" in prompt


def test_validate_classification_marks_exactly_one_primary():
    assignments = classify_topics.validate_classification(
        {
            "primary_topic": "health",
            "topics": [
                {
                    "slug": "health",
                    "confidence": 0.9349,
                    "rationale": "Primary",
                },
                {
                    "slug": "taxes",
                    "confidence": 0.71,
                    "rationale": "Secondary",
                },
            ],
        },
        ["health", "taxes"],
    )

    assert assignments == [
        {
            "slug": "health",
            "confidence": 0.935,
            "rationale": "Primary",
            "is_primary": True,
        },
        {
            "slug": "taxes",
            "confidence": 0.71,
            "rationale": "Secondary",
            "is_primary": False,
        },
    ]


@pytest.mark.parametrize(
    "value",
    [
        {
            "primary_topic": "health",
            "topics": [{"slug": "taxes", "confidence": 0.8, "rationale": "Tax"}],
        },
        {
            "primary_topic": "health",
            "topics": [{"slug": "health", "confidence": 1.2, "rationale": "Health"}],
        },
        {
            "primary_topic": "health",
            "topics": [
                {"slug": "health", "confidence": 0.8, "rationale": "Health"},
                {"slug": "health", "confidence": 0.7, "rationale": "Duplicate"},
            ],
        },
    ],
)
def test_validate_classification_rejects_invalid_results(value):
    with pytest.raises(classify_topics.ClassificationError):
        classify_topics.validate_classification(value, ["health", "taxes"])


def test_openai_client_parses_structured_response_without_sdk_dependency():
    class Response:
        ok = True
        status_code = 200
        headers = {}

        @staticmethod
        def json():
            return completed_response()

    class Session:
        def post(self, url, **kwargs):
            assert url == classify_topics.OPENAI_RESPONSES_URL
            assert kwargs["headers"]["Authorization"] == "Bearer secret"
            assert kwargs["json"]["text"]["format"]["type"] == "json_schema"
            return Response()

    result = classify_topics.OpenAIResponsesClient(
        "secret", "gpt-6-luna", session=Session()
    ).classify(
        system_prompt="Classify",
        record={"title": "Health coverage rule"},
        topic_slugs=["health", "taxes"],
    )

    assert result.response_id == "resp_test"
    assert result.assignments[0]["slug"] == "health"
    assert result.assignments[0]["is_primary"] is True
    assert result.usage["total_tokens"] == 120


def test_openai_client_retries_semantically_invalid_classification():
    invalid = {
        "primary_topic": "health",
        "topics": [
            {"slug": "taxes", "confidence": 0.6, "rationale": "Tax policy."}
        ],
    }
    responses = [
        completed_response(invalid, response_id="resp_invalid"),
        completed_response(response_id="resp_corrected"),
    ]

    class Response:
        ok = True
        status_code = 200
        headers = {}

        def __init__(self, body):
            self.body = body

        def json(self):
            return self.body

    class Session:
        def __init__(self):
            self.payloads = []

        def post(self, url, **kwargs):
            self.payloads.append(kwargs["json"])
            return Response(responses[len(self.payloads) - 1])

    session = Session()
    result = classify_topics.OpenAIResponsesClient(
        "secret",
        "gpt-6-luna",
        session=session,
        max_validation_attempts=3,
    ).classify(
        system_prompt="Classify",
        record={"title": "Health coverage rule"},
        topic_slugs=["health", "taxes"],
    )

    assert len(session.payloads) == 2
    retry_content = session.payloads[1]["input"][1]["content"]
    assert "Primary topic is absent from the topics array" in retry_content
    assert result.response_id == "resp_corrected"
    assert result.assignments[0]["is_primary"] is True


def test_openai_client_stops_after_validation_attempt_limit():
    invalid = {
        "primary_topic": "health",
        "topics": [
            {"slug": "taxes", "confidence": 0.6, "rationale": "Tax policy."}
        ],
    }

    class Response:
        ok = True
        status_code = 200
        headers = {}

        @staticmethod
        def json():
            return completed_response(invalid)

    class Session:
        calls = 0

        def post(self, url, **kwargs):
            self.calls += 1
            return Response()

    session = Session()
    client = classify_topics.OpenAIResponsesClient(
        "secret",
        "gpt-6-luna",
        session=session,
        max_validation_attempts=2,
    )

    with pytest.raises(
        classify_topics.ClassificationError,
        match="Primary topic is absent from the topics array",
    ):
        client.classify(
            system_prompt="Classify",
            record={"title": "Health coverage rule"},
            topic_slugs=["health", "taxes"],
        )

    assert session.calls == 2


def test_agency_source_excerpt_combines_abstract_and_stored_html():
    class Bucket:
        def download(self, path):
            assert path == "html/example.html"
            return b"<h1>Rule body</h1><p>Coverage requirements.</p>"

    class Storage:
        def from_(self, bucket):
            assert bucket == "agency-docs"
            return Bucket()

    class Supabase:
        storage = Storage()

    candidate = classify_topics.Candidate(
        record_type="agency_document",
        record_id=10,
        source_updated_at="2026-08-23T12:00:00+00:00",
        record_data={
            "abstract": "Agency abstract.",
            "html_file_path": "html/example.html",
        },
    )

    excerpt = classify_topics.source_excerpt(
        Supabase(), candidate, max_source_chars=200
    )
    assert "Agency abstract." in excerpt
    assert "Rule body" in excerpt
    assert "Coverage requirements." in excerpt


def test_fetch_candidates_calls_bounded_rpc():
    class Query:
        data = [
            {
                "record_type": "cluster",
                "record_id": 42,
                "source_updated_at": "2026-08-23T12:00:00+00:00",
                "record_data": {"case_name": "Example v. United States"},
            }
        ]

        def execute(self):
            return self

    class Supabase:
        def rpc(self, name, params):
            assert name == "get_topic_classification_candidates"
            assert params == {
                "p_limit": 100,
                "p_lookback_days": 90,
                "p_record_type": "all",
            }
            return Query()

    candidates = classify_topics.fetch_candidates(
        Supabase(), limit=100, lookback_days=90, record_type="all"
    )
    assert candidates[0].record_type == "cluster"
    assert candidates[0].record_id == 42


def test_persist_classification_uses_atomic_rpc():
    captured = {}

    class Query:
        data = 1

        def execute(self):
            return self

    class Supabase:
        def rpc(self, name, params):
            captured["name"] = name
            captured["params"] = params
            return Query()

    candidate = classify_topics.Candidate(
        record_type="cluster",
        record_id=42,
        source_updated_at="2026-08-23T12:00:00+00:00",
        record_data={},
    )
    classification = classify_topics.Classification(
        assignments=[
            {
                "slug": "health",
                "confidence": 0.9,
                "rationale": "Health dispute",
                "is_primary": True,
            }
        ],
        response_id="resp_test",
        usage={"total_tokens": 120},
    )

    assert (
        classify_topics.persist_classification(
            Supabase(),
            candidate,
            classification,
            model="gpt-6-luna",
            fingerprint="abc123",
        )
        == 1
    )
    assert captured["name"] == "replace_ai_topic_assignments"
    assert captured["params"]["p_metadata"]["content_sha256"] == "abc123"
    assert captured["params"]["p_assignments"][0]["is_primary"] is True


@pytest.mark.parametrize("status,calls", [(404, 1), (401, 1), (400, 3)])
def test_rejected_model_or_key_stops_the_batch(monkeypatch, status, calls):
    class Response:
        ok = False
        status_code = status
        headers = {}
        text = "rejected"

    class Session:
        count = 0

        def post(self, url, **kwargs):
            self.count += 1
            return Response()

    session = Session()
    monkeypatch.setattr(classify_topics, "classification_input", lambda *a, **k: {"title": "Rule"})
    candidates = [classify_topics.Candidate("agency_document", i, "2026-12-27", {}) for i in range(3)]
    stats = classify_topics.classify_candidates(
        None,
        classify_topics.OpenAIResponsesClient("secret", "retired-model", session=session),
        candidates,
        [{"slug": "health", "name": "Health", "description": "Health"}],
        max_source_chars=100,
        write=True,
    )
    assert session.count == stats.failed == calls


@pytest.mark.parametrize(
    "error,calls,failed,pauses",
    [
        ({"code": "credit_balance_exhausted", "type": "insufficient_quota"}, 1, 1, 0),
        ({"code": "project_spend_limit_exceeded", "type": "requests"}, 1, 1, 0),
        # A temporary rate limit still retries, and still moves on to the next record.
        ({"code": "rate_limit_exceeded", "type": "rate_limit_error"}, 6, 3, 3),
        (None, 6, 3, 3),
    ],
)
def test_exhausted_credit_stops_the_batch_but_rate_limits_retry(
    monkeypatch, caplog, error, calls, failed, pauses
):
    class Response:
        ok = False
        status_code = 429
        headers = {}
        text = "rejected"

        def json(self):
            if error is None:
                raise ValueError("not JSON")
            return {"error": error}

    class Session:
        count = 0

        def post(self, url, **kwargs):
            self.count += 1
            return Response()

    session = Session()
    sleeps = []
    monkeypatch.setattr(classify_topics.time, "sleep", sleeps.append)
    monkeypatch.setattr(classify_topics, "classification_input", lambda *a, **k: {"title": "Rule"})
    candidates = [classify_topics.Candidate("agency_document", i, "2026-12-27", {}) for i in range(3)]
    stats = classify_topics.classify_candidates(
        None,
        classify_topics.OpenAIResponsesClient("secret", "gpt-6-luna", session=session, max_attempts=2),
        candidates,
        [{"slug": "health", "name": "Health", "description": "Health"}],
        max_source_chars=100,
        write=True,
    )
    assert (session.count, stats.failed, len(sleeps)) == (calls, failed, pauses)
    assert ("check OpenAI credit" in caplog.text) == (calls == 1)


def test_court_case_without_opinion_text_is_skipped_without_a_call(monkeypatch):
    class OpenAI:
        def classify(self, **_kwargs):
            raise AssertionError("must not classify from the case name alone")

    monkeypatch.setattr(classify_topics, "source_excerpt", lambda *a, **k: "")
    stats = classify_topics.classify_candidates(
        None,
        OpenAI(),
        [classify_topics.Candidate("cluster", 1, "2026-12-27", {"case_name": "A v. B", "opinions": []})],
        TOPICS,
        max_source_chars=100,
        write=True,
    )
    assert (stats.skipped, stats.failed, stats.written) == (1, 0, 0)
