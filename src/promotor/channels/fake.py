"""The recording fake channel: records every call in memory and can be told to fail, time out,
or succeed without returning.

Architecture §11. Owner: Phase A.2.

`calls` is every `publish` call the pipeline made, with the content it handed over. `posts` is
what the channel holds — what the public would see. The fake does not de-duplicate: publishing
the same idempotency key twice makes two posts, so a test that counts `posts` proves the
*pipeline* publishes exactly once (EV-6).
"""

import asyncio
import copy
from collections import deque
from dataclasses import dataclass
from typing import Any

from promotor.channels.base import (
    Checkpoint,
    ConstraintViolation,
    ItemContent,
    MetricSample,
    PermanentError,
    PublishedRef,
    PublishRequest,
    PublishResult,
    TransientError,
)
from promotor.runtime import Runtime
from promotor.schemas.enums import ChannelName, FailureCode


class SimulatedCrash(BaseException):
    """The worker process died inside `publish`.

    A `BaseException`, so nothing in the pipeline catches it: no code after the call runs, as
    after a real crash. The test that scripted it catches it.
    """


@dataclass(frozen=True)
class PublishCall:
    """One `publish` call, with a copy of the content as it was received."""

    request: PublishRequest
    content: dict[str, Any]
    checkpoint: dict[str, Any]

    @property
    def idempotency_key(self) -> str:
        return self.request.idempotency_key


@dataclass(frozen=True)
class Post:
    """Something the channel accepted."""

    idempotency_key: str
    content: dict[str, Any]
    result: PublishResult


@dataclass(frozen=True)
class _Step:
    """How the next `publish` call behaves."""

    # Whether the channel accepts the post before the call ends the way `error` says.
    accepted: bool
    error: BaseException | None


class FakeChannelAdapter:
    channel = ChannelName.FAKE

    def __init__(self, rt: Runtime) -> None:
        self.rt = rt
        self.calls: list[PublishCall] = []
        self.posts: list[Post] = []
        self.reconcile_calls: list[str] = []
        # What `validate` reports for any content.
        self.violations: list[ConstraintViolation] = []
        # What `fetch_metrics` reports, by published ref.
        self.metrics: dict[str, dict[str, int]] = {}
        # Seconds each `publish` call takes, so that two workers can overlap.
        self.delay_seconds: float = 0
        self._script: deque[_Step] = deque()

    # --- Scripting ------------------------------------------------------------------------

    def fail_transient(
        self, times: int = 1, message: str = "the fake channel is busy", *, accepted: bool = False
    ) -> None:
        """The next `times` publishes raise `TransientError`. With `accepted`, the channel took
        the post before it reported the error."""
        self._script.extend(_Step(accepted, TransientError(message)) for _ in range(times))

    def fail_permanent(
        self, code: FailureCode = FailureCode.CHANNEL_ERROR, times: int = 1, message: str = ""
    ) -> None:
        """The next `times` publishes raise `PermanentError`; the channel has no post."""
        self._script.extend(_Step(False, PermanentError(code, message)) for _ in range(times))

    def time_out(self, times: int = 1, *, accepted: bool = False) -> None:
        """The next `times` publishes time out. With `accepted`, the channel took the post
        before the response was lost."""
        self._script.extend(
            _Step(accepted, TimeoutError("the fake channel timed out")) for _ in range(times)
        )

    def crash_after_accepting(self) -> None:
        """The next publish succeeds on the channel, and the worker dies before it returns."""
        self._script.append(_Step(True, SimulatedCrash()))

    def posts_for(self, idempotency_key: str) -> list[Post]:
        return [post for post in self.posts if post.idempotency_key == idempotency_key]

    # --- ChannelAdapter -------------------------------------------------------------------

    async def validate(self, content: ItemContent) -> list[ConstraintViolation]:
        return list(self.violations)

    async def publish(self, request: PublishRequest, checkpoint: Checkpoint) -> PublishResult:
        content = copy.deepcopy(dict(request.content))
        self.calls.append(PublishCall(request, content, dict(checkpoint.data)))
        await asyncio.sleep(self.delay_seconds)
        step = self._script.popleft() if self._script else _Step(True, None)
        result: PublishResult | None = None
        if step.accepted:
            ref = f"fake-{len(self.posts) + 1}"
            result = PublishResult(ref=ref, url=f"https://fake.invalid/posts/{ref}")
            self.posts.append(Post(request.idempotency_key, content, result))
        if step.error is not None:
            raise step.error
        assert result is not None
        await checkpoint.save(ref=result.ref)
        return result

    async def reconcile(
        self, request: PublishRequest, checkpoint: Checkpoint
    ) -> PublishResult | None:
        self.reconcile_calls.append(request.idempotency_key)
        posts = self.posts_for(request.idempotency_key)
        return posts[0].result if posts else None

    async def fetch_metrics(self, published: PublishedRef) -> MetricSample | None:
        metrics = self.metrics.get(published.ref)
        if metrics is None:
            return None
        return MetricSample(source="fake", metrics=dict(metrics), collected_at=self.rt.clock.now())
