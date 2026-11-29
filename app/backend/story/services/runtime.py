"""Application runtime: provider resolution, generation jobs and Ollama pull jobs."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass, field
from typing import Any, AsyncIterator, Callable

import httpx
from sqlalchemy import select

from ..config import Settings
from ..db import Database
from ..models import MemoryExtractionRun, Message, ModelProfile, Provider, Story, TurnAnalysis, now_iso
from ..providers import ADAPTERS, ChatMessage, ProviderAdapter, ProviderError
from ..secrets_store import SecretStore
from . import settings_service

log = logging.getLogger(__name__)
CHECKPOINT_SECONDS = 1.0


class ConsentRequired(Exception):
    def __init__(self, provider: Provider):
        super().__init__("cloud consent required")
        # plain values: the ORM instance is expired once the request's session rolls back
        self.provider_id = provider.id
        self.provider_name = provider.display_name


class NoModelConfigured(Exception):
    pass


def story_params(profile_params: dict[str, Any] | None, story: Story, hosted: bool, context_limit: int | None = None) -> dict[str, Any]:
    """A profile's parameters with the story's own output limit (v1.6.2): on hosted models, and on local models whose window can
    afford it (v1.6.4). In a smaller or unknown local window that limit would come out of the story's context. Stories without
    one keep the profile's value. In any window a reply may take at most half, so the input can never be planned below zero."""
    from .context_builder import effective_window

    params = dict(profile_params or {})
    window = effective_window(context_limit, params)
    limit = (story.settings_json or {}).get("max_tokens")
    if hosted:
        # v0.7.8 (Kurio's phone test): on a hosted model the higher of the profile's and the story's limit wins. The story's
        # limit (3,000 by default before) used to override a profile set to 30,000, and hidden reasoning shares that budget.
        own = int(params.get("max_tokens") or 0)
        if limit or own:
            params["max_tokens"] = max(int(limit or 0), own)
    elif limit and (window or 0) >= settings_service.ROOMY_LOCAL_WINDOW:
        params["max_tokens"] = limit
    if window and int(params.get("max_tokens") or 0) > window // 2:
        params["max_tokens"] = window // 2
    # v0.6 (phase 9): a reply may not run far past its target length. Long free runs are where small models loop
    # (one 740-token reply told the same scene twice). A reply cut by this ceiling is trimmed to its last sentence.
    # v0.7.8: local models only. On hosted models the target length stays a prompt instruction: the ceiling cut DeepSeek
    # replies at 590 tokens (440 + the info block), all of it spent on hidden reasoning when thinking was on.
    cap = None if hosted else length_cap((story.settings_json or {}).get("output_length"),
                                         words=settings_service.preset_in_words((story.settings_json or {}).get("preset_id")))
    if cap and int(params.get("max_tokens") or cap + 1) > cap:
        params["max_tokens"] = cap
    if not hosted and "repeat_penalty" not in params:
        params["repeat_penalty"] = settings_service.LOCAL_REPEAT_PENALTY  # story narration only, never JSON requests
    return params


def length_cap(output_length: str | None, *, words: bool = False) -> int | None:
    """Ceiling on a reply's tokens for the story's target length ("short (1–2 paragraphs)", "medium ...", "long ...").
    ``words``: the style counts the target in words (Cinematic); step 1: its ceiling follows the word target."""
    text = (output_length or "").lower()
    caps = settings_service.REPLY_TOKEN_CAPS_WORDS if words else settings_service.REPLY_TOKEN_CAPS
    for word, cap in caps.items():
        if text.startswith(word):
            return cap
    return None


