"""Summary mode: speak Claude's summary line, keep the whole reply for /voice more."""

import io
import json
import os
import tempfile
import unittest
from unittest import mock

import claude_voice as cv

M = cv.SUMMARY_MARKER
LONG_BODY = ("I traced the failure to the retry handler, which never released its "
             "connection on timeout. The fix releases it in a finally block.")


def config(**overrides):
    cfg = cv.default_config()
    cfg.update(overrides)
    return cfg


class SplitSummaryTests(unittest.TestCase):
    def test_last_marker_line_is_the_summary_and_leaves_the_body(self):
        summary, body = cv.split_summary(f"{LONG_BODY}\n\n{M} Fixed the retry leak.")
        self.assertEqual(summary, "Fixed the retry leak.")
        self.assertNotIn(M, body)
        self.assertIn("retry handler", body)

    def test_marker_inside_a_code_fence_is_code_not_a_summary(self):
        summary, body = cv.split_summary(f"Example:\n```\n{M} not this\n```\nDone.")
        self.assertEqual(summary, "")
        self.assertIn(f"{M} not this", body)

    def test_bold_or_quoted_marker_line_still_counts(self):
        self.assertEqual(cv.split_summary(f"**{M} Bold summary.**")[0], "Bold summary.")
        self.assertEqual(cv.split_summary(f"> {M}: Quoted summary.")[0], "Quoted summary.")

    def test_reply_without_marker_has_no_summary(self):
        self.assertEqual(cv.split_summary(LONG_BODY), ("", LONG_BODY))


class FirstParagraphTests(unittest.TestCase):
    def test_skips_headings_and_code_to_the_first_prose(self):
        text = "## Result\n\n```py\nx = 1\n```\n\nThe bug is fixed.\nTests pass.\n\nMore detail."
        self.assertEqual(cv.first_paragraph(text), "The bug is fixed.\nTests pass.")

    def test_all_code_has_no_paragraph(self):
        self.assertEqual(cv.first_paragraph("```\ncode\n```"), "")


class HookSpeechTests(unittest.TestCase):
    def test_summary_mode_speaks_the_summary_and_keeps_the_body(self):
        spoken, full = cv.hook_speech(f"{LONG_BODY}\n{M} Fixed the leak.",
                                      config(summary_mode=True), None)
        self.assertEqual(spoken, "Fixed the leak.")
        self.assertIn("retry handler", full)
        self.assertNotIn("Fixed the leak", full)

    def test_summary_mode_speaks_a_mostly_code_reply_by_its_summary(self):
        code = "```py\n" + "print('x')\n" * 40 + "```"
        spoken, _ = cv.hook_speech(f"Here it is.\n{code}\n{M} Wrote the script.",
                                   config(summary_mode=True), None)
        self.assertEqual(spoken, "Wrote the script.")

    def test_summary_mode_falls_back_to_the_first_paragraph(self):
        spoken, full = cv.hook_speech(f"{LONG_BODY}\n\nSecond paragraph with detail.",
                                      config(summary_mode=True), None)
        self.assertEqual(spoken, cv.clean_for_speech(LONG_BODY))
        self.assertIn("Second paragraph", full)

    def test_without_summary_mode_the_whole_reply_is_spoken_minus_the_marker(self):
        spoken, full = cv.hook_speech(f"{LONG_BODY}\n{M} Fixed the leak.", config(), None)
        self.assertEqual(spoken, full)
        self.assertNotIn("Fixed the leak", spoken)

    def test_without_summary_mode_a_mostly_code_reply_stays_silent(self):
        code = "```py\n" + "print('x')\n" * 80 + "```"
        spoken, full = cv.hook_speech(f"{LONG_BODY}\n{code}", config(), None)
        self.assertEqual(spoken, "")
        self.assertEqual(full, cv.clean_for_speech(LONG_BODY))

    def test_a_summary_that_cleans_to_nothing_falls_back_to_the_first_paragraph(self):
        spoken, _ = cv.hook_speech(f"{LONG_BODY}\n{M} https://example.com/x",
                                   config(summary_mode=True), None)
        self.assertEqual(spoken, cv.clean_for_speech(LONG_BODY))

    def test_a_short_reply_is_spoken_by_its_summary(self):
        spoken, _ = cv.hook_speech(f"Done.\n{M} Done.", config(summary_mode=True), None)
        self.assertEqual(spoken, "Done.")

    def test_a_short_reply_without_a_summary_stays_silent_but_keeps_its_text(self):
        self.assertEqual(cv.hook_speech("Done.", config(summary_mode=True), None), ("", "Done."))

    def test_max_chars_clips_spoken_and_full(self):
        spoken, full = cv.hook_speech(LONG_BODY, config(), 40)
        self.assertTrue(spoken.endswith("...") and len(spoken) <= 43)
        self.assertEqual(spoken, full)


