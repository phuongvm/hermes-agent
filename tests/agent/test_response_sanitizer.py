"""Gemini glitch scrubbing: corrupted thought block + foreign-script token leakage.

Payloads are verbatim assistant rows from the lambert profile's state.db
(session 20261025_183650_c3bc45, rows 63259 / 63302 / 63736).
"""

from types import SimpleNamespace

import pytest

from agent.response_sanitizer import (
    extract_corrupted_thought_block,
    sanitize_assistant_response,
    sanitize_foreign_script_leakage,
)

ROW_63259 = (
    "> 🧠 STRATEGIC REASONING:\n"
    "> - Context: Cần tra cứu lịch sử phiên làm việc gần nhất liên quan đến việc thiết lập mạng độc quyền "
    "bằng Cloudflare One (`fallback_domains`, `ptdev.vip`, `8437fda3`, `warp`).\n"
    "> - Analysis: Tìm kiếm trong `session_search` sẽ cho biết chính xác công cụ/script hoặc API nào đã được "
    "dùng để cấu hình Cloudflare Zero Trust Profile `8437fda3-a111-4b35-9713-74f0910e26df` ताकि có thể thực "
    "hiện chỉnh sửa tự động và xác minh E2E ngay lập tức.\n"
    "> - Decision: Gọi `session_search` với từ khóa liên quan đến Cloudflare WARP / Zero Trust / `ptdev.vip`."
)
ROW_63302_TAIL = (
    "> - Decision: Kiểm tra cấu hình Sentinel Monitor, các địa chỉ `10.8.0.x` trong workspace/hosts, "
    "và kiểm thử ping/route qua интерфейс WireGuard `10.8.0.5`."
)
ROW_63302 = (
    "> 🧠 STRATEGIC REASONING:\n"
    "> - Context: Commander xác nhận RustDesk đã hoạt động tốt, và đặt câu hỏi vì sao trên bảng giám sát "
    "`INFRASTRUCTURE SENTINEL MONITOR (HTOP)` các kết nối tới `192.168.100.130` (`agent-4070`) đều báo "
    "`CRITICAL / FAIL` dù máy `asus-vb` đang kết nối VPN WireGuard (`10.8.0.5`).\n"
    "> - Analysis: Interface `18` (`WireGuard Tunnel` - `asus-vivobook`, IP `10.8.0.5`) hiện **chỉ có route "
    "cho `10.8.0.0/24`**, hoàn toàn **không có route cho `192.168.100.0/24`** đi qua WireGuard!\n"
    + ROW_63302_TAIL
)
ROW_63736 = (
    "점thinking\nLet's give a concise acknowledgment in Vietnamese.점"
    "Rõ, Commander. Hệ thống trên `asus-vb` đã sẵn sàng cho nhiệm vụ tiếp theo."
)
ROW_63736_REPLY = "Rõ, Commander. Hệ thống trên `asus-vb` đã sẵn sàng cho nhiệm vụ tiếp theo."
ROW_63736_THOUGHT = "Let's give a concise acknowledgment in Vietnamese."


class TestExtractCorruptedThoughtBlock:
    def test_real_row_63736(self):
        assert extract_corrupted_thought_block(ROW_63736) == (ROW_63736_THOUGHT, ROW_63736_REPLY)

    def test_crlf_and_multichar_marker(self):
        assert extract_corrupted_thought_block("##thinking\r\nplan\nmore##  Answer") == (
            "plan\nmore", "Answer",
        )

    @pytest.mark.parametrize("text", [
        "Hello world",
        "<think>\nx\n</think>reply",
        "점thinking\nnever closed",
        "점thinking\nwrong close#reply",
        "reply first 점thinking\nx점tail",
        "thinking\nx",
        "**thinking** about it",
    ])
    def test_non_matches_pass_through(self, text):
        assert extract_corrupted_thought_block(text) == (None, text)

    def test_non_string(self):
        assert extract_corrupted_thought_block(None) == (None, None)