@dataclass
class Resolved:
    provider: Provider
    profile: ModelProfile
    adapter: ProviderAdapter
    story: Story | None = None  # set for story narration only; analysis and memory capture keep their own budgets
    extra_max_tokens: int = 0  # phase 2 (step 4): room for the info block after the story

    @property
    def params(self) -> dict[str, Any]:
        if self.story is not None:
            p = story_params(self.profile.generation_settings_json, self.story, self.adapter.is_cloud, self.profile.context_limit)
            if self.extra_max_tokens and p.get("max_tokens"):
                p["max_tokens"] = int(p["max_tokens"]) + self.extra_max_tokens
            return p
        return dict(self.profile.generation_settings_json or {})


@dataclass
class AppContext:
    settings: Settings
    db: Database
    secrets: SecretStore
    transport: httpx.AsyncBaseTransport | None = None  # injected by tests
    generations: "GenerationManager" = None  # type: ignore[assignment]
    pulls: "PullManager" = None  # type: ignore[assignment]
    extraction: Any = None
    background: set[asyncio.Task] = field(default_factory=set)
    background_futures: set[Any] = field(default_factory=set)
    loop: asyncio.AbstractEventLoop | None = None

    def adapter_for(self, provider: Provider) -> ProviderAdapter:
        cls = ADAPTERS.get(provider.provider_type)
        if cls is None:
            raise ProviderError("bad_request", f"Unknown provider type '{provider.provider_type}'.")
        key = self.secrets.get(provider.secret_reference) if provider.secret_reference else None
        return cls(provider.base_url, key, dict(provider.nonsecret_config_json or {}), transport=self.transport)

    def resolve(self, db, profile_id: str | None, *, require_consent: bool = True) -> Resolved:
        if not profile_id:
            raise NoModelConfigured("No model selected. Pick a provider and model in the top bar or in Settings → Providers.")
        profile = db.get(ModelProfile, profile_id)
        if profile is None:
            raise NoModelConfigured("The selected model profile no longer exists. Choose another model.")
        provider = db.get(Provider, profile.provider_id)
        if provider is None or not provider.is_enabled:
            raise NoModelConfigured(f"The provider for '{profile.display_name}' is disabled or missing.")
        adapter = self.adapter_for(provider)
        if require_consent and adapter.is_cloud and not (provider.nonsecret_config_json or {}).get("cloud_consent_at"):
            raise ConsentRequired(provider)
        return Resolved(provider, profile, adapter)

    def story_profile_id(self, db, story: Story) -> str | None:
        return (story.settings_json or {}).get("model_profile_id") or settings_service.get(db, "default_model_profile_id")

    def extraction_profile_id(self, db, story: Story) -> str | None:
        src = settings_service.get(db, "extraction_model_source")
        if src == "none":
            return None
        if src == "separate":
            return settings_service.get(db, "extraction_model_profile_id")
        return self.story_profile_id(db, story)

    def spawn(self, coro):
        """Schedule a coroutine on the server loop, from the loop itself or from a worker thread."""
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is not None and (self.loop is None or running is self.loop):
            t = asyncio.create_task(coro)
            self.background.add(t)
            t.add_done_callback(self.background.discard)
            return t
        if self.loop is None:
            raise RuntimeError("Server event loop not initialised")
        fut = asyncio.run_coroutine_threadsafe(coro, self.loop)  # cancel() propagates to the task
        self.background_futures.add(fut)  # tracked so shutdown can cancel jobs started from worker threads
        fut.add_done_callback(self.background_futures.discard)
        return fut


# --------------------------------------------------------------------------- generation jobs
@dataclass
class GenerationJob:
    message_id: str
    story_id: str
    branch_id: str
    text: str = ""
    status: str = "streaming"
    error: dict[str, Any] | None = None
    subscribers: list[asyncio.Queue] = field(default_factory=list)
    cancel_requested: bool = False
    task: asyncio.Task | None = None
    marker_filter: Any = None  # v1.5 immersive mode: removes reaction markers from the stream (services/immersive.py)
    tag_filter: Any = None  # v1.7 portrait tags: removes [Name:N] tags from the stream (services/portrait_tags.py)
    live: Any = None  # v0.6 portraits while writing: who speaks in each paragraph (services/live_speakers.py)
    # step 1 (test report "50 tours"): {"player_turn", "protagonist"} when a reply with no story in it (only "```",
    # "[The player's turn]" or the player's action told again) is asked for once more instead of being kept
    story_check: dict[str, Any] | None = None
    info_filter: Any = None  # phase 2 (step 4): takes the narrator's <info> block out of the story (services/info_table.py)
    # v0.7.8 a continued reply: what its first part recorded (tags, cost), merged with what the new part adds
    earlier: dict[str, Any] | None = None

    def publish(self, event: dict[str, Any]) -> None:
        for q in list(self.subscribers):
            q.put_nowait(event)


