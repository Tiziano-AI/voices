"""Submit one job to a Voices listener and follow it to its end, as a command waits for the work it asked for.

A command sends its request under a client key of its own; the same key and request return the job already made,
so a submit whose answer was lost is sent again, never queued twice. It then waits on the job's view (``GET
/api/jobs/{id}?wait=25``), giving the revision it saw and whether it saw the queue paused, so each wait answers as
soon as either changes. In human mode each change of why the job waits (the GPU lane's reasons, a paused queue) or
of what it runs is one line on stderr; in JSON mode nothing is. A connection lost while submitting or following is
tried again for ``RECONNECT_SECONDS`` (a restarted service runs the job again from its store) before the command
gives up, naming the job for ``voices jobs wait``; once a connection was lost, nothing more is sent until the
listener proves to be the same Voices service (:meth:`ServiceClient.connect`). Ctrl-C asks the service to cancel the
job and follows it to its end; a second Ctrl-C stops following. Ctrl-C before the submit was answered looks the job
up by its key (a read) and cancels it if the submit made it, never sending the submit again. ``docs/spark-cli.md``
owns this contract.
"""

import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Final

import httpx
from pydantic import TypeAdapter, ValidationError

from voices.domain.errors import (
    EXIT_INTERNAL,
    EXIT_INTERRUPTED,
    CommandInterruptedError,
    JobCancelledError,
    ReportedError,
    ServiceControlError,
    ServiceNotRunningError,
    ServiceVersionMismatchError,
    VoicesError,
    error_class,
)
from voices.edge.job_views import QUEUE_STALLED, JobView, StageView
from voices.jobs.model import ENDED
from voices.spark.client import ServiceClient

WAIT_SECONDS: Final = 25.0  # The longest wait a listener holds a request for.
WAIT_TIMEOUT: Final = WAIT_SECONDS + 15.0
SUBMIT_TIMEOUT: Final = 180.0  # A submit with audio decodes it first, within the listener's own time limit.
RECONNECT_SECONDS: Final = 120.0
RECONNECT_PAUSE: Final = 1.0
DOING: Final[dict[str, str]] = {
    "preview": "Speaking",
    "render": "Speaking",
    "design": "Designing",
    "review": "Transcribing",
    "transcribe": "Transcribing",
    "align": "Aligning",
}
Say = Callable[[str], None]
Body = dict[str, object]
JOB_LIST: Final = TypeAdapter(list[JobView])


def new_client_key() -> str:
    """A key for one command's job: a repeat of its submit with it returns that job, never a second one."""
    return f"cli-{uuid.uuid4().hex}"


def progress_line(view: JobView) -> str | None:
    """What a person waiting for the job is told about it now; None once it has ended."""
    if view.state in ENDED:
        return None
    if view.reason is not None:
        ahead = f" ({view.ahead} ahead of it)" if view.reason.code == "behind_job" and view.ahead else ""
        return f"{view.reason.text}{ahead}"
    if view.state == "queued":
        return "Waiting in the queue."
    if view.state == "publishing":
        return "Saving what it made."
    running = next((stage.index for stage in view.stages if stage.state in ("running", "publishing")), 0)
    count = f" ({running + 1} of {len(view.stages)})" if len(view.stages) > 1 else ""
    return f"{DOING.get(view.kind, 'Running')}{count}."


def stage_failure(stage: StageView) -> ReportedError:
    """The product error a failed stage reports, with the code and exit status a Mac gives it."""
    error = stage.error
    if error is None:
        return ReportedError("internal", f"Step {stage.index + 1} of the job ended {stage.state}.", EXIT_INTERNAL)
    known = error_class(code=error.code)
    return ReportedError(error.code, error.message, EXIT_INTERNAL if known is None else known.exit_code)


def finished_stage(view: JobView, index: int = 0) -> StageView:
    """The stage that ended ``done``; its failure or the job's cancel otherwise, as the error it is."""
    stage = view.stages[index]
    if stage.state == "done":
        return stage
    if stage.state == "failed":
        raise stage_failure(stage)
    raise JobCancelledError(f"Job {view.id} was cancelled before it finished, from the Studio or another command.")


