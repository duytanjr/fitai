"""Cache của services/meal_safety_ai.analyze_hidden_meal_risks.

Chỉ cache câu trả lời hợp lệ (kể cả rỗng). Lỗi, timeout, hết hạn mức, JSON hỏng thì không cache,
lần gọi sau gọi lại LLM. Log lỗi không chứa tên món, điều kiêng, bệnh lý.
Dùng LLM giả, không cần mạng.
"""
import asyncio
import logging
from types import SimpleNamespace

import pytest

from services import meal_safety_ai

DIETARY = "Dị ứng hải sản"
CONDITIONS = ["hypertension"]
FOODS = ["Lẩu Thái", "Bánh xèo"]


class _FakeLLM:
    """Trả lần lượt từng phần tử trong `replies`; phần tử là Exception thì raise, là số thì ngủ."""

    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    async def ainvoke(self, _messages):
        reply = self.replies[min(self.calls, len(self.replies) - 1)]
        self.calls += 1
        if isinstance(reply, BaseException):
            raise reply
        if isinstance(reply, (int, float)):
            await asyncio.sleep(reply)
            return SimpleNamespace(content='{"allergen_suspects": [], "habit_suspects": []}')
        return SimpleNamespace(content=reply)


@pytest.fixture
def fake_llm(monkeypatch):
    meal_safety_ai.clear_ai_safety_cache()
    monkeypatch.setattr(meal_safety_ai, "has_llm_credentials", lambda: True)
    holder = {}

    def install(replies):
        llm = _FakeLLM(replies)
        holder["llm"] = llm
        monkeypatch.setattr(meal_safety_ai, "build_chat_llm", lambda **_: llm)
        return llm

    yield install
    meal_safety_ai.clear_ai_safety_cache()


async def _run():
    return await meal_safety_ai.analyze_hidden_meal_risks(DIETARY, CONDITIONS, FOODS)


VALID_SUSPECT = (
    '{"allergen_suspects": [{"food": "Lẩu Thái", "reason": "thường có tôm, mực"}], "habit_suspects": []}'
)
VALID_EMPTY = '{"allergen_suspects": [], "habit_suspects": []}'


def test_timeout_constant_is_20_seconds():
    assert meal_safety_ai.MEAL_SAFETY_AI_TIMEOUT_SECONDS == 20.0


async def test_error_not_cached_and_next_call_retries(fake_llm):
    llm = fake_llm([RuntimeError("provider down"), VALID_SUSPECT])
    assert await _run() == []
    assert len(meal_safety_ai._RISK_CACHE) == 0
    out = await _run()
    assert llm.calls == 2
    assert [w["id"] for w in out] == ["ai_allergy_suspect"]


async def test_timeout_not_cached_and_next_call_retries(fake_llm, monkeypatch):
    monkeypatch.setattr(meal_safety_ai, "MEAL_SAFETY_AI_TIMEOUT_SECONDS", 0.01)
    llm = fake_llm([1.0, VALID_EMPTY])
    assert await _run() == []
    assert len(meal_safety_ai._RISK_CACHE) == 0
    assert await _run() == []
    assert llm.calls == 2
    assert len(meal_safety_ai._RISK_CACHE) == 1