def _join(before: str, piece: str) -> str:
    """v0.7.8: the first words of a continued reply. A model often starts again with a space or a line break, or repeats
    straight after the last character; add one space between two words that would otherwise run together."""
    if not before or not piece:
        return piece
    if before[-1].isspace() or piece[0].isspace():
        return piece
    if piece[0].isalnum() and (before[-1].isalnum() or before[-1] in ".,;:!?\"»”)—…*_"):
        return " " + piece  # a cut in the middle of a word is rarer than one between two words
    return piece


def diagnostics(r: Resolved, job: GenerationJob, params: dict[str, Any], first_text: float | None, duration: float) -> dict[str, Any]:
    """How a reply ended, for the optional details under it. Counts, ids and a hash only: no text, prompt or reasoning."""
    fin, used = r.adapter.last_finish or {}, r.adapter.last_usage or {}
    out, thought = used.get("completion_tokens"), used.get("reasoning_tokens")
    return {"model": r.profile.model_id, "provider": fin.get("provider"), "generation_id": fin.get("generation_id"),
            "status": job.status, "finish_reason": fin.get("reason"), "native_finish_reason": fin.get("native"),
            "reasoning": fin.get("reasoning"), "max_tokens": params.get("max_tokens"), "input_tokens": used.get("prompt_tokens"),
            "output_tokens": out, "reasoning_tokens": thought, "cached_tokens": used.get("cached_tokens"),
            "visible_tokens": out - thought if out is not None and thought is not None else None,
            "first_text_s": round(first_text, 2) if first_text is not None else None, "duration_s": duration,
            "chars": len(job.text), "text_hash": hashlib.sha1(job.text.encode("utf-8")).hexdigest()[:12],
            "error": (job.error or {}).get("category")}


