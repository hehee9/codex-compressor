import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from codex_compressor import continuity


class ContinuityTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.previous_home = os.environ.get("LONG_TASK_CONTINUITY_HOME")
        os.environ["LONG_TASK_CONTINUITY_HOME"] = self.temp_dir.name
        self.addCleanup(self._restore_home)

    def _restore_home(self) -> None:
        if self.previous_home is None:
            os.environ.pop("LONG_TASK_CONTINUITY_HOME", None)
        else:
            os.environ["LONG_TASK_CONTINUITY_HOME"] = self.previous_home

    def _transcript(self, *records: dict, newline: bytes = b"\n") -> str:
        path = Path(self.temp_dir.name) / "transcript.jsonl"
        with path.open("wb") as stream:
            for record in records:
                stream.write(json.dumps(record, ensure_ascii=False).encode("utf-8"))
                stream.write(newline)
        return str(path)

    def _event(self, name: str, transcript_path: str | None, **extra: object) -> dict:
        event = {
            "hook_event_name": name,
            "session_id": "session/one",
            "turn_id": "turn-1",
            "transcript_path": transcript_path,
        }
        event.update(extra)
        return event

    def _run(self, event: dict) -> tuple[int, str, str]:
        output = io.StringIO()
        errors = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(errors):
            result = continuity._handle_event(event)
        return result, output.getvalue(), errors.getvalue()

    def _summary_records(
        self,
        assistant_text: str,
        turn_id: str = "turn-1",
        *,
        direct_metadata: bool = False,
        phase: str = "final_answer",
    ) -> tuple[dict, dict, dict]:
        context = {"type": "turn_context", "payload": {"turn_id": turn_id}}
        marker = {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "developer",
                "content": [{"type": "input_text", "text": continuity.REQUEST_MARKER}],
            },
        }
        assistant = {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "phase": phase,
                "content": [{"type": "output_text", "text": assistant_text}],
            },
        }
        if direct_metadata:
            marker["payload"]["internal_chat_message_metadata_passthrough"] = {
                "turn_id": turn_id
            }
            assistant["payload"]["internal_chat_message_metadata_passthrough"] = {
                "turn_id": turn_id
            }
        return context, marker, assistant

    def _session_dir(self, session_id: str = "session_one") -> Path:
        return Path(self.temp_dir.name) / "continuity" / session_id

    def _state(self) -> dict:
        return json.loads((self._session_dir() / "state.json").read_text(encoding="utf-8"))

    def _rollover(self, checkpoint: str, turn_id: str = "turn-1") -> str:
        transcript = self._transcript(*self._summary_records(checkpoint, turn_id))
        pre = self._event("PreCompact", transcript, trigger="auto", turn_id=turn_id)
        self.assertEqual(self._run(pre), (0, "", ""))
        post = self._event("PostCompact", None, trigger="auto", turn_id=turn_id)
        self.assertEqual(self._run(post), (0, "", ""))
        return transcript

    def _arm_recovery(self, summary: str, source_turn: str = "turn-old") -> Path:
        path = self._session_dir() / "recovery.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps({
                "source_turn_id": source_turn,
                "checkpoint_sha256": continuity._checkpoint_sha256(summary),
            }),
            encoding="utf-8",
        )
        return path

    def test_recovery_retries_and_disarms_after_commit(self) -> None:
        summary = "<summary>\nrecovered\n</summary>"
        transcript = self._transcript(*self._summary_records(summary, "turn-old"))
        reference = self._arm_recovery(summary)
        pre = self._event("PreCompact", transcript, trigger="auto", turn_id="turn-new")
        self.assertEqual(self._run(pre), (0, "", ""))
        self.assertTrue(reference.exists())
        self.assertEqual(self._state()["active_rollover"]["turn_id"], "turn-new")
        self.assertEqual(self._run(pre), (0, "", ""))
        retry = self._event("PreCompact", transcript, trigger="auto", turn_id="turn-retry")
        self.assertEqual(self._run(retry), (0, "", ""))
        post = self._event("PostCompact", None, trigger="auto", turn_id="turn-retry")
        self.assertEqual(self._run(post), (0, "", ""))
        self.assertFalse(reference.exists())
        self.assertEqual(
            continuity._read_checkpoint(self._session_dir() / "current.md")[0], summary
        )
        later = self._event("PreCompact", transcript, trigger="auto", turn_id="turn-later")
        self.assertFalse(json.loads(self._run(later)[1])["continue"])

    def test_recovery_requires_arming_and_auto_trigger(self) -> None:
        summary = "<summary>\nold\n</summary>"
        transcript = self._transcript(*self._summary_records(summary, "turn-old"))
        event = self._event("PreCompact", transcript, trigger="auto", turn_id="turn-new")
        self.assertFalse(json.loads(self._run(event)[1])["continue"])
        self._arm_recovery(summary)
        event["trigger"] = "manual"
        self.assertFalse(json.loads(self._run(event)[1])["continue"])
        tool = self._event("PreToolUse", transcript, tool_name="new_context", turn_id="turn-new")
        self.assertEqual(
            json.loads(self._run(tool)[1])["hookSpecificOutput"]["permissionDecision"], "deny"
        )

    def test_recovery_checks_hash_and_size(self) -> None:
        summary = "<summary>\nold\n</summary>"
        transcript = self._transcript(*self._summary_records(summary, "turn-old"))
        self._arm_recovery("<summary>different</summary>")
        event = self._event("PreCompact", transcript, trigger="auto", turn_id="turn-new")
        self.assertIn("hash mismatch", self._run(event)[2])
        huge = "<summary>\n" + "x" * continuity.MAX_ADDITIONAL_CONTEXT_BYTES + "\n</summary>"
        transcript = self._transcript(*self._summary_records(huge, "turn-old"))
        self._arm_recovery(huge)
        event["transcript_path"] = transcript
        self.assertFalse(json.loads(self._run(event)[1])["continue"])

    def test_normal_turn_wins_and_disarms_recovery_on_commit(self) -> None:
        old = "<summary>\nold\n</summary>"
        current = "<summary>\ncurrent\n</summary>"
        transcript = self._transcript(
            *self._summary_records(old, "turn-old"),
            *self._summary_records(current, "turn-new"),
        )
        reference = self._arm_recovery(old)
        pre = self._event("PreCompact", transcript, trigger="auto", turn_id="turn-new")
        self.assertEqual(self._run(pre), (0, "", ""))
        self.assertEqual(
            continuity._read_checkpoint(self._session_dir() / "pending.md")[0], current
        )
        post = self._event("PostCompact", None, trigger="auto", turn_id="turn-new")
        self.assertEqual(self._run(post), (0, "", ""))
        self.assertFalse(reference.exists())

    def test_current_boundary_without_summary_does_not_recover(self) -> None:
        old = "<summary>\nold\n</summary>"
        context = {"type": "turn_context", "payload": {"turn_id": "turn-new"}}
        transcript = self._transcript(*self._summary_records(old, "turn-old"), context)
        self._arm_recovery(old)
        event = self._event("PreCompact", transcript, trigger="auto", turn_id="turn-new")
        self.assertFalse(json.loads(self._run(event)[1])["continue"])

    def test_reverse_tail_ignores_malformed_prefix_and_preserves_literal_u2028(self) -> None:
        path = Path(self.temp_dir.name) / "prefix.jsonl"
        summary = "<summary>\n## Current Objective\nkeep\u2028going\n</summary>"
        context, marker, assistant = self._summary_records(summary)
        path.write_bytes(
            b"{malformed stale prefix}\n"
            + json.dumps(context, ensure_ascii=False).encode()
            + b"\n"
            + json.dumps(marker, ensure_ascii=False).encode()
            + b"\n"
            + json.dumps(assistant, ensure_ascii=False).encode()
            + b"\n"
        )
        event = self._event("PreCompact", str(path), trigger="auto")
        self.assertEqual(continuity._find_summary_candidate(event), summary)

    def test_reverse_tail_uses_bounded_reads_for_sparse_117gb_equivalent_prefix(self) -> None:
        path = Path(self.temp_dir.name) / "sparse.jsonl"
        summary = "<summary>\nbounded\n</summary>"
        context, marker, assistant = self._summary_records(summary)
        with path.open("wb") as stream:
            stream.seek(1_170_000_000)
            stream.write(b"\n")
            for record in (context, marker, assistant):
                stream.write(json.dumps(record).encode() + b"\n")
        event = self._event("PreCompact", str(path), trigger="auto")
        with mock.patch.object(continuity, "TRANSCRIPT_CHUNK_BYTES", 64 * 1024):
            self.assertEqual(continuity._find_summary_candidate(event), summary)

    def test_reverse_tail_image_payloads_do_not_consume_pre_tool_use_budget(self) -> None:
        summary = "<summary>\ncheckpoint survives images\n</summary>"
        context, marker, _assistant = self._summary_records(
            summary, direct_metadata=True
        )
        images = [
            self._record(
                "response_item",
                {
                    "type": "message",
                    "role": "user",
                    "content": [
                        {
                            "type": "image",
                            "image_url": "data:image/png;base64," + "A" * 2500,
                        }
                    ],
                },
                "turn-1",
            )
            for _ in range(3)
        ]
        transcript = self._transcript(context, marker, *images, self._assistant(summary))
        raw_size = Path(transcript).stat().st_size
        self.assertGreater(raw_size, 2048)
        stripped_size = sum(
            len(continuity._strip_inline_image_data(line)) + 1
            for line in Path(transcript).read_bytes().splitlines()
        )
        self.assertLessEqual(stripped_size, 2048)
        event = self._event("PreToolUse", transcript, tool_name="new_context")

        with (
            mock.patch.object(continuity, "MAX_TRANSCRIPT_BYTES", 2048),
            mock.patch.object(continuity, "TRANSCRIPT_CHUNK_BYTES", 257),
        ):
            result, output, errors = self._run(event)

        self.assertEqual((result, output, errors), (0, "", ""))
        self.assertEqual(
            continuity._read_checkpoint(self._session_dir() / "pending.md")[0],
            summary,
        )

    def test_reverse_tail_non_image_record_still_consumes_byte_budget(self) -> None:
        context, marker, assistant = self._summary_records(
            "<summary>\ncheckpoint\n</summary>", direct_metadata=True
        )
        ordinary = {"type": "session_meta", "payload": {"note": "x" * 2500}}
        transcript = self._transcript(context, marker, assistant, ordinary)

        with mock.patch.object(continuity, "MAX_TRANSCRIPT_BYTES", 1024):
            lines, incomplete = continuity._raw_transcript_lines(transcript)

        self.assertEqual(lines, [])
        self.assertFalse(incomplete)

    def test_reverse_tail_physical_scan_cap_limits_tail_even_with_larger_budget(self) -> None:
        path = Path(self.temp_dir.name) / "physical-cap.jsonl"
        old_record = b'{"type":"old"}\n'
        tail_record = b'{"type":"tail"}\n'
        path.write_bytes(old_record + b"x" * 1000 + b"\n" + tail_record)

        with (
            mock.patch.object(continuity, "MAX_TRANSCRIPT_BYTES", 4096),
            mock.patch.object(continuity, "MAX_TRANSCRIPT_SCAN_BYTES", 32),
            mock.patch.object(continuity, "TRANSCRIPT_CHUNK_BYTES", 7),
        ):
            lines, incomplete = continuity._raw_transcript_lines(str(path))

        self.assertEqual(lines, [tail_record[:-1]])
        self.assertFalse(incomplete)

    def test_image_user_record_between_summary_and_marker_still_stops_lookback(self) -> None:
        context, marker, _assistant = self._summary_records(
            "<summary>\nshould stay blocked\n</summary>", direct_metadata=True
        )
        user = self._record(
            "response_item",
            {
                "type": "message",
                "role": "user",
                "content": [
                    {
                        "type": "image",
                        "image_url": "data:image/png;base64," + "A" * 2000,
                    }
                ],
            },
            "turn-1",
        )
        serialized_user = json.dumps(user, ensure_ascii=False).replace(
            "data:image/png", r"data:image\/png"
        )
        path = Path(self.temp_dir.name) / "image-user-stop.jsonl"
        summary = self._assistant("<summary>\nshould stay blocked\n</summary>")
        records = (context, summary, user, marker)
        path.write_bytes(
            b"\n".join(
                json.dumps(record, ensure_ascii=False).encode("utf-8")
                if record is not user
                else serialized_user.encode("utf-8")
                for record in records
            )
            + b"\n"
        )

        with (
            mock.patch.object(continuity, "MAX_TRANSCRIPT_BYTES", 1024),
            mock.patch.object(continuity, "TRANSCRIPT_CHUNK_BYTES", 31),
        ):
            raw_lines, incomplete = continuity._raw_transcript_lines(str(path))
            self.assertFalse(incomplete)
            parsed = [json.loads(line.decode("utf-8")) for line in raw_lines]
            parsed_user = next(
                record
                for record in parsed
                if record.get("type") == "response_item"
                and record.get("payload", {}).get("role") == "user"
            )
            image_url = parsed_user["payload"]["content"][0]["image_url"]
            self.assertEqual(image_url, "data:image/png;base64,")
            self.assertIsNone(
                continuity._find_summary_candidate(
                    self._event("PreToolUse", str(path), tool_name="new_context")
                )
            )

    def test_reverse_tail_handles_crlf_and_utf8_chunk_boundary(self) -> None:
        path = Path(self.temp_dir.name) / "boundary.jsonl"
        summary = "<summary>\n한글 요약\n</summary>"
        context, marker, assistant = self._summary_records(summary)
        filler = {
            "type": "session_meta",
            "payload": {"note": "가" * 30_000},
        }
        with path.open("wb") as stream:
            for record in (filler, context, marker, assistant):
                stream.write(json.dumps(record, ensure_ascii=False).encode("utf-8"))
                stream.write(b"\r\n")
        event = self._event("PreCompact", str(path), trigger="auto")
        self.assertEqual(continuity._find_summary_candidate(event), summary)

    def test_incomplete_trailing_line_is_retried(self) -> None:
        path = Path(self.temp_dir.name) / "incomplete.jsonl"
        summary = "<summary>\neventually complete\n</summary>"
        context, marker, assistant = self._summary_records(summary)
        path.write_bytes(
            b"".join(json.dumps(record).encode() + b"\n" for record in (context, marker))
            + json.dumps(assistant).encode()
        )

        def finish_line(_delay: float) -> None:
            with path.open("ab") as stream:
                stream.write(b"\n")

        event = self._event("PreCompact", str(path), trigger="auto")
        with mock.patch.object(continuity.time, "sleep", side_effect=finish_line):
            self.assertEqual(
                continuity._find_summary_candidate(event, wait_seconds=1.0),
                summary,
            )

    def test_partial_newer_final_beats_complete_draft_after_retry(self) -> None:
        path = Path(self.temp_dir.name) / "partial-final.jsonl"
        draft_summary = "<summary>\ncomplete draft\n</summary>"
        final_summary = "<summary>\nnew final answer\n</summary>"
        context, marker, draft = self._summary_records(
            draft_summary, phase="commentary"
        )
        final = self._summary_records(final_summary, phase="final_answer")[2]
        path.write_bytes(
            b"".join(json.dumps(record).encode() + b"\n" for record in (context, marker, draft))
            + json.dumps(final).encode()
        )

        def finish_line(_delay: float) -> None:
            with path.open("ab") as stream:
                stream.write(b"\n")

        event = self._event("PreCompact", str(path), trigger="auto")
        with mock.patch.object(continuity.time, "sleep", side_effect=finish_line):
            self.assertEqual(
                continuity._find_summary_candidate(event, wait_seconds=1.0),
                final_summary,
            )

    def test_marker_without_metadata_requires_matching_in_range_turn_boundary(self) -> None:
        _context, marker, assistant = self._summary_records("unverified")
        path = self._transcript(marker, assistant)
        event = self._event("PreCompact", path, trigger="auto")
        with self.assertRaisesRegex(
            continuity._TranscriptError, "matching turn boundary"
        ):
            continuity._find_summary_candidate(event)

    def test_relevant_malformed_tail_fails_diagnostically(self) -> None:
        context, marker, _assistant = self._summary_records("unused")
        path = Path(self.temp_dir.name) / "relevant-malformed.jsonl"
        path.write_bytes(
            b"".join(json.dumps(record).encode() + b"\n" for record in (context, marker))
            + b"{malformed relevant record}\n"
        )
        event = self._event("PreCompact", str(path), trigger="auto")
        with self.assertRaises(continuity._TranscriptError):
            continuity._find_summary_candidate(event)

    def test_latest_summary_after_marker_is_selected_across_message_phases(self) -> None:
        context, marker, _ = self._summary_records(
            "<summary>\ndraft\n</summary>", phase="commentary"
        )
        final = self._summary_records(
            "<summary>\nfinal\n</summary>", phase="final_answer"
        )[2]
        path = self._transcript(context, marker, {
            "type": "response_item",
            "payload": {
                "type": "message",
                "role": "assistant",
                "phase": "commentary",
                "content": [{"text": "another draft"}],
            },
        }, final)
        event = self._event("PreCompact", path, trigger="auto")
        self.assertEqual(
            continuity._find_summary_candidate(event), "<summary>\nfinal\n</summary>"
        )

    def test_latest_complete_summary_block_wins_and_preserves_exact_markup(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        expected = "<SUMMARY>\n  newest block \n</summary>"
        assistant_text = (
            "outside before\n<summary>\nolder block\n</summary>\n"
            f"{expected}\noutside after"
        )
        self.assertEqual(
            self._candidate(context, marker, self._assistant(assistant_text)), expected
        )

    def test_summary_block_keeps_midline_opening_tag_mention_in_body(self) -> None:
        expected = (
            "  <summary>\n"
            "checkpoint mentions `<summary>` in the middle of this line\n"
            "  </summary>"
        )
        self.assertEqual(
            continuity._last_summary_block(expected),
            expected,
        )

    def test_summary_block_keeps_midline_closing_tag_mention_in_body(self) -> None:
        expected = (
            "<summary>\n"
            "checkpoint mentions `</summary>` in the middle of this line\n"
            "  </summary>"
        )
        self.assertEqual(
            continuity._last_summary_block(expected),
            expected,
        )

    def test_midline_only_summary_tags_do_not_form_a_block(self) -> None:
        self.assertIsNone(
            continuity._last_summary_block(
                "text before <summary>checkpoint</summary> text after"
            )
        )

    def test_last_line_start_summary_block_wins(self) -> None:
        first = "<summary>\nfirst checkpoint\n</summary>"
        last = "  <summary>\nlast checkpoint\n</summary>"
        self.assertEqual(
            continuity._last_summary_block(f"{first}\n{last}"),
            last,
        )

    def test_tagged_summary_survives_one_subsequent_plain_final_message(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        summary = "<summary>\ncheckpoint\n</summary>"
        self.assertEqual(
            self._candidate(
                context,
                marker,
                self._assistant(summary, phase="commentary"),
                self._assistant("ordinary final answer", phase="final_answer"),
            ),
            summary,
        )

    def test_tagged_summary_survives_multiple_subsequent_plain_messages(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        summary = "<summary>\ncheckpoint\n</summary>"
        self.assertEqual(
            self._candidate(
                context,
                marker,
                self._assistant(summary, phase="final_answer"),
                self._assistant("ordinary final answer", phase="final_answer"),
                self._assistant("ordinary commentary", phase="commentary"),
            ),
            summary,
        )

    def test_summary_before_marker_is_found_without_outside_prose(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        expected = "<summary>\n  exact state\n</summary>"
        assistant_text = f"outside before\n{expected}\noutside after"
        self.assertEqual(
            self._candidate(context, self._assistant(assistant_text), marker), expected
        )

    def test_latest_summary_block_wins_across_commentary_and_final_messages(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        older = "<summary>\nolder checkpoint\n</summary>"
        latest = "<summary>\nlatest checkpoint\n</summary>"
        self.assertEqual(
            self._candidate(
                context,
                marker,
                self._assistant(older, phase="final_answer"),
                self._assistant("commentary before latest block", phase="commentary"),
                self._assistant(latest, phase="commentary"),
            ),
            latest,
        )

    def test_summary_extraction_without_marker_uses_the_same_tagged_block(self) -> None:
        context, _marker, _ = self._summary_records("x", direct_metadata=True)
        expected = "<summary>\n  no marker fallback\n</summary>"
        assistant_text = f"heading outside\n{expected}\nprose outside"
        self.assertEqual(self._candidate(context, self._assistant(assistant_text)), expected)

    def _record(self, record_type: str, payload: dict, turn_id: str | None = None) -> dict:
        record = {"type": record_type, "payload": payload}
        if turn_id:
            record["payload"]["internal_chat_message_metadata_passthrough"] = {"turn_id": turn_id}
        return record

    def _tool_pair(self, turn_id: str = "turn-1") -> tuple[dict, dict]:
        call = self._record(
            "response_item", {"type": "function_call", "name": "exec", "call_id": "c1"}, turn_id
        )
        output = self._record(
            "response_item",
            {"type": "function_call_output", "call_id": "c1", "output": "ok"},
            turn_id,
        )
        return call, output

    def _assistant(self, text: str, turn_id: str = "turn-1", phase: str = "commentary") -> dict:
        return self._record(
            "response_item",
            {
                "type": "message",
                "role": "assistant",
                "phase": phase,
                "content": [{"type": "output_text", "text": text}],
            },
            turn_id,
        )

    def _candidate(self, *records: dict) -> str | None:
        event = self._event("PreToolUse", self._transcript(*records), tool_name="new_context")
        return continuity._find_summary_candidate_once(event)

    def test_summary_before_marker_with_token_count_is_accepted_and_saved(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        token_count = {"type": "event_msg", "payload": {"type": "token_count"}}
        summary = "<summary>\nkeep me\n</summary>"
        transcript = self._transcript(
            context, self._assistant(summary), token_count, marker
        )
        result, output, errors = self._run(
            self._event("PreToolUse", transcript, tool_name="new_context")
        )
        self.assertEqual((result, output, errors), (0, "", ""))
        active = self._state()["active_rollover"]
        self.assertEqual(active["phase"], "pending")
        pending = continuity._read_checkpoint(self._session_dir() / "pending.md")[0]
        self.assertEqual(pending, summary)

    def test_summary_before_marker_skips_agent_messages_and_other_markers(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        agent = self._record("response_item", {"type": "agent_message", "content": "hi"}, "turn-1")
        metadata = {"type": "inter_agent_communication_metadata", "payload": {}}
        summary = "<SUMMARY>\nkeep me\n</SUMMARY>"
        self.assertEqual(
            self._candidate(
                context, self._assistant(summary), marker, metadata, agent, metadata, agent, marker
            ),
            summary,
        )

    def test_plain_text_after_latest_marker_does_not_replace_tagged_summary(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        summary = "<summary>\nold\n</summary>"
        self.assertEqual(
            self._candidate(
                context,
                self._assistant(summary),
                marker,
                self._assistant("rewritten"),
            ),
            summary,
        )

    def test_summary_without_turn_context_boundary_in_tail_is_accepted(self) -> None:
        _, marker, _ = self._summary_records("x", direct_metadata=True)
        summary = "<summary>\ns\n</summary>"
        self.assertEqual(
            self._candidate(self._assistant(summary), marker), summary
        )

    def test_summary_before_marker_is_rejected_after_tool_activity(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        call, output = self._tool_pair()
        summary = self._assistant("<summary>\ns\n</summary>")
        self.assertIsNone(self._candidate(context, summary, call, output, marker))
        self.assertIsNone(self._candidate(context, summary, call, marker))

    def test_summary_before_marker_is_rejected_after_reasoning_or_custom_tool(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        summary = self._assistant("<summary>\ns\n</summary>")
        for payload in (
            {"type": "reasoning", "summary": []},
            {"type": "custom_tool_call", "name": "apply_patch"},
            {"type": "custom_tool_call_output", "output": "ok"},
        ):
            record = self._record("response_item", payload, "turn-1")
            self.assertIsNone(self._candidate(context, summary, record, marker), payload["type"])

    def test_summary_before_marker_survives_another_assistant_message(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        summary = "<summary>\ns\n</summary>"
        self.assertEqual(
            self._candidate(
                context,
                self._assistant(summary),
                self._assistant("plain progress note"),
                marker,
            ),
            summary,
        )

    def test_summary_before_marker_skips_ordinary_assistant_messages(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        summary = "<summary>\nsaved state\n</summary>"
        self.assertEqual(
            self._candidate(
                context,
                self._assistant(summary),
                self._assistant("final progress message", phase="final_answer"),
                self._assistant("commentary progress message"),
                marker,
            ),
            summary,
        )

    def test_missing_empty_or_unclosed_summary_before_marker_is_rejected(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        for assistant_text in (
            "plain text",
            "## Current Objective\nplain text",
            "<summary> \n </summary>",
            "<summary>incomplete",
        ):
            with self.subTest(assistant_text=assistant_text):
                self.assertIsNone(
                    self._candidate(context, self._assistant(assistant_text), marker)
                )

    def test_summary_from_previous_turn_before_marker_is_rejected(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        previous = self._assistant(
            "<summary>\nold turn\n</summary>", turn_id="turn-0"
        )
        self.assertIsNone(self._candidate(previous, context, marker))
        self.assertIsNone(self._candidate(previous, marker))

    def test_summary_before_marker_is_rejected_after_compacted_or_user_record(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        summary = self._assistant("<summary>\ns\n</summary>")
        compacted = {"type": "compacted", "payload": {"message": "x"}}
        user = self._record(
            "response_item",
            {"type": "message", "role": "user", "content": [{"text": "hello"}]},
            "turn-1",
        )
        self.assertIsNone(self._candidate(context, summary, compacted, marker))
        self.assertIsNone(self._candidate(context, summary, user, marker))

    def test_pre_tool_use_denies_when_summary_is_followed_by_tool_activity(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        call, output = self._tool_pair()
        transcript = self._transcript(
            context, self._assistant("<summary>\ns\n</summary>"), call, output, marker
        )
        result, output_text, _errors = self._run(
            self._event("PreToolUse", transcript, tool_name="new_context")
        )
        self.assertEqual(result, 0)
        decision = json.loads(output_text)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")

    def test_pre_tool_use_denies_without_tagged_summary_and_requests_closing_tag(self) -> None:
        context, marker, _ = self._summary_records("x", direct_metadata=True)
        transcript = self._transcript(context, self._assistant("plain checkpoint prose"), marker)
        result, output, _errors = self._run(
            self._event("PreToolUse", transcript, tool_name="new_context")
        )
        self.assertEqual(result, 0)
        decision = json.loads(output)["hookSpecificOutput"]
        self.assertEqual(decision["permissionDecision"], "deny")
        reason = decision["permissionDecisionReason"]
        self.assertIn("<summary>", reason)
        self.assertIn("</summary>", reason)

    def test_summary_block_is_saved_and_injected_without_surrounding_prose(self) -> None:
        summary = "<summary>\n  exact checkpoint\n</summary>"
        assistant_text = f"outside before\n{summary}\noutside after"
        transcript = self._transcript(
            *self._summary_records(assistant_text, direct_metadata=True)
        )
        self.assertEqual(
            self._run(self._event("PreCompact", transcript, trigger="auto")),
            (0, "", ""),
        )
        session_dir = self._session_dir()
        self.assertEqual(
            continuity._read_checkpoint(session_dir / "pending.md")[0], summary
        )
        self.assertEqual(
            self._run(self._event("PostCompact", None, trigger="auto")),
            (0, "", ""),
        )
        result, output, errors = self._run(
            self._event("SessionStart", None, source="compact")
        )
        self.assertEqual((result, errors), (0, ""))
        additional_context = json.loads(output)["hookSpecificOutput"]["additionalContext"]
        self.assertIn(summary, additional_context)
        self.assertNotIn("outside before", additional_context)
        self.assertNotIn("outside after", additional_context)
        self.assertEqual(
            continuity._read_checkpoint(session_dir / "current.md")[0], summary
        )

    def test_clean_first_rollover_establishes_four_hash_chain(self) -> None:
        self._rollover("<summary>\nfirst checkpoint\n</summary>")
        state = self._state()
        active = state["active_rollover"]
        self.assertEqual(state["version"], 2)
        self.assertEqual(active["phase"], "committed")
        self.assertEqual(active["generated_sha256"], active["pending_sha256"])
        self.assertEqual(active["pending_sha256"], active["current_sha256"])
        start = self._event("SessionStart", None, source="compact")
        start.pop("turn_id")
        result, output, errors = self._run(start)
        self.assertEqual((result, errors), (0, ""))
        self.assertIn("first checkpoint", json.loads(output)["hookSpecificOutput"]["additionalContext"])
        active = self._state()["active_rollover"]
        self.assertEqual(active["phase"], "injected")
        hashes = {
            active["generated_sha256"],
            active["pending_sha256"],
            active["current_sha256"],
            active["injected_sha256"],
        }
        self.assertEqual(len(hashes), 1)
        observations = json.loads((self._session_dir() / "observations.json").read_text())
        self.assertEqual(observations["last_verified_turn_id"], active["turn_id"])
        self.assertEqual(observations["rollovers_verified"], 1)

    def test_multiple_exact_rollovers_do_not_reuse_previous_turn(self) -> None:
        self._rollover("<summary>\ncheckpoint one\n</summary>", "turn-1")
        first_start = self._run(self._event("SessionStart", None, source="compact"))
        self.assertIn("checkpoint one", first_start[1])
        transcript = self._transcript(
            *self._summary_records("<summary>\ncheckpoint two\n</summary>", "turn-2")
        )
        self.assertEqual(
            self._run(self._event("PreCompact", transcript, trigger="manual", turn_id="turn-2")),
            (0, "", ""),
        )
        self.assertEqual(
            self._run(self._event("PostCompact", None, trigger="manual", turn_id="turn-2")),
            (0, "", ""),
        )
        result, output, _errors = self._run(
            self._event("SessionStart", None, source="compact", turn_id="turn-2")
        )
        self.assertEqual(result, 0)
        self.assertIn("checkpoint two", output)
        self.assertEqual(self._state()["window_count"], 2)

    def test_stale_pending_wrong_turn_is_not_reused(self) -> None:
        transcript = self._transcript(
            *self._summary_records("<summary>\nturn one\n</summary>", "turn-1")
        )
        self.assertEqual(
            self._run(self._event("PreCompact", transcript, trigger="auto")),
            (0, "", ""),
        )
        result, output, errors = self._run(
            self._event("PreCompact", None, trigger="auto", turn_id="turn-2")
        )
        self.assertEqual(result, 0)
        self.assertFalse(json.loads(output)["continue"])
        self.assertIn("transcript_path is required", errors)

    def test_failed_new_compact_invalidates_older_committed_checkpoint(self) -> None:
        self._rollover("<summary>\nolder committed\n</summary>", "turn-1")
        result, output, errors = self._run(
            self._event("PreCompact", None, trigger="manual", turn_id="turn-2")
        )
        self.assertEqual(result, 0)
        self.assertFalse(json.loads(output)["continue"])
        self.assertIn("transcript_path is required", errors)
        state = self._state()
        self.assertNotIn("active_rollover", state)
        self.assertEqual(state["window_count"], 1)

        start = self._event("SessionStart", None, source="compact")
        start.pop("turn_id")
        result, output, errors = self._run(start)
        self.assertEqual(result, 0)
        self.assertIn("verification failed", output)
        self.assertIn("committed v2", errors)

    def test_tampered_pending_and_current_remain_ineligible(self) -> None:
        trusted = "<summary>\ntrusted\n</summary>"
        self._rollover(trusted, "turn-1")
        session_dir = self._session_dir()
        # 다음 pending을 만든 뒤 tamper하면 PostCompact가 current를 갱신하지 않는다.
        transcript = self._transcript(
            *self._summary_records("<summary>\nnew\n</summary>", "turn-2")
        )
        self.assertEqual(
            self._run(self._event("PreCompact", transcript, trigger="auto", turn_id="turn-2")),
            (0, "", ""),
        )
        (session_dir / "pending.md").write_text("tampered", encoding="utf-8")
        self.assertEqual(
            self._run(self._event("PostCompact", None, trigger="auto", turn_id="turn-2"))[0],
            0,
        )
        self.assertEqual(self._state()["window_count"], 1)
        self.assertEqual(
            (session_dir / "current.md").read_text(encoding="utf-8").strip(), trusted
        )
        result, output, _errors = self._run(
            self._event("SessionStart", None, source="compact", turn_id="turn-2")
        )
        self.assertEqual(result, 0)
        self.assertIn("verification failed", output)

        # committed current를 바꿔도 stale 값은 주입하지 않는다.
        self._rollover("<summary>\nfresh\n</summary>", "turn-3")
        (session_dir / "current.md").write_text("tampered current", encoding="utf-8")
        result, output, _errors = self._run(
            self._event("SessionStart", None, source="compact", turn_id="turn-3")
        )
        self.assertEqual(result, 0)
        self.assertIn("verification failed", output)

    def test_duplicate_session_start_is_empty_and_does_not_increment(self) -> None:
        self._rollover("<summary>\nonce\n</summary>")
        start = self._event("SessionStart", None, source="compact")
        self.assertEqual(self._run(start)[1].count("long_task_continuity_checkpoint"), 2)
        before = json.loads((self._session_dir() / "observations.json").read_text())
        self.assertEqual(self._run(start), (0, "", ""))
        after = json.loads((self._session_dir() / "observations.json").read_text())
        self.assertEqual(after["rollovers_verified"], before["rollovers_verified"])

    def test_v1_observation_sequence_counts_reset_in_v2(self) -> None:
        session_dir = self._session_dir()
        session_dir.mkdir(parents=True)
        (session_dir / "observations.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "rollover_phase": 2,
                    "rollovers_verified": 99,
                    "events": {},
                }
            ),
            encoding="utf-8",
        )
        self._run(self._event("PreCompact", None, trigger="other"))
        continuity._record_observation(self._event("PreCompact", None, trigger="auto"), "PreCompact(auto)")
        observations = json.loads((session_dir / "observations.json").read_text())
        self.assertEqual(observations["version"], 2)
        self.assertEqual(observations["rollovers_verified"], 0)
        self.assertNotIn("rollover_phase", observations)

    def test_v1_state_cannot_authorize_session_start_injection(self) -> None:
        session_dir = self._session_dir()
        session_dir.mkdir(parents=True)
        (session_dir / "current.md").write_text("legacy", encoding="utf-8")
        (session_dir / "state.json").write_text(
            json.dumps(
                {
                    "version": 1,
                    "window_count": 4,
                    "active_rollover": {
                        "turn_id": "turn-1",
                        "phase": "committed",
                        "generated_sha256": continuity._checkpoint_sha256("legacy"),
                        "pending_sha256": continuity._checkpoint_sha256("legacy"),
                        "current_sha256": continuity._checkpoint_sha256("legacy"),
                    },
                }
            ),
            encoding="utf-8",
        )
        result, output, errors = self._run(
            self._event("SessionStart", None, source="compact")
        )
        self.assertEqual(result, 0)
        self.assertIn("verification failed", output)
        self.assertIn("v2", errors)

    def test_pre_tool_use_saves_and_verifies_pending_chain(self) -> None:
        summary = "<summary>\nnew context summary\n</summary>"
        transcript = self._transcript(*self._summary_records(summary))
        result, output, errors = self._run(
            self._event("PreToolUse", transcript, tool_name="new_context")
        )
        self.assertEqual((result, output, errors), (0, "", ""))
        state = self._state()
        active = state["active_rollover"]
        self.assertEqual(active["phase"], "pending")
        self.assertEqual(active["generated_sha256"], active["pending_sha256"])
        self.assertEqual(
            continuity._read_checkpoint(self._session_dir() / "pending.md")[0],
            summary,
        )
        self.assertEqual(
            continuity._read_checkpoint(self._session_dir() / "pending.md")[1],
            active["pending_sha256"],
        )

    def test_exact_additional_context_bytes_accept_and_reject_multibyte_content(self) -> None:
        base_bytes = len(continuity._build_additional_context("").encode("utf-8"))
        prefix = "<summary>"
        suffix = "</summary>"
        room = continuity.MAX_ADDITIONAL_CONTEXT_BYTES - base_bytes - len(
            (prefix + suffix).encode("utf-8")
        )
        korean_count, ascii_count = divmod(room, 3)
        body = "가" * korean_count + "x" * ascii_count
        accepted = f"{prefix}{body}{suffix}"
        self.assertIsNone(continuity._summary_problem(accepted))
        self.assertEqual(
            len(continuity._build_additional_context(accepted).encode("utf-8")),
            continuity.MAX_ADDITIONAL_CONTEXT_BYTES,
        )
        rejected = f"{prefix}{body}x{suffix}"
        problem = continuity._summary_problem(rejected)
        self.assertIsNotNone(problem)
        self.assertIn("50,001", problem or "")

    def test_pre_tool_use_requires_turn_and_denies_discovery_failure(self) -> None:
        event = self._event("PreToolUse", None, tool_name="new_context", turn_id="")
        result, output, _errors = self._run(event)
        self.assertEqual(result, 0)
        self.assertEqual(json.loads(output)["hookSpecificOutput"]["permissionDecision"], "deny")

    def test_session_start_missing_current_is_a_verification_failure(self) -> None:
        result, output, errors = self._run(
            self._event("SessionStart", None, source="compact")
        )
        self.assertEqual(result, 0)
        self.assertIn("verification failed", output)
        self.assertIn("current checkpoint file is missing", errors)


if __name__ == "__main__":
    unittest.main()