class SummaryContextHookTests(unittest.TestCase):
    def run_hook(self, cfg, prompt="fix the bug", enabled=True):
        out = io.StringIO()
        with (
            mock.patch.object(cv, "_read_hook_json", return_value={"prompt": prompt}),
            mock.patch.object(cv, "load_config", return_value=cfg),
            mock.patch.object(cv, "voice_rule", return_value={"enabled": enabled}),
            mock.patch("sys.stdout", out),
        ):
            cv.cmd_summary_context()
        return out.getvalue()

    def test_summary_mode_adds_the_instruction_as_one_json_object(self):
        data = json.loads(self.run_hook(config(summary_mode=True)))
        self.assertEqual(data["hookSpecificOutput"]["hookEventName"], "UserPromptSubmit")
        self.assertEqual(data["hookSpecificOutput"]["additionalContext"], cv.SUMMARY_INSTRUCTION)

    def test_prints_nothing_when_summary_mode_is_off(self):
        self.assertEqual(self.run_hook(config()), "")

    def test_prints_nothing_when_speech_is_off(self):
        self.assertEqual(self.run_hook(config(summary_mode=True, enabled=False)), "")

    def test_prints_nothing_for_a_silent_session(self):
        self.assertEqual(self.run_hook(config(summary_mode=True), enabled=False), "")

    def test_prints_nothing_for_a_voice_command(self):
        self.assertEqual(self.run_hook(config(summary_mode=True), prompt="/voice more"), "")


class DaemonMoreTests(unittest.TestCase):
    def send(self, payload):
        conn = mock.Mock()
        conn.recv.side_effect = [(json.dumps(payload) + "\n").encode(), b""]
        cv._handle_client(conn)
        sent = [c.args[0] for c in conn.sendall.call_args_list]
        return json.loads(sent[0]) if sent else None

    def setUp(self):
        patcher = mock.patch.multiple(
            cv, _last_full_text={}, _muted_ttys=set(), _player=None, _active_tty=None,
            _active_tty_t=0.0, _daemon_log=mock.DEFAULT, speak_and_highlight=mock.DEFAULT,
            reload_config=mock.Mock(return_value=config()))
        self.mocks = patcher.start()
        self.addCleanup(patcher.stop)

    def test_more_reads_the_last_full_reply_of_that_terminal(self):
        self.send({"op": "speak", "text": "Fixed it.", "full_text": "The whole reply.",
                   "tty_path": "/dev/pts/3"})
        resp = self.send({"op": "more", "tty_path": "/dev/pts/3"})
        self.assertEqual(resp, {"queued": True})
        last = self.mocks["speak_and_highlight"].call_args
        self.assertEqual(last.args[0], "The whole reply.")
        self.assertFalse(last.kwargs["record_history"])

    def test_a_muted_terminal_keeps_its_reply_for_more(self):
        cv._muted_ttys.add("/dev/pts/3")
        skipped = self.send({"op": "speak", "text": "Fixed it.", "full_text": "The whole reply.",
                             "tty_path": "/dev/pts/3"})
        self.assertEqual(skipped, {"skipped": "muted"})
        self.assertEqual(self.send({"op": "more", "tty_path": "/dev/pts/3"}), {"queued": True})
        self.assertEqual(self.mocks["speak_and_highlight"].call_args.args[0], "The whole reply.")

    def test_keep_replaces_the_reply_without_speaking(self):
        self.send({"op": "speak", "text": "A.", "full_text": "Reply A.", "tty_path": "/dev/pts/3"})
        self.assertEqual(self.send({"op": "keep", "full_text": "Reply B.", "tty_path": "/dev/pts/3"}),
                         {"ok": True})
        self.send({"op": "more", "tty_path": "/dev/pts/3"})
        self.assertEqual(self.mocks["speak_and_highlight"].call_args.args[0], "Reply B.")

    def test_keep_with_no_text_forgets_the_older_reply(self):
        self.send({"op": "speak", "text": "A.", "full_text": "Reply A.", "tty_path": "/dev/pts/3"})
        self.send({"op": "keep", "full_text": "", "tty_path": "/dev/pts/3"})
        self.assertEqual(self.send({"op": "more", "tty_path": "/dev/pts/3"}),
                         {"error": "no reply kept for this terminal yet"})

    def test_more_in_another_terminal_has_nothing_to_read(self):
        self.send({"op": "speak", "text": "Fixed it.", "full_text": "The whole reply.",
                   "tty_path": "/dev/pts/3"})
        resp = self.send({"op": "more", "tty_path": "/dev/pts/4"})
        self.assertEqual(resp, {"error": "no reply kept for this terminal yet"})


