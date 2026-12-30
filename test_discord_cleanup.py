import http.client
import json
import os
import urllib.request
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from io import BytesIO
from unittest import mock
from urllib.error import HTTPError, URLError

import discord_cleanup


class FakeResponse:
    def __init__(self, status, payload=b"{}"):
        self.status = status
        self._payload = payload

    def read(self):
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


class FakeOpener:
    def __init__(self, side_effect):
        self.side_effect = side_effect

    def open(self, request):
        if isinstance(self.side_effect, Exception):
            raise self.side_effect
        return self.side_effect(request)


class LoadEnvFileTests(unittest.TestCase):
    def test_load_env_file_sets_missing_values(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            env_path = os.path.join(temp_dir, ".env")
            with open(env_path, "w", encoding="utf-8") as env_file:
                env_file.write("# comment\n")
                env_file.write("DISCORD_TOKEN=test-token\n")

            with mock.patch.dict(os.environ, {}, clear=True):
                discord_cleanup.load_env_file(env_path)
                self.assertEqual(os.environ["DISCORD_TOKEN"], "test-token")

    def test_load_env_file_does_not_override_existing_environment(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            env_path = os.path.join(temp_dir, ".env")
            with open(env_path, "w", encoding="utf-8") as env_file:
                env_file.write("DISCORD_TOKEN=file-token\n")

            with mock.patch.dict(os.environ, {"DISCORD_TOKEN": "shell-token"}, clear=True):
                discord_cleanup.load_env_file(env_path)
                self.assertEqual(os.environ["DISCORD_TOKEN"], "shell-token")


class ApiRequestTests(unittest.TestCase):
    def test_api_request_sends_json_body_for_delete(self):
        captured = {}

        def fake_urlopen(request):
            captured["data"] = request.data
            captured["headers"] = dict(request.header_items())
            return FakeResponse(204, b"")

        opener = FakeOpener(fake_urlopen)
        result = discord_cleanup.api_request(
            "DELETE",
            "/users/@me/guilds/123",
            "token",
            data=discord_cleanup.LEAVE_GUILD_DATA,
            opener=opener,
        )

        self.assertIsNone(result)
        self.assertEqual(captured["data"], b'{"lurking": false}')
        self.assertEqual(captured["headers"]["Content-type"], "application/json")

    def test_api_request_returns_failed_sentinel_on_http_error(self):
        error = HTTPError(
            url="https://discord.com/api/v10/users/@me/guilds/123",
            code=400,
            msg="Bad Request",
            hdrs=None,
            fp=BytesIO(b'{"message": "The request body contains invalid JSON.", "code": 50109}'),
        )

        with mock.patch("builtins.print"):
            result = discord_cleanup.api_request(
                "DELETE",
                "/users/@me/guilds/123",
                "token",
                data=discord_cleanup.LEAVE_GUILD_DATA,
                opener=FakeOpener(error),
            )

        self.assertIs(result, discord_cleanup.REQUEST_FAILED)

    def test_api_request_returns_failed_sentinel_on_url_error(self):
        with mock.patch("builtins.print"):
            with mock.patch("time.sleep"):
                result = discord_cleanup.api_request(
                    "DELETE",
                    "/users/@me/guilds/123",
                    "token",
                    data=discord_cleanup.LEAVE_GUILD_DATA,
                    attempt=discord_cleanup.NETWORK_RETRY_ATTEMPTS,
                    opener=FakeOpener(URLError(FileNotFoundError(2, "No such file or directory"))),
                )

        self.assertIs(result, discord_cleanup.REQUEST_FAILED)


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.output = self.start_patch("builtins.print")
        self.sleep = self.start_patch("time.sleep")
        self.start_patch("discord_cleanup.build_https_opener",
                         side_effect=AssertionError("unexpected network access"))

    def start_patch(self, target, *args, **kwargs):
        patcher = mock.patch(target, *args, **kwargs)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def assert_failure(self, func, *args):
        with self.assertRaises(SystemExit) as raised:
            func(*args)
        self.assertEqual(raised.exception.code, 1)


class RequestReliabilityTests(OfflineTests):
    def request(self, effects, attempt=1):
        self.open = mock.Mock(side_effect=effects)
        return discord_cleanup.api_request(
            "GET", "/test", "token", attempt=attempt, opener=FakeOpener(self.open)
        )

    def test_rate_limit_delay(self):
        for body, header, expected in [
            (b"<html>", "2.5", 2.5),
            (b"<html>", None, 5),
            (b"\xff", "invalid", 5),
            (b"[]", "1", 1),
            (b'{"retry_after":1e20}', None, 300.0),
            (b'{}', "1e20", 300.0),
            (b'{"retry_after":0}', "4", 0),
            (b'{"retry_after":0.25}', None, 0.25),
            (b'{"retry_after":true}', None, 5),
            (b'{"retry_after":-1}', "2", 2),
            (b'{"retry_after":NaN}', "inf", 5),
            (b'{"retry_after":1e999}', "-2", 5),
        ]:
            with self.subTest(body=body, header=header):
                self.sleep.reset_mock()
                headers = {"Retry-After": header} if header else None
                error = HTTPError("url", 429, "limited", headers, BytesIO(body))
                self.assertEqual(self.request([error, FakeResponse(200)]), {})
                self.sleep.assert_called_once_with(expected)

    def test_independent_retry_counts(self):
        limits = [HTTPError("url", 429, "limited", None, BytesIO(b"{}")) for _ in range(2)]
        self.assertIsNone(self.request(limits + [URLError("offline"), FakeResponse(204)]))
        self.assertEqual(self.open.call_count, 4)
        self.assertEqual(self.sleep.call_args_list, [
            mock.call(5), mock.call(5), mock.call(discord_cleanup.NETWORK_RETRY_DELAY)
        ])

    def test_unreadable_error_body(self):
        for result in (OSError("read failed"), None, "unexpected"):
            with self.subTest(result=result):
                fp = mock.Mock()
                fp.read.side_effect = [result]
                error = HTTPError("url", 403, "forbidden", None, fp)
                self.assertIs(self.request([error]), discord_cleanup.REQUEST_FAILED)
                self.assertEqual(self.open.call_count, 1)
                self.sleep.assert_not_called()

    def test_unreadable_rate_limit_body_uses_header(self):
        fp = mock.Mock()
        fp.read.side_effect = OSError("read failed")
        error = HTTPError("url", 429, "limited", {"Retry-After": "7"}, fp)
        self.assertIsNone(self.request([error, FakeResponse(204)]))
        self.sleep.assert_called_once_with(7)

    def test_rate_limit_exhaustion(self):
        for attempt in (1, 4, 5):
            with self.subTest(attempt=attempt):
                self.sleep.reset_mock()
                errors = [HTTPError("url", 429, "limited", None, BytesIO(b"{}"))
                          for _ in range(6 - attempt)]
                self.assertIs(self.request(errors, attempt), discord_cleanup.REQUEST_FAILED)
                self.assertEqual(self.open.call_count, 6 - attempt)
                self.assertEqual(self.sleep.call_count, 5 - attempt)

    def test_persistent_rate_limit_with_single_fake_error(self):
        error = HTTPError("url", 429, "limited", None, BytesIO(b"{}"))
        result = discord_cleanup.api_request("GET", "/", "token", opener=FakeOpener(error))
        self.assertIs(result, discord_cleanup.REQUEST_FAILED)
        self.assertEqual(self.sleep.call_count, 4)

    def test_network_retries_reuse_opener(self):
        for error in (URLError("offline"), TimeoutError(), OSError(), http.client.HTTPException()):
            with self.subTest(error=error):
                self.sleep.reset_mock()
                self.assertEqual(self.request([error, FakeResponse(200)]), {})
                self.assertEqual(self.open.call_count, 2)
                self.sleep.assert_called_once_with(discord_cleanup.NETWORK_RETRY_DELAY)

    def test_network_exhaustion(self):
        self.assertIs(self.request([TimeoutError()] * 3), discord_cleanup.REQUEST_FAILED)
        self.assertEqual(self.open.call_count, 3)
        self.assertEqual(self.sleep.call_count, 2)

    def test_opener_director_timeout(self):
        opener = urllib.request.OpenerDirector()
        opener.open = mock.Mock(return_value=FakeResponse(204))
        self.assertIsNone(discord_cleanup.api_request("GET", "/", "token", opener=opener))
        opener.open.assert_called_once_with(mock.ANY, timeout=30)

    def test_invalid_responses(self):
        for response in (FakeResponse(200, b"html"), FakeResponse(200, b"\xff"),
                         HTTPError("url", 500, "error", None, BytesIO(b"\xff"))):
            with self.subTest(response=response):
                self.assertIs(self.request([response]), discord_cleanup.REQUEST_FAILED)
                self.sleep.assert_not_called()


class GuildTests(OfflineTests):
    page = [{"id": str(i), "name": "test"} for i in range(1, 201)]

    def test_failed_pages_abort_all_commands(self):
        args = SimpleNamespace(server_ids=["1"], execute=True, category=False)
        prompt = self.start_patch("builtins.input")
        for pages in ([discord_cleanup.REQUEST_FAILED], [self.page, discord_cleanup.REQUEST_FAILED]):
            for func in (discord_cleanup.get_guilds, discord_cleanup.cmd_list,
                         discord_cleanup.cmd_cleanup, discord_cleanup.cmd_leave):
                with self.subTest(page=len(pages), func=func.__name__):
                    with mock.patch.object(discord_cleanup, "api_request", side_effect=pages) as api:
                        if func is discord_cleanup.get_guilds:
                            self.assertIs(func("token"), discord_cleanup.REQUEST_FAILED)
                        else:
                            self.assert_failure(func, args, "token")
                        self.assertEqual(api.call_count, len(pages))
                        prompt.assert_not_called()

    def test_bad_pages_and_cursor_cycles(self):
        other = [{"id": "400"}] * 200
        for pages in ([None], [{}], ["bad"], [[None]], [[{}]], [[{"id": 1}]],
                      [self.page, self.page], [self.page, self.page[-1:]],
                      [self.page, other, self.page]):
            with self.subTest(pages=pages):
                with mock.patch.object(discord_cleanup, "api_request", side_effect=pages):
                    self.assertIs(discord_cleanup.get_guilds("token"), discord_cleanup.REQUEST_FAILED)

    def test_malformed_guild_ids(self):
        for sid in ("123#x", "123/4", "0123", "0", "١٢٣", "²", " 123 ", True):
            with self.subTest(sid=sid):
                with mock.patch.object(discord_cleanup, "api_request", return_value=[{"id": sid}]):
                    self.assertIs(discord_cleanup.get_guilds("token"), discord_cleanup.REQUEST_FAILED)

    def test_overlapping_pages_keep_first_occurrence(self):
        last = [{"id": "200", "name": "changed"}, {"id": "201"}]
        with mock.patch.object(discord_cleanup, "api_request", side_effect=[self.page, last]):
            self.assertEqual(discord_cleanup.get_guilds("token"), self.page + last[1:])

    def test_successful_pagination(self):
        last = [{"id": "201"}]
        with mock.patch.object(discord_cleanup, "api_request", side_effect=[self.page, last]) as api:
            self.assertEqual(discord_cleanup.get_guilds("token"), self.page + last)
            api.assert_called_with("GET", "/users/@me/guilds?limit=200&after=200", "token")

    def test_main_rejects_invalid_user(self):
        self.start_patch("sys.argv", ["cli", "--token", "token", "list"])
        self.start_patch("discord_cleanup.configure_console_output")
        self.start_patch("discord_cleanup.load_env_file")
        cmd = self.start_patch("discord_cleanup.cmd_list")
        for user in (None, ["username", "id"], {"id": "1"}, {"username": "me"}):
            with mock.patch.object(discord_cleanup, "get_user_info", return_value=user):
                self.assert_failure(discord_cleanup.main)
        cmd.assert_not_called()


class CommandTests(OfflineTests):
    def setUp(self):
        super().setUp()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "whitelist.json"
        self.start_patch("discord_cleanup.__file__", str(self.path.with_name("cli.py")))
        self.guilds = self.start_patch("discord_cleanup.get_guilds", return_value=[
            {"id": "123456789012345678", "name": "first"}, {"id": "2", "name": "second"}
        ])
        self.prompt = self.start_patch("builtins.input", return_value="yes")
        self.api = self.start_patch("discord_cleanup.api_request", return_value=None)

    def cleanup(self, execute=True):
        discord_cleanup.cmd_cleanup(SimpleNamespace(execute=execute), "token")

    def test_numeric_and_padded_ids_are_kept(self):
        self.path.write_text('[123456789012345678, " 2 "]', encoding="utf-8")
        self.cleanup()
        self.output.assert_any_call("Nothing to leave.")
        self.prompt.assert_not_called()
        self.api.assert_not_called()

    def test_empty_membership(self):
        self.guilds.return_value = []
        self.cleanup()
        self.output.assert_any_call("Nothing to leave.")
        self.prompt.assert_not_called()

    def test_invalid_whitelists_stop_before_plan(self):
        for raw in ('"123"', '{}', '[', 'null', '[true]', '[false]', '[1, "abc"]',
                    '["0123"]', '["0"]', '["١٢٣"]', '["²"]', '["123#x"]',
                    '[" "]', '[-1]', '[0]', '[1.5]', '[{}]', '[[]]', '[null]'):
            with self.subTest(raw=raw):
                self.path.write_text(raw, encoding="utf-8")
                self.assert_failure(self.cleanup)
        self.path.write_bytes(b"\xff")
        self.assert_failure(self.cleanup)
        self.path.unlink()
        self.path.mkdir()
        self.assert_failure(self.cleanup)
        self.assertNotIn(mock.call("\n--- Plan ---"), self.output.call_args_list)
        self.prompt.assert_not_called()
        self.api.assert_not_called()

    def test_atomic_sorted_dry_run(self):
        self.guilds.return_value = [{"id": sid, "owner": True, "name": sid} for sid in ("9", "1")]
        with mock.patch("os.link", wraps=os.link) as link:
            self.cleanup(False)
        link.assert_called_once()
        source, target = map(Path, link.call_args.args)
        self.assertEqual(source.parent, self.path.parent)
        self.assertNotEqual(source, target)
        self.assertEqual(target, self.path)
        self.assertEqual(json.loads(target.read_text(encoding="utf-8")), ["1", "9"])
        self.assertFalse(source.exists())
        self.api.assert_not_called()

    def test_failed_link_cleans_up(self):
        with mock.patch("os.link", side_effect=PermissionError()):
            self.assert_failure(self.cleanup, False)
        self.assertEqual(list(self.path.parent.iterdir()), [])

    def test_concurrent_whitelist_creation(self):
        link = os.link

        def competing_writer(source, destination):
            self.path.write_text('["2"]', encoding="utf-8")
            link(source, destination)

        with mock.patch("os.link", side_effect=competing_writer):
            self.cleanup(False)
        self.assertEqual(self.path.read_text(encoding="utf-8"), '["2"]')
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        self.api.assert_not_called()

    def test_unnamed_guilds_in_all_commands(self):
        self.guilds.return_value = [{"id": "1"}, {"id": "2", "name": None}]
        for category in (False, True):
            discord_cleanup.cmd_list(SimpleNamespace(category=category), "token")
            self.output.assert_any_call("  1  (unnamed)")
            self.output.assert_any_call("  2  (unnamed)")
            self.output.reset_mock()
        self.cleanup()
        discord_cleanup.cmd_leave(SimpleNamespace(server_ids=["1", "2"]), "token")
        self.assertEqual(self.api.call_count, 4)
        self.output.assert_any_call("  Leaving (unnamed)...", end=" ", flush=True)

    def test_cancel(self):
        for error in (EOFError, KeyboardInterrupt):
            self.prompt.side_effect = error
            self.cleanup()
            self.output.assert_called_with("Cancelled.")
        self.api.assert_not_called()

    def test_cleanup_reports_failure_after_all_deletes(self):
        self.api.side_effect = [discord_cleanup.REQUEST_FAILED, None]
        self.assert_failure(self.cleanup)
        self.assertEqual(self.api.call_count, 2)
        self.output.assert_any_call("\nDone: 1 left, 1 failed")

    def test_leave_order_and_failure(self):
        args = SimpleNamespace(server_ids=[" 2 ", "123456789012345678", "2"])
        self.api.side_effect = [discord_cleanup.REQUEST_FAILED, None]
        self.assert_failure(discord_cleanup.cmd_leave, args, "token")
        self.assertEqual(self.api.call_args_list, [
            mock.call("DELETE", "/users/@me/guilds/" + sid, "token",
                      data=discord_cleanup.LEAVE_GUILD_DATA)
            for sid in ("2", "123456789012345678")
        ])

    def test_env_quotes_and_export(self):
        self.path.write_text("""export DISCORD_TOKEN='abc'
DOUBLE="a=b"
MIXED='abc"
NESTED="'abc'"
SINGLE='
""", encoding="utf-8")
        with mock.patch.dict(os.environ, {}, clear=True):
            discord_cleanup.load_env_file(self.path)
            self.assertEqual(dict(os.environ), {
                "DISCORD_TOKEN": "abc", "DOUBLE": "a=b", "MIXED": "'abc\"",
                "NESTED": "'abc'", "SINGLE": "'"
            })

    def test_env_read_error(self):
        discord_cleanup.load_env_file(self.path.parent)
        self.output.assert_called_once()


if __name__ == "__main__":
    unittest.main()
