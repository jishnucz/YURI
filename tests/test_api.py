import io
import json
import unittest
from unittest import mock
from urllib.error import HTTPError

from yuri.ai.api import ApiClient
from yuri.ai.ollama import OllamaError


class FakeResponse(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class ApiClientTests(unittest.TestCase):
    @mock.patch("yuri.ai.api.urlopen")
    def test_streams_openai_style_chunks(self, urlopen: mock.Mock) -> None:
        lines = [
            b": keep-alive\n",
            b'data: {"choices":[{"delta":{"content":"At your "}}]}\n',
            b'data: {"choices":[{"delta":{"content":"service."}}]}\n',
            b"data: [DONE]\n",
        ]
        urlopen.return_value = FakeResponse(b"".join(lines))
        client = ApiClient("https://api.example/v1", "secret", "fast-model")

        self.assertEqual("".join(client.stream_chat([{"role": "user", "content": "hi"}])), "At your service.")
        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.example/v1/chat/completions")
        self.assertEqual(request.get_header("Authorization"), "Bearer secret")
        self.assertEqual(json.loads(request.data)["model"], "fast-model")

    @mock.patch("yuri.ai.api.urlopen")
    def test_bad_key_becomes_a_clear_error(self, urlopen: mock.Mock) -> None:
        urlopen.side_effect = HTTPError("u", 401, "Unauthorized", {}, io.BytesIO(b"{}"))
        with self.assertRaisesRegex(OllamaError, "rejected the API key"):
            list(ApiClient("https://api.example/v1", "bad", "m").stream_chat([]))

    @mock.patch("yuri.ai.api.urlopen")
    def test_provider_errors_do_not_echo_request_details_and_malformed_chunks_fail(self, urlopen):
        client = ApiClient("https://api.example/v1", "test", "model")
        for payload in (b'{"error":{"message":"private prompt"}}', b'{"choices":{}}'):
            with self.subTest(payload=payload):
                urlopen.return_value = FakeResponse(b"data: " + payload + b"\n")
                with self.assertRaises(OllamaError) as failure:
                    list(client.stream_chat([]))
                self.assertNotIn("private prompt", str(failure.exception))

    @mock.patch("yuri.ai.api.urlopen")
    def test_busy_or_retired_model_falls_back_to_the_backup(self, urlopen: mock.Mock) -> None:
        urlopen.side_effect = [
            HTTPError("u", 503, "Busy", {}, io.BytesIO(b"{}")),
            FakeResponse(b'data: {"choices":[{"delta":{"content":"Hi"}}]}\ndata: [DONE]\n'),
        ]
        client = ApiClient("https://api.example/v1", "key", "big", backup_model="small")

        self.assertEqual("".join(client.stream_chat([])), "Hi")
        self.assertEqual(json.loads(urlopen.call_args.args[0].data)["model"], "small")

    @mock.patch("yuri.ai.api.ApiClient.list_models", return_value=["models/gemini-x", "models/other"])
    def test_save_rejects_unknown_model_with_suggestions(self, _models: mock.Mock) -> None:
        with self.assertRaisesRegex(OllamaError, "gemini-x"):
            ApiClient.save("Gemini (free tier)", "key", "not-a-model")


if __name__ == "__main__":
    unittest.main()