class StopHookMainTests(unittest.TestCase):
    """The Stop hook path through main(): what it sends to the daemon."""

    def run_hook(self, reply, cfg, enabled=True):
        sent = []
        stdin = io.StringIO(json.dumps({"last_assistant_message": reply, "session_id": "s1"}))
        with (
            mock.patch("sys.argv", ["claude-voice"]),
            mock.patch("sys.stdin", stdin),
            mock.patch.object(cv, "load_config", return_value=cfg),
            mock.patch.object(cv, "_turn_was_voice_command", return_value=False),
            mock.patch.object(cv, "voice_rule",
                              return_value={"enabled": enabled, "provider": None, "voice": None}),
            mock.patch.object(cv, "_ensure_daemon", return_value=True),
            mock.patch.object(cv, "_daemon_alive", return_value=True),
            mock.patch.object(cv, "_resolve_tty", return_value="/dev/pts/3"),
            mock.patch.object(cv, "_send_to_daemon",
                              side_effect=lambda p, **k: sent.append(p) or {"queued": True}),
            self.assertRaises(SystemExit),
        ):
            cv.main()
        return sent

    def test_summary_reply_speaks_the_summary_and_sends_the_body(self):
        [req] = self.run_hook(f"{LONG_BODY}\n{M} Fixed the leak.", config(summary_mode=True))
        self.assertEqual((req["op"], req["text"]), ("speak", "Fixed the leak."))
        self.assertEqual(req["full_text"], cv.clean_for_speech(LONG_BODY))

    def test_silent_reply_still_replaces_the_kept_text(self):
        code = "```py\n" + "print('x')\n" * 80 + "```"
        [req] = self.run_hook(f"{LONG_BODY}\n{code}", config())
        self.assertEqual(req, {"op": "keep", "tty_path": "/dev/pts/3",
                               "full_text": cv.clean_for_speech(LONG_BODY)})

    def test_silent_session_still_replaces_the_kept_text(self):
        [req] = self.run_hook(LONG_BODY, config(), enabled=False)
        self.assertEqual(req["op"], "keep")
        self.assertEqual(req["full_text"], cv.clean_for_speech(LONG_BODY))


class SummaryCommandTests(unittest.TestCase):
    def run_cmd(self, value, warning="run claude-voice setup again"):
        cfg, out = config(), io.StringIO()
        with (
            mock.patch.object(cv, "load_config", return_value=cfg),
            mock.patch.object(cv, "save_config") as save,
            mock.patch.object(cv, "_summary_hook_warning", return_value=warning),
            mock.patch("sys.stdout", out),
        ):
            cv.cmd_summary([value])
        return save, out.getvalue()

    def test_on_saves_and_warns_about_a_missing_hook(self):
        save, out = self.run_cmd("on")
        self.assertTrue(save.call_args.args[0]["summary_mode"])
        self.assertIn("run claude-voice setup again", out)

    def test_off_does_not_warn(self):
        save, out = self.run_cmd("off")
        self.assertFalse(save.call_args.args[0]["summary_mode"])
        self.assertNotIn("setup again", out)

    def test_bad_value_saves_nothing(self):
        save, out = self.run_cmd("maybe")
        save.assert_not_called()
        self.assertIn("usage", out)


class ReadFullReplyTests(unittest.TestCase):
    RULE = {"provider": None, "voice": None}

    def read(self, alive=True, resp=None):
        with (
            mock.patch.object(cv, "_daemon_alive", return_value=alive),
            mock.patch.object(cv, "_resolve_tty", return_value="/dev/pts/3"),
            mock.patch.object(cv, "_send_to_daemon", return_value=resp) as send,
        ):
            return cv._read_full_reply(config(), self.RULE), send

    def test_asks_the_daemon_for_this_terminal(self):
        msg, send = self.read(resp={"queued": True})
        self.assertEqual(msg, "reading the full reply")
        self.assertEqual(send.call_args.args[0]["op"], "more")
        self.assertEqual(send.call_args.args[0]["tty_path"], "/dev/pts/3")

    def test_passes_the_daemon_error_on(self):
        msg, _ = self.read(resp={"error": "no reply kept for this terminal yet"})
        self.assertEqual(msg, "no reply kept for this terminal yet")

    def test_no_answer_is_an_error_not_success(self):
        msg, _ = self.read(resp=None)
        self.assertTrue(msg.startswith("error:"))

    def test_no_daemon_means_nothing_to_read(self):
        msg, send = self.read(alive=False)
        send.assert_not_called()
        self.assertTrue(msg.startswith("nothing to read"))


class SetupHookTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.settings = os.path.join(tmp.name, "settings.json")
        command = os.path.join(tmp.name, "commands", "voice.md")
        patcher = mock.patch.multiple(cv, SETTINGS_PATH=self.settings, COMMAND_PATH=command)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_setup_installs_a_synchronous_summary_hook(self):
        with mock.patch.object(cv, "load_config", return_value=config()), \
             mock.patch.object(cv, "save_config"), \
             mock.patch.object(cv, "_invoker", return_value="/usr/bin/claude-voice"), \
             mock.patch("builtins.print"):
            cv.cmd_setup()
        with open(self.settings) as f:
            hooks = json.load(f)["hooks"]["UserPromptSubmit"][0]["hooks"]
        summary = [h for h in hooks if h["command"].endswith("summary-context")]
        self.assertEqual(len(summary), 1)
        self.assertFalse(summary[0].get("async", False))
        self.assertEqual(cv._summary_hook_warning(), "")

    def test_warning_when_the_summary_hook_is_missing(self):
        with open(self.settings, "w") as f:
            json.dump({"hooks": {"UserPromptSubmit": [
                {"hooks": [{"command": "claude-voice claim", "async": True}]}]}}, f)
        self.assertIn("run claude-voice setup again", cv._summary_hook_warning())


if __name__ == "__main__":
    unittest.main()