class GenerationManager:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx
        self.jobs: dict[str, GenerationJob] = {}
        self.on_complete: list[Callable[[str], Any]] = []
        # v0.6 (phase 9) narration first: the side requests after a reply (scene analysis, memory capture, summaries),
        # per story. A local server answers one request at a time (or shares the GPU between them), so when the player
        # sends the next message they are stopped: the reply starts at once. Capture and summaries catch up later.
        self.side_tasks: dict[str, set[Any]] = {}

    def active_for_branch(self, branch_id: str) -> GenerationJob | None:
        return next((j for j in self.jobs.values() if j.branch_id == branch_id and j.status == "streaming"), None)

    def start(self, message: Message, resolved: Resolved, system: str, messages: list[ChatMessage],
              marker_filter: Any = None, live: Any = None, story_check: dict[str, Any] | None = None,
              info: bool = False, prefix: str = "", earlier: dict[str, Any] | None = None) -> GenerationJob:
        from .portrait_tags import TagFilter
        job = GenerationJob(message.id, message.story_id, message.branch_id, marker_filter=marker_filter,
                            tag_filter=TagFilter(), live=live if marker_filter is None else None,
                            story_check=story_check if marker_filter is None else None, earlier=earlier)
        if prefix:  # v0.7.8 continuing a cut reply: the new words follow the text kept so far (tag positions too)
            job.text = prefix
            job.tag_filter.clean = prefix
            job.tag_filter._at_line_start = prefix.endswith("\n")
        if info:
            from .info_table import InfoFilter
            job.info_filter = InfoFilter()
        self.jobs[message.id] = job
        self.stop_side_requests(message.story_id)
        job.task = self.ctx.spawn(self._run(job, resolved, system, messages))
        return job

    def stop_side_requests(self, story_id: str) -> int:
        tasks = [t for t in self.side_tasks.pop(story_id, set()) if not t.done()]
        for t in tasks:
            t.cancel()
        if tasks:
            log.info("narration first: %d side request(s) of story %s stopped", len(tasks), story_id)
        return len(tasks)

    def cancel(self, message_id: str) -> bool:
        job = self.jobs.get(message_id)
        if not job or job.status != "streaming":
            return False
        job.cancel_requested = True
        if job.task:
            job.task.cancel()
        return True

    def _save(self, job: GenerationJob, *, final: bool, meta: dict[str, Any] | None = None) -> None:
        with self.ctx.db.session() as db:
            m = db.get(Message, job.message_id)
            if m is None:
                return
            m.content = job.text
            m.status = job.status if final else "streaming"
            if meta:
                md = dict(m.generation_metadata_json or {})
                md.update(meta)
                m.generation_metadata_json = md

    async def _run(self, job: GenerationJob, r: Resolved, system: str, messages: list[ChatMessage]) -> None:
        started = time.monotonic()
        last_ck = started
        first_text: float | None = None
        params = r.params
        attempt = 1
        try:
            while True:
                async for piece in r.adapter.stream_chat(r.profile.model_id, system, messages, params):
                    if not piece:
                        continue
                    if job.info_filter is not None:  # the info block is read by the app, never shown in the story
                        piece = job.info_filter.feed(piece)
                        if not piece:
                            continue
                    if job.tag_filter is not None:  # the player never sees portrait tags, not even while streaming
                        piece = job.tag_filter.feed(piece)
                        if not piece:
                            continue
                    if job.marker_filter is not None:
                        piece = job.marker_filter.feed(piece)
                        if not piece:
                            continue
                    if first_text is None and job.earlier is not None:
                        piece = _join(job.text, piece)
                        if job.tag_filter is not None:
                            job.tag_filter.clean = job.text + piece
                    first_text = first_text or time.monotonic() - started
                    job.text += piece
                    job.publish({"type": "delta", "text": piece})
                    self._follow_speakers(job)
                    if time.monotonic() - last_ck >= CHECKPOINT_SECONDS:
                        await asyncio.to_thread(self._save, job, final=False)
                        last_ck = time.monotonic()
                if job.info_filter is not None:
                    rest = job.info_filter.flush()
                    if rest and job.tag_filter is not None:
                        rest = job.tag_filter.feed(rest)
                    if rest:
                        job.text += rest
                        job.publish({"type": "delta", "text": rest})
                if job.tag_filter is not None:
                    tail = job.tag_filter.flush()
                    if tail and job.marker_filter is not None:
                        tail = job.marker_filter.feed(tail)
                    if tail:
                        job.text += tail
                        job.publish({"type": "delta", "text": tail})
                self._follow_speakers(job, final=True)
                r.adapter.raise_if_cut_off(params)
                if attempt == 1 and job.story_check is not None and not self._has_story(job):
                    attempt = 2
                    log.info("generation %s: no story in the reply (only notes or the player's turn again); asking once more",
                             job.message_id)
                    self._restart(job)
                    continue
                break
            job.status = "complete" if job.text.strip() else "failed"
            if not job.text.strip():
                job.error = ProviderError("invalid_response", f"{r.adapter.label} returned an empty response.").to_dict()
            elif attempt == 2 and not self._has_story(job):
                job.status = "failed"
                job.error = {"category": "no_story", "message": "The model answered twice without any story (only notes "
                             "or your own action told again). Press Retry, or change your message a little."}
        except asyncio.CancelledError:
            job.status = "cancelled"
        except ProviderError as e:
            job.status = "partial" if job.text.strip() else "failed"
            job.error = e.to_dict()
            log.warning("generation failed: %s (%s)", e.message, e.category)
        except Exception as e:  # never lose partial text on unexpected errors
            job.status = "partial" if job.text.strip() else "failed"
            job.error = {"category": "internal", "message": "Unexpected error during generation.", "details": f"{type(e).__name__}: {e}"}
            log.exception("unexpected generation error")
        meta = {"finished_at": now_iso(), "duration_s": round(time.monotonic() - started, 2),
                "approx_output_tokens": len(job.text) // 4, "error": job.error,
                **({"usage": r.adapter.last_usage} if r.adapter.last_usage else {}),
                # v0.6.2: everything this reply cost (a reply asked twice is billed twice)
                **({"spent_cost": r.adapter.spent_cost} if getattr(r.adapter, "spent_cost", 0) else {})}
        if meta.get("spent_cost"):
            from .usage import add_spend_ctx
            await asyncio.to_thread(add_spend_ctx, self.ctx, meta["spent_cost"])  # v0.6.2: this month's spending
        if job.earlier and job.earlier.get("spent_cost"):  # v0.7.8: a continued reply costs both of its parts
            meta["spent_cost"] = round(float(job.earlier["spent_cost"]) + float(meta.get("spent_cost") or 0), 8)
        meta["diagnostics"] = diagnostics(r, job, params, first_text, meta["duration_s"])
        if job.tag_filter is not None and job.tag_filter.tags:
            meta["portrait_tags_raw"] = job.tag_filter.found()  # resolved to characters by portrait_tags.apply
        if job.live is not None and job.live.beats:
            meta["live_speakers"] = job.live.found()  # shown at once by portrait_tags.apply when no tag was written
        if job.tag_filter is not None and job.tag_filter.music:
            meta["music_tags"] = job.tag_filter.music  # v0.5: what the story's music player follows (services/music.py)
        if job.tag_filter is not None and job.tag_filter.events:
            meta["event_tags"] = job.tag_filter.events  # v0.6 planned events played in this reply (services/story_events.py)
        if job.tag_filter is not None and job.tag_filter.choices:
            meta["choice_tags"] = job.tag_filter.choices
        for k, v in (job.earlier or {}).items():  # v0.7.8: the first part's tags come first
            if k != "spent_cost" and isinstance(v, list):
                meta[k] = v + [x for x in meta.get(k) or [] if x not in v]
        if job.info_filter is not None:
            block = job.info_filter.block
            if block is None and job.text:
                from .info_table import split_loose
                job.text, block = split_loose(job.text)
            meta["info_raw"] = block  # None: the narrator wrote no block (the scene analysis runs instead)
        log.info("generation %s: %s", job.message_id, meta["diagnostics"])  # figures and ids only, never story text
        if job.marker_filter is not None:
            try:
                job.marker_filter.flush()
                job.text, meta["immersive"] = job.marker_filter.finalize(job.status == "complete")
            except Exception:  # never lose the reply over the presentation layer
                log.exception("immersive finalisation failed; keeping the streamed text")
                meta["immersive"] = {"mode": "immersive", "status": "fallback", "reason": "internal error"}
        shutting_down = False
        try:
            await asyncio.shield(asyncio.to_thread(self._save, job, final=True, meta=meta))
        except asyncio.CancelledError:  # app shutting down: still persist the final text/status, then stop
            self._save(job, final=True, meta=meta)
            shutting_down = True
        job.publish({"type": "done", "status": job.status, "error": job.error})
        # keep the finished job briefly for late subscribers without holding the task open (clean shutdown)
        asyncio.get_running_loop().call_later(30, self.jobs.pop, job.message_id, None)
        if shutting_down:
            raise asyncio.CancelledError
        for cb in self.on_complete:
            try:
                res = cb(job.message_id)
                if asyncio.iscoroutine(res):
                    t = self.ctx.spawn(res)
                    self.side_tasks.setdefault(job.story_id, set()).add(t)
                    t.add_done_callback(lambda done, s=job.story_id: self.side_tasks.get(s, set()).discard(done))
            except Exception:
                log.exception("post-generation hook failed")

    @staticmethod
    def _has_story(job: GenerationJob) -> bool:
        from .reply_cleanup import has_story
        try:
            chk = job.story_check or {}
            return has_story(job.text, chk.get("player_turn") or "", set(chk.get("protagonist") or ()))
        except Exception:  # never lose a reply over this check
            log.exception("story check failed")
            return True

    @staticmethod
    def _restart(job: GenerationJob) -> None:
        """Step 1: forget a reply without story and start over on the same message (the screen is cleared)."""
        from .portrait_tags import TagFilter
        job.text = ""
        job.tag_filter = TagFilter()
        if job.info_filter is not None:
            from .info_table import InfoFilter
            job.info_filter = InfoFilter()
        if job.live is not None:
            job.live.beats = []
            job.live._cache = {}
        job.publish({"type": "snapshot", "text": "", "status": "streaming"})
        job.publish({"type": "portraits", "beats": []})

    @staticmethod
    def _follow_speakers(job: GenerationJob, final: bool = False) -> None:
        """v0.6: the portrait of whoever speaks, as soon as a tag or a name next to the quotes shows it."""
        if job.live is None:
            return
        try:
            beats = job.live.feed(job.text, job.tag_filter.tags if job.tag_filter is not None else [], final=final)
        except Exception:  # never lose the reply over a portrait
            log.exception("live speaker detection failed; turned off for this reply")
            job.live = None
            return
        if beats is not None:
            job.publish({"type": "portraits", "beats": beats})

    async def subscribe(self, message_id: str) -> AsyncIterator[dict[str, Any]]:
        job = self.jobs.get(message_id)
        if job is None:
            await asyncio.sleep(0.3)  # tiny window between placeholder commit and job registration
            job = self.jobs.get(message_id)
        if job is None:
            with self.ctx.db.session() as db:
                m = db.get(Message, message_id)
                if m is not None and m.status == "streaming":
                    # no job owns this placeholder any more: it can never finish, so record it as interrupted
                    m.status = "partial" if m.content.strip() else "failed"
                    md = dict(m.generation_metadata_json or {})
                    md["error"] = {"category": "interrupted", "message": "This response was interrupted. The text saved so far is kept."}
                    m.generation_metadata_json = md
            with self.ctx.db.session() as db:
                m = db.get(Message, message_id)
                if m is None:
                    yield {"type": "error", "error": {"message": "Message not found"}}
                    return
                yield {"type": "snapshot", "text": m.content, "status": m.status}
                yield {"type": "done", "status": m.status, "error": (m.generation_metadata_json or {}).get("error")}
            return
        q: asyncio.Queue = asyncio.Queue()
        job.subscribers.append(q)
        try:
            yield {"type": "snapshot", "text": job.text, "status": job.status}
            if job.live is not None and job.live.beats:
                yield {"type": "portraits", "beats": job.live.view()}
            if job.status != "streaming":
                yield {"type": "done", "status": job.status, "error": job.error}
                return
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield {"type": "ping"}
                    continue
                yield ev
                if ev["type"] == "done":
                    return
        finally:
            if q in job.subscribers:
                job.subscribers.remove(q)