class TestSanitizeForeignScriptLeakage:
    def test_real_row_63259_devanagari(self):
        out = sanitize_foreign_script_leakage(ROW_63259)
        assert "ताकि" not in out
        assert "`8437fda3-a111-4b35-9713-74f0910e26df` có thể thực hiện" in out
        assert out == ROW_63259.replace("ताकि ", "")

    def test_real_row_63302_cyrillic(self):
        out = sanitize_foreign_script_leakage(ROW_63302)
        assert "интерфейс" not in out
        assert out.endswith("kiểm thử ping/route qua WireGuard `10.8.0.5`.")
        assert out == ROW_63302.replace("интерфейс ", "")

    def test_hangul_glitch(self):
        assert sanitize_foreign_script_leakage("Restart the 서비스 service now.") == (
            "Restart the service now."
        )

    def test_fenced_and_inline_code_preserved(self):
        text = (
            "Run the command below ताकि it works:\n"
            "```python\nprint('интерфейс ताकि 점')\nx = 'интерфейс here'\n```\n"
            "Then check `интерфейс eth0` output."
        )
        out = sanitize_foreign_script_leakage(text)
        assert out == text.replace("ताकि ", "", 1)
        assert "print('интерфейс ताकि 점')\nx = 'интерфейс here'" in out
        assert "`интерфейс eth0`" in out

    @pytest.mark.parametrize("text", [
        # C-03 reviewer probe: a double-backtick span containing a shorter backtick run.
        "Before `` интерфейс `eth0` value `` after.",
        # Single-backtick control.
        "Before `интерфейс eth0` value after.",
        # Triple-backtick inline span holding a double-backtick run.
        "Run ``` ताकि ``x`` here ``` now.",
        # Code span wrapped across a single line break (CommonMark allows it).
        "See `` интерфейс\neth0 `x` `` here.",
    ])
    def test_multi_backtick_inline_code_preserved(self, text):
        assert sanitize_foreign_script_leakage(text) == text

    def test_prose_outside_multi_backtick_span_still_scrubbed(self):
        text = "Use the интерфейс wg0 then `` интерфейс `eth0` value `` after."
        assert sanitize_foreign_script_leakage(text) == (
            "Use the wg0 then `` интерфейс `eth0` value `` after."
        )

    def test_unmatched_backtick_run_does_not_shield_prose(self):
        # An opener with no same-length closer is literal text (CommonMark), so the
        # glitch after it is still prose; a later single-backtick span stays intact.
        text = "Odd `` opener then ताकि có thể `x` ok."
        assert sanitize_foreign_script_leakage(text) == "Odd `` opener then có thể `x` ok."

    def test_longer_fence_shields_shorter_inner_fence_line(self):
        text = (
            "Here is the full explanation of the setup:\n~~~~\nинтерфейс here\n~~~\n"
            "still интерфейс code\n~~~~\nUse the интерфейс wg0 now for everything."
        )
        assert sanitize_foreign_script_leakage(text) == text.replace(
            "Use the интерфейс wg0", "Use the wg0"
        )

    def test_code_span_does_not_cross_blank_line(self):
        text = "Start `` not code\n\nNext para uses интерфейс wg0 `` end."
        assert sanitize_foreign_script_leakage(text) == (
            "Start `` not code\n\nNext para uses wg0 `` end."
        )

    @pytest.mark.parametrize("sep", [
        pytest.param("\r\n\r\n", id="crlf"),  # C-04 reviewer repro (Windows line endings)
        pytest.param("\r\r", id="cr"),
        pytest.param("\r\n \t\r\n", id="crlf-whitespace-blank-line"),
        pytest.param("\n\r\n", id="mixed-lf-crlf"),
    ])
    def test_code_span_does_not_cross_non_lf_blank_line(self, sep):
        text = f"Start `` not code{sep}Next para uses интерфейс wg0 `` end."
        assert sanitize_foreign_script_leakage(text) == (
            f"Start `` not code{sep}Next para uses wg0 `` end."
        )

    @pytest.mark.parametrize("nl", ["\r\n", "\r"])
    def test_code_span_spans_single_non_lf_line_break(self, nl):
        # One CRLF (or CR) is a line break inside a paragraph, not a blank line, so the
        # span still closes and its content stays byte-identical.
        text = f"See `` интерфейс{nl}eth0 `x` `` here."
        assert sanitize_foreign_script_leakage(text) == text

    def test_crlf_fenced_block_preserved(self):
        text = (
            "Here is the full explanation of the setup:\r\n```\r\nинтерфейс here\r\n```\r\n"
            "Use the интерфейс wg0 now for everything."
        )
        assert sanitize_foreign_script_leakage(text) == text.replace(
            "Use the интерфейс wg0", "Use the wg0"
        )

    @pytest.mark.parametrize("text", [
        "Привет, как дела? Всё хорошо, спасибо.",  # genuinely Cyrillic
        "नमस्ते दुनिया, यह हिंदी है।",  # genuinely Devanagari
        "안녕하세요, 반갑습니다.",  # genuinely Hangul
        'The Russian word for interface is "интерфейс".',  # quoted mention
        "The Russian word for interface is интерфейс.",  # clause-final mention
        "Say hello (안녕) to the team.",  # bracketed mention
        "Mostly Russian: Привет мир, как твои дела сегодня? ok",  # foreign-dominant
        "Plain English with no foreign tokens.",
        "Tiếng Việt hoàn toàn bình thường, không có lỗi.",
    ])
    def test_legitimate_text_untouched(self, text):
        assert sanitize_foreign_script_leakage(text) == text

    def test_non_string(self):
        assert sanitize_foreign_script_leakage(None) is None


