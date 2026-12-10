"""What every kind of job is made of: the context its stages work in, what a stage captures and produces, and the
description of a kind that the runner drives without knowing what its engine calls do.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, ValidationError

from voices.compute import LOCAL_COMPUTE, ComputeSelection
from voices.domain.engine_contracts import Engine, Role
from voices.domain.errors import JobRecordError, VoicesError
from voices.jobs.model import JsonObject

KindName = Literal["preview", "render", "design", "review", "transcribe", "align"]
# (file name, digest) -> the job file's bytes, refused when they no longer match the digest.
BlobReader = Callable[[str, str], bytes]


class Contract(BaseModel):
    """A request or stage record: unknown fields are refused and nothing changes once made."""

    model_config = ConfigDict(extra="forbid", frozen=True)


@dataclass(frozen=True, slots=True)
class StageContext:
    """What stages work against: the home's engine, its library and its outputs.

    ``compute`` is the legacy SSH lane a Studio started with ``--compute dgx`` speaks, designs and transcribes on;
    every other Studio and service uses ``engine``.
    """

    engine: Engine
    library: Path
    out_dir: Path
    compute: ComputeSelection = LOCAL_COMPUTE


@dataclass(frozen=True, slots=True)
class CapturedStage:
    """One stage's captured input, or why it could not be captured."""

    input: JsonObject | None
    error: VoicesError | None = None


@dataclass(frozen=True, slots=True)
class Capture:
    """Every stage of a new job, and the files its inputs name."""

    stages: tuple[CapturedStage, ...]
    blobs: Mapping[str, bytes]


@dataclass(frozen=True, slots=True)
class StageOutput:
    """What one engine call produced: a record and the WAV it describes, or no WAV for a kind that makes no audio
    (recognition, alignment)."""

    output: JsonObject
    audio: bytes | None


@dataclass(frozen=True, slots=True)
class Kind:
    """One kind of job: the model roles a stage needs, how a stage runs, the captured files it reads and, for kinds
    that publish, where.

    A stage that needs no role does no engine work (a review whose transcript was supplied): the runner runs it
    in place and never asks a lane for a worker. Once no stage left to run reads a captured file, it is removed.
    """

    name: KindName
    roles: Callable[[JsonObject], frozenset[Role]]
    run: Callable[[JsonObject, BlobReader, StageContext], StageOutput]
    publish: Callable[[JsonObject, bytes, str, StageContext], JsonObject] | None = None
    publication_root: Callable[[StageContext], Path] | None = None
    reads: Callable[[JsonObject], frozenset[str]] = lambda _stage_input: frozenset()


def uses(role: Role) -> Callable[[JsonObject], frozenset[Role]]:
    """A kind whose every stage needs the one model role given."""
    roles = frozenset((role,))
    return lambda _stage_input: roles


def reads(field: str) -> Callable[[JsonObject], frozenset[str]]:
    """A kind whose stage reads the one captured file its input names under ``field``."""

    def named(stage_input: JsonObject) -> frozenset[str]:
        name = stage_input.get(field)
        return frozenset((name,)) if isinstance(name, str) else frozenset()

    return named


def parse_stage[M: BaseModel](model: type[M], data: JsonObject) -> M:
    """Read a stage record back; a record that no longer fits its kind is damaged, not a bug to retry."""
    try:
        return model.model_validate(data)
    except ValidationError as exc:
        raise JobRecordError(f"A stage record no longer reads as a {model.__name__}: {exc}") from exc
