"""Attachments: files a run stores with a step or with the run itself.

The container holds no MIMICK credential, so a file goes to mimickd's
RunReportService, which needs the run token and stores the file for the run.
The attach record then places it under its step.
"""

from __future__ import annotations

import codecs
import io
import mimetypes
import os
from collections.abc import Iterator
from typing import TYPE_CHECKING, BinaryIO

from mimick import _attrs, _env, _events
from mimick.appliance.v1 import run_report_pb2, run_report_pb2_grpc

if TYPE_CHECKING:
    from mimick.run import Run

CHUNK = 256 << 10


def _chunks(f: BinaryIO, name: str, media_type: str) -> Iterator[run_report_pb2.FileChunk]:
    first = True
    while True:
        data = f.read(CHUNK)
        if first or data:
            yield run_report_pb2.FileChunk(
                name=name if first else "", media_type=media_type if first else "", data=data
            )
            first = False
        if not data:
            return


def media_type_of(f: BinaryIO, name: str) -> str:
    """The type the extension says, else text when the start of the file reads
    as UTF-8, as the Go CLI sniffs it. Leaves f at its start."""
    if guessed := mimetypes.guess_type(name)[0]:
        return guessed
    head = f.read(512)
    f.seek(0)
    try:
        # Incremental, so a character the 512-byte cut splits is not an error.
        codecs.getincrementaldecoder("utf-8")().decode(head, final=False)
    except UnicodeDecodeError:
        return "application/octet-stream"
    return "text/plain; charset=utf-8" if b"\x00" not in head else "application/octet-stream"


def attach_bytes(run: Run, task_id: str, name: str, data: bytes, media_type: str = "") -> str:
    """Uploads data held in memory under name, and writes the attach record."""
    return _upload(run, task_id, io.BytesIO(data), name, media_type)


def attach(run: Run, task_id: str, path: str, name: str = "", media_type: str = "") -> str:
    """Uploads path and writes the attach record. Returns the file id."""
    with open(path, "rb") as f:
        return _upload(run, task_id, f, name or os.path.basename(path), media_type)


def _upload(run: Run, task_id: str, f: BinaryIO, name: str, media_type: str) -> str:
    media_type = media_type or media_type_of(f, name)
    stub = run_report_pb2_grpc.RunReportServiceStub(_env.channel(run._env))
    resp = stub.UploadFile(_chunks(f, name, media_type))
    run._emitter.emit(
        _events.Event(
            _attrs.EVENT_TASK_ATTACH,
            f"Attached {name}",
            task_id=task_id,
            attrs={
                _attrs.FILE_ID: resp.file_id,
                _attrs.FILE_NAME: name,
                _attrs.FILE_SIZE: str(resp.size),
                _attrs.FILE_MEDIA_TYPE: media_type,
            },
        )
    )
    return str(resp.file_id)