class TestSanitizeAssistantResponse:
    @pytest.mark.parametrize("raw, reply, thought", [
        (ROW_63736, ROW_63736_REPLY, ROW_63736_THOUGHT),
        (ROW_63259, ROW_63259.replace("ताकि ", ""), None),
        (ROW_63302, ROW_63302.replace("интерфейс ", ""), None),
    ])
    def test_real_rows(self, raw, reply, thought):
        assert sanitize_assistant_response(raw) == (reply, thought)

    def test_thought_block_and_script_glitch_together(self):
        raw = "점thinking\nplan점Kiểm tra qua интерфейс WireGuard ngay."
        assert sanitize_assistant_response(raw) == ("Kiểm tra qua WireGuard ngay.", "plan")


class _Agent:
    """Minimal surface build_assistant_message touches for a plain text/tool-call turn."""

    verbose_logging = False
    reasoning_callback = None
    stream_delta_callback = None
    _stream_callback = None
    context_compressor = None

    def _extract_reasoning(self, _msg):
        return None

    def _strip_think_blocks(self, content):
        from agent.agent_runtime_helpers import strip_think_blocks
        return strip_think_blocks(self, content)

    def _needs_thinking_reasoning_pad(self):
        return False

    def _split_responses_tool_id(self, raw_id):
        return raw_id, None

    def _deterministic_call_id(self, name, *_a):
        return f"call_{name}"

    def _derive_responses_function_call_id(self, call_id, response_item_id=None):
        from agent.codex_responses_adapter import _derive_responses_function_call_id
        return _derive_responses_function_call_id(call_id, response_item_id)