def recover_interrupted(db_: Database) -> int:
    """Messages left 'streaming' by a crash/restart become 'partial' (or 'failed' when empty)."""
    n = 0
    with db_.session() as db:
        for m in db.scalars(select(Message).where(Message.status == "streaming")):
            m.status = "partial" if m.content.strip() else "failed"
            md = dict(m.generation_metadata_json or {})
            md["error"] = {"category": "interrupted", "message": "The app stopped while this response was streaming. "
                           "The text saved so far is kept; you can regenerate or continue."}
            m.generation_metadata_json = md
            n += 1
        # background work that no task owns any more would otherwise look busy forever (and refuse a retry)
        msg = "Interrupted: the app stopped while this was running. Retry to run it again."
        for a in db.scalars(select(TurnAnalysis).where(TurnAnalysis.status.in_(("pending", "running")))):
            a.status, a.error = "failed", msg
            a.suggestions_error = msg if not a.suggestions_json else a.suggestions_error
        # v0.6 (test 30 tours, B1): a capture left "running" was stopped, not broken: "cancelled" lets automatic capture
        # resume (a "failed" run without a category would pause it until the player acts in the Journal)
        for r in db.scalars(select(MemoryExtractionRun).where(MemoryExtractionRun.status.in_(("queued", "running")))):
            r.status, r.error_summary, r.finished_at = "cancelled", msg, now_iso()
            r.result_json = {**(r.result_json or {}), "error_category": "interrupted"}
    return n


