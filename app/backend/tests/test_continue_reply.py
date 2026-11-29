"""v0.7.8 (Kurio's phone test, 29/11/2026): a reply cut off by the output limit or a lost connection can be continued
instead of written again. The kept text stays, the model gets it back with a note, and the new words are appended."""
import json

import httpx

import support  # noqa: F401
from support import AppTestCase

CALLS: list[dict] = []
PARTS = ["Artemis disengaged, stepping back. Her breath", "came hard and even. \"Again,\" she said."]


def fake_model(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content or b"{}")
    if request.url.path.endswith("/models"):
        return httpx.Response(200, json={"data": [{"id": "cut-test"}]})
    if not body.get("stream"):
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]})
    CALLS.append(body)
    first = len(CALLS) == 2  # call 1 is the story's opening
    text = PARTS[0] if first else PARTS[1] if len(CALLS) == 3 else "The hall was quiet."
    sse = "data: " + json.dumps({"choices": [{"delta": {"content": text}, "finish_reason": None}]}) + "\n\n"
    sse += "data: " + json.dumps({"choices": [{"delta": {}, "finish_reason": "length" if first else "stop"}],
                                  "usage": {"prompt_tokens": 100, "completion_tokens": 20}}) + "\n\n"
    sse += "data: [DONE]\n\n"
    return httpx.Response(200, content=sse.encode(), headers={"content-type": "text/event-stream"})


class ContinueReplyTest(AppTestCase):
    def test_a_cut_reply_is_continued_in_place(self):
        from story.services.runtime import _join
        self.assertEqual(_join("Her breath", "came hard"), " came hard")
        self.assertEqual(_join("Her breath ", "came"), "came")
        self.assertEqual(_join("She said.", "\n\nThen"), "\n\nThen")
        self.ctx.transport = httpx.MockTransport(fake_model)
        prov = self.post("/providers", {"provider_type": "openai_compat", "display_name": "Fake",
                                        "base_url": "http://localhost:1234/v1"})
        pid = (prov.get("provider") or prov)["id"]
        prof = self.post("/model-profiles", {"provider_id": pid, "model_id": "cut-test", "context_limit": 16384,
                                             "make_default": True})
        sid = self.new_story("Cut", world_slug="lumencia_academy")["id"]
        self.client.patch(f"/api/stories/{sid}", json={"settings": {"model_profile_id": (prof.get("profile") or prof)["id"]}})
        r = self.post(f"/stories/{sid}/start")
        self.wait_reply(sid, r["assistant_message_id"])
        CALLS.clear()
        CALLS.append({})  # so the next narrator call is number 2 (the cut one)
        r = self.post(f"/stories/{sid}/turns", {"content": "I keep fighting."})
        mid = r["assistant_message_id"]
        m = self.wait_reply(sid, mid)
        self.assertEqual(m["status"], "partial")
        self.assertEqual(m["content"], PARTS[0])
        r2 = self.post(f"/stories/{sid}/messages/{mid}/continue")
        self.assertEqual(r2["assistant_message_id"], mid)  # the same message, no new alternative
        m = self.wait_reply(sid, mid)
        self.assertEqual(m["status"], "complete")
        self.assertTrue(m["content"].startswith(PARTS[0] + " came hard"), m["content"])
        sent = CALLS[-1]["messages"]
        self.assertEqual(sent[-2]["role"], "assistant")
        self.assertEqual(sent[-2]["content"], PARTS[0])
        self.assertIn("cut off", sent[-1]["content"])
        # a finished reply cannot be continued
        bad = self.client.post(f"/api/stories/{sid}/messages/{mid}/continue")
        self.assertGreaterEqual(bad.status_code, 400)