async def test_quota_error_not_cached(fake_llm):
    llm = fake_llm([RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded"), VALID_EMPTY])
    assert await _run() == []
    assert len(meal_safety_ai._RISK_CACHE) == 0
    await _run()
    assert llm.calls == 2


async def test_valid_empty_answer_is_cached(fake_llm):
    llm = fake_llm([VALID_EMPTY, RuntimeError("không được gọi lần hai")])
    assert await _run() == []
    assert len(meal_safety_ai._RISK_CACHE) == 1
    assert await _run() == []
    assert llm.calls == 1


async def test_valid_suspect_answer_is_cached(fake_llm):
    llm = fake_llm([VALID_SUSPECT])
    first = await _run()
    second = await _run()
    assert llm.calls == 1
    assert first == second and first[0]["id"] == "ai_allergy_suspect"


@pytest.mark.parametrize("bad", [
    "xin lỗi, tôi không chắc",                     # không có JSON
    '{"allergen_suspects": [ {"food": ',            # JSON cụt
    "{}",                                           # thiếu cả hai khoá
    '{"allergen_suspects": "Lẩu Thái"}',            # sai kiểu
    '["Lẩu Thái"]',                                 # không phải object
    "",                                             # rỗng
])
async def test_broken_json_not_cached(fake_llm, bad):
    llm = fake_llm([bad, VALID_EMPTY])
    assert await _run() == []
    assert len(meal_safety_ai._RISK_CACHE) == 0
    await _run()
    assert llm.calls == 2
    assert len(meal_safety_ai._RISK_CACHE) == 1


@pytest.mark.parametrize("reply, kind", [
    (RuntimeError("provider down"), "other"),
    (RuntimeError("429 quota exceeded"), "quota"),
    ("không phải JSON", "parse"),
    (1.0, "timeout"),
])
async def test_error_log_is_warning_without_health_data(fake_llm, monkeypatch, caplog, reply, kind):
    monkeypatch.setattr(meal_safety_ai, "MEAL_SAFETY_AI_TIMEOUT_SECONDS", 0.01)
    fake_llm([reply])
    with caplog.at_level(logging.WARNING, logger=meal_safety_ai.logger.name):
        await _run()
    records = [r for r in caplog.records if r.name == meal_safety_ai.logger.name]
    assert len(records) == 1
    rec = records[0]
    assert rec.levelno == logging.WARNING
    text = rec.getMessage()
    assert f"kind={kind}" in text
    assert "error=" in text
    for secret in [*FOODS, DIETARY, "hải sản", "hypertension", "Lẩu", "tôm"]:
        assert secret not in text


# ── Tên món bị AI rút gọn (bỏ phần khẩu phần trong ngoặc) ────────────────────
HU_TIEU = "Hủ tiếu Nam Vang (1 tô ≈ 500 g)"
COM_GA = "Cơm gà (1 đĩa ≈ 400 g)"


async def _run_hu_tieu():
    return await meal_safety_ai.analyze_hidden_meal_risks(
        "Dị ứng hải sản (tôm, cua, mực)", [], [COM_GA, HU_TIEU]
    )


@pytest.mark.parametrize("ai_name", [
    "Hủ tiếu Nam Vang",            # bỏ ngoặc
    "hủ tiếu   nam vang ",          # khác hoa thường, thừa khoảng trắng
    "Hủ tiếu Nam Vang (1 tô)",     # ngoặc cuối khác
])
async def test_shortened_food_name_still_warns_with_original_name(fake_llm, ai_name):
    reply = (
        '{"allergen_suspects": [{"food": "%s", "reason": "thường có tôm"}], "habit_suspects": []}' % ai_name
    )
    fake_llm([reply])
    out = await _run_hu_tieu()
    assert [w["id"] for w in out] == ["ai_allergy_suspect"]
    assert HU_TIEU in out[0]["message"]           # hiển thị tên GỐC trong DB
    assert len(meal_safety_ai._RISK_CACHE) == 1


async def test_unrelated_food_name_is_dropped_and_not_cached(fake_llm):
    unrelated = (
        '{"allergen_suspects": [{"food": "Lẩu Thái", "reason": "thường có tôm"}], "habit_suspects": []}'
    )
    llm = fake_llm([unrelated, VALID_EMPTY])
    assert await _run_hu_tieu() == []
    assert len(meal_safety_ai._RISK_CACHE) == 0   # nghi ngờ bị lọc hết → không cache
    assert await _run_hu_tieu() == []
    assert llm.calls == 2                          # lần sau gọi lại AI
    assert len(meal_safety_ai._RISK_CACHE) == 1   # rỗng thật thì cache


async def test_dropped_suspect_logged_as_parse_without_health_data(fake_llm, caplog):
    fake_llm(['{"allergen_suspects": [{"food": "Món khác", "reason": "tôm"}], "habit_suspects": []}'])
    with caplog.at_level(logging.WARNING, logger=meal_safety_ai.logger.name):
        await _run_hu_tieu()
    text = " ".join(r.getMessage() for r in caplog.records if r.name == meal_safety_ai.logger.name)
    assert "kind=parse" in text
    for secret in ["Hủ tiếu", "Cơm gà", "hải sản", "tôm", "Món khác"]:
        assert secret not in text


async def test_true_empty_answer_for_hu_tieu_is_cached(fake_llm):
    llm = fake_llm([VALID_EMPTY, RuntimeError("không được gọi lần hai")])
    assert await _run_hu_tieu() == []
    assert await _run_hu_tieu() == []
    assert llm.calls == 1
    assert len(meal_safety_ai._RISK_CACHE) == 1


async def test_habit_suspects_ignored_without_relevant_condition_still_cached(fake_llm):
    """Không khai báo bệnh lý liên quan: habit_suspects bị bỏ qua hợp lệ, không coi là phản hồi hỏng."""
    reply = (
        '{"allergen_suspects": [], "habit_suspects": '
        '[{"food": "%s", "code": "hypertension", "reason": "nước lèo mặn"}]}' % HU_TIEU
    )
    llm = fake_llm([reply, RuntimeError("không được gọi lần hai")])
    assert await _run_hu_tieu() == []
    assert await _run_hu_tieu() == []
    assert llm.calls == 1