# --------------------------------------------------------------------------- ollama pulls
@dataclass
class PullJob:
    id: str
    provider_id: str
    model: str
    status: str = "running"  # running | succeeded | failed | cancelled
    last: dict[str, Any] = field(default_factory=dict)
    error: str | None = None
    subscribers: list[asyncio.Queue] = field(default_factory=list)
    task: asyncio.Task | None = None
    started_at: str = field(default_factory=now_iso)

    def snapshot(self) -> dict[str, Any]:
        return {"id": self.id, "provider_id": self.provider_id, "model": self.model, "status": self.status,
                "progress": self.last, "error": self.error, "started_at": self.started_at}


class PullManager:
    def __init__(self, ctx: AppContext):
        self.ctx = ctx
        self.jobs: dict[str, PullJob] = {}

    def start(self, provider: Provider, model: str) -> PullJob:
        import uuid

        for j in self.jobs.values():
            if j.model == model and j.provider_id == provider.id and j.status == "running":
                return j
        job = PullJob(uuid.uuid4().hex, provider.id, model)
        self.jobs[job.id] = job
        adapter = self.ctx.adapter_for(provider)
        job.task = self.ctx.spawn(self._run(job, adapter))
        return job

    async def _run(self, job: PullJob, adapter) -> None:
        try:
            async for obj in adapter.pull(job.model):
                job.last = {k: obj.get(k) for k in ("status", "digest", "total", "completed")}
                for q in job.subscribers:
                    q.put_nowait({"type": "progress", **job.snapshot()})
            job.status = "succeeded" if job.last.get("status") == "success" else "failed"
            if job.status == "failed":
                job.error = f"Ollama ended the download without a success status (last status: {job.last.get('status')})."
        except asyncio.CancelledError:
            job.status = "cancelled"
        except ProviderError as e:
            job.status, job.error = "failed", e.message
        except Exception as e:  # pragma: no cover
            job.status, job.error = "failed", f"{type(e).__name__}: {e}"
        for q in job.subscribers:
            q.put_nowait({"type": "done", **job.snapshot()})

    def cancel(self, job_id: str) -> bool:
        j = self.jobs.get(job_id)
        if j and j.status == "running" and j.task:
            j.task.cancel()
            return True
        return False

    async def subscribe(self, job_id: str) -> AsyncIterator[dict[str, Any]]:
        j = self.jobs.get(job_id)
        if j is None:
            yield {"type": "error", "error": "Unknown download job"}
            return
        q: asyncio.Queue = asyncio.Queue()
        j.subscribers.append(q)
        try:
            yield {"type": "progress", **j.snapshot()}
            if j.status != "running":
                yield {"type": "done", **j.snapshot()}
                return
            while True:
                try:
                    ev = await asyncio.wait_for(q.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield {"type": "ping"}
                    continue
                yield ev
                if ev["type"] == "done":
                    return
        finally:
            if q in j.subscribers:
                j.subscribers.remove(q)