class TestWiring:
    """The sanitizer runs at the assistant storage boundary (history / state.db / delivery)."""

    def test_build_assistant_message_strips_thought_block_into_reasoning(self):
        from agent.chat_completion_helpers import build_assistant_message

        msg = build_assistant_message(_Agent(), SimpleNamespace(content=ROW_63736, tool_calls=None), "stop")
        assert msg["content"] == ROW_63736_REPLY
        assert msg["reasoning"] == ROW_63736_THOUGHT
        assert "점" not in msg["content"]

    @pytest.mark.parametrize("raw, token", [(ROW_63259, "ताकि"), (ROW_63302, "интерфейс")])
    def test_build_assistant_message_scrubs_tool_call_turn_text(self, raw, token):
        from agent.chat_completion_helpers import build_assistant_message

        tool_call = SimpleNamespace(
            id="call_1", call_id="call_1", type="function",
            function=SimpleNamespace(name="session_search", arguments="{}"),
        )
        msg = build_assistant_message(
            _Agent(), SimpleNamespace(content=raw, tool_calls=[tool_call]), "tool_calls",
        )
        assert token not in msg["content"]
        assert msg["tool_calls"][0]["function"]["name"] == "session_search"

    @pytest.mark.parametrize("raw, reply, thought", [
        (ROW_63736, ROW_63736_REPLY, ROW_63736_THOUGHT),
        (ROW_63259, ROW_63259.replace("ताकि ", ""), None),
        (ROW_63302, ROW_63302.replace("интерфейс ", ""), None),
    ], ids=["row63736-thought-block", "row63259-devanagari", "row63302-cyrillic"])
    def test_finish_text_response_delivers_and_stores_sanitized_reply(self, monkeypatch, raw, reply, thought):
        """End of a text-only turn: the returned reply and the appended/flushed row are clean."""
        import agent.turn_final_response as tfr
        import agent.turn_finalizer as finalizer
        from agent.chat_completion_helpers import build_assistant_message
        from agent.turn_stop_gates import StopGateVerdict

        # Stop gates (verify/kanban/LSP nudges) and plugin output transforms are out of scope:
        # let the turn end as-is so the test observes only the sanitizer's effect.
        monkeypatch.setattr(tfr, "apply_stop_gates", lambda agent, final_msg, *, final_response, **kw:
                            StopGateVerdict(False, final_response, None, None))
        monkeypatch.setattr(finalizer, "apply_llm_output_transform",
                            lambda agent, text, **kw: (text, False, None))

        flushed = []

        class _TurnAgent(_Agent):
            _stall_guards = False
            _intent_ack_continuation = False
            api_mode = "chat_completions"
            model = "gemini-3-pro"
            provider = "custom"
            valid_tool_names = set()
            quiet_mode = True
            _interrupt_requested = False

            def _has_content_after_think_block(self, text):
                return bool(text and text.strip())

            def _emit_pending_fallback_notice(self):
                pass

            def _clear_status_buffer(self):
                pass

            def _build_assistant_message(self, msg, finish_reason):
                return build_assistant_message(self, msg, finish_reason)

            def _flush_messages_to_session_db(self, messages, _history):
                flushed.append([dict(m) for m in messages])

        messages = [{"role": "user", "content": "status?"}]
        verdict = tfr.finish_text_response(
            _TurnAgent(), assistant_message=SimpleNamespace(content=raw, tool_calls=None),
            response=None, finish_reason="stop", messages=messages, api_messages=[],
            conversation_history=[], api_call_count=1, user_message="status?",
            active_system_prompt="", final_response=None, _turn_exit_reason=None,
            _preflight_compression_blocked=False, codex_ack_continuations=0,
            truncated_response_parts=[], length_continue_retries=0,
            _pending_verification_response=None, _pending_verification_response_previewed=False,
            effective_task_id="t",
        )

        assert verdict.action == "break"
        assert verdict.final_response == reply  # delivered to the user
        stored = messages[-1]
        assert stored["role"] == "assistant" and stored["content"] == reply  # history / state.db row
        assert stored.get("reasoning") == thought
        assert flushed and flushed[-1][-1]["content"] == reply
        for token in ("점", "ताकि", "интерфейс"):
            assert token not in verdict.final_response and token not in stored["content"]