@dataclass
class Follower:
    """Jobs on one listener as a command follows them; ``say`` writes a person's progress lines (None: JSON mode).

    ``clock`` and ``pause`` time the reconnect window; tests give their own.
    """

    client: ServiceClient
    say: Say | None = None
    clock: Callable[[], float] = time.monotonic
    pause: Callable[[float], None] = time.sleep
    reconnect_seconds: float = RECONNECT_SECONDS
    _said: str | None = field(default=None, init=False)
    _lost: bool = field(default=False, init=False)  # A connection was lost since the listener was last identified.

    def run(self, path: str, body: Callable[[str], Body]) -> JobView:
        """Submit ``body(key)`` to ``path`` under a new client key and follow the job to its end; Ctrl-C cancels
        it. The ended view is returned whatever its state; a cancel by Ctrl-C raises ``job_cancelled`` (130)."""
        key = new_client_key()
        sent = body(key)
        try:
            view = self._retrying(lambda: self._post(path, sent), None)
        except KeyboardInterrupt:
            return self._cancel_unanswered(key)
        try:
            return self.follow(view)
        except KeyboardInterrupt:
            return self.cancel_and_follow(view.id)

    def view(self, job_id: str) -> JobView:
        """The job as the listener shows it now."""
        return _job(self.client.request("GET", f"/api/jobs/{job_id}"))

    def follow(self, view: JobView) -> JobView:
        """Wait until the job ends, telling a person why it waits; a lost connection is tried again."""
        while True:
            self._show(view)
            if view.state in ENDED:
                return view
            params: dict[str, float | int | bool] = {
                "wait": WAIT_SECONDS,
                "revision": view.revision,
                "stalled": view.reason is not None and view.reason.code == QUEUE_STALLED,
            }
            path = f"/api/jobs/{view.id}"
            view = self._retrying(
                lambda: _job(self.client.request("GET", path, params=params, timeout=WAIT_TIMEOUT)), view.id
            )

    def cancel(self, job_id: str) -> JobView:
        """Ask the listener to cancel the job: one waiting ends at once, one running stops its current step."""
        return _job(self.client.request("POST", f"/api/jobs/{job_id}/cancel"))

    def cancel_and_follow(self, job_id: str) -> JobView:
        """Cancel the job and follow it to its end; a job that finished first is returned as it ended."""
        self._tell(f"Cancelling job {job_id}.")
        try:
            view = self.follow(self._retrying(lambda: self.cancel(job_id), job_id))
        except KeyboardInterrupt:
            raise CommandInterruptedError(
                f"Stopped following job {job_id} after asking to cancel it. "
                f"`voices jobs show {job_id}` says how it ended."
            ) from None
        if view.state == "cancelled":
            raise JobCancelledError(cancelled_words(view), EXIT_INTERRUPTED)
        self._tell(f"Job {job_id} had already {'finished' if view.state == 'done' else 'failed'}.")
        return view

    def _cancel_unanswered(self, key: str) -> JobView:
        """Ctrl-C came before the submit was answered: identify the listener, look the job up by its key (a read,
        which waits for a submission of the key under way, and after which one whose caller left makes none) and
        cancel it if the submit made it. Nothing that could make the job is sent again."""
        try:
            self.client.connect()
            self._lost = False
            found = keyed_job(self.client, key)
        except KeyboardInterrupt:
            raise CommandInterruptedError(
                "Stopped before the Voices service said whether it queued the job; its Studio's queue shows it."
            ) from None
        except VoicesError as error:
            raise CommandInterruptedError(
                f"Stopped. {error} It is not known whether it queued the job first; its Studio's queue shows it."
            ) from None
        if found is None:
            raise CommandInterruptedError(
                "Stopped before the Voices service queued the job: it has no job from this command, and nothing more "
                "was sent."
            )
        return self.cancel_and_follow(found.id)

    def _post(self, path: str, sent: Body) -> JobView:
        return _job(self.client.request("POST", path, timeout=SUBMIT_TIMEOUT, **sent))

    def _retrying[T](self, action: Callable[[], T], job_id: str | None) -> T:
        """Run ``action``; while the listener does not answer, try again for the reconnect window. Once a connection
        was lost, the listener is identified before ``action`` sends anything to it again: another Voices, or one
        that runs other source, gets nothing."""
        lost_at: float | None = None
        while True:
            try:
                if self._lost:
                    self.client.connect()
                    self._lost = False
                    self._tell("The Voices service answers again.")
                return action()
            except ServiceVersionMismatchError as error:
                raise ServiceVersionMismatchError(f"{error}{_kept(job_id)}") from None
            except ServiceControlError as error:
                raise ServiceControlError(f"{error}{_kept(job_id)}") from None
            except ServiceNotRunningError as error:
                self._lost = True
                now = self.clock()
                if lost_at is None:
                    lost_at = now
                    self._tell(f"{error} Trying again for {self.reconnect_seconds:.0f} seconds.")
                elif now - lost_at >= self.reconnect_seconds:
                    raise ServiceNotRunningError(f"{error}{_kept(job_id)}") from error
                self.pause(RECONNECT_PAUSE)

    def _show(self, view: JobView) -> None:
        line = progress_line(view)
        if line is not None and line != self._said:
            self._said = line
            self._tell(line)

    def _tell(self, line: str) -> None:
        if self.say is not None:
            self.say(line)


def cancelled_words(view: JobView) -> str:
    """Say that the job was cancelled, whether the service could record it yet, and what of it was kept."""
    held = (
        " The service cannot record the cancel yet, because it cannot save its work now; it keeps the cancel and "
        "records it once it can. If the service restarts before then, it forgets the cancel and the job may run again."
        if view.cancel_held
        else ""
    )
    kept = [stage.voice_id or f"step {stage.index + 1}" for stage in view.stages if stage.state == "done"]
    done = f" What finished before it is kept: {', '.join(kept)}." if kept else ""
    return f"Cancelled job {view.id}.{held}{done}"


def keyed_job(client: ServiceClient, key: str) -> JobView | None:
    """The job a client key made on the listener, if it keeps one; asking makes none."""
    response = client.request("GET", "/api/jobs", params={"client_key": key})
    try:
        found = JOB_LIST.validate_json(response.content)
    except ValidationError as error:
        raise ServiceControlError(
            f"The Voices listener answered with something that is not a job list: {error}"
        ) from None
    if len(found) > 1:
        raise ServiceControlError(f"The Voices listener answered {len(found)} jobs for one client key.")
    return found[0] if found else None


def _kept(job_id: str | None) -> str:
    if job_id is None:
        return " It may have queued the job before the connection was lost; its Studio's queue shows it."
    return f" Job {job_id} is kept: once the service answers, `voices jobs wait {job_id}` follows it again."


def _job(response: httpx.Response) -> JobView:
    try:
        return JobView.model_validate_json(response.content)
    except ValidationError as error:
        raise ServiceControlError(f"The Voices listener answered with something that is not a job: {error}") from None
