import gzip
import os
import random
import time

import pytest
from starlette.testclient import TestClient

from web_edit.app import create_app
from web_edit.uploads import EXPIRE_SECONDS, FOLDER

HEADERS = {"X-Web-Edit": "1"}


@pytest.fixture
def client(tmp_path):
    with TestClient(create_app(tmp_path), base_url="http://localhost") as client:
        yield client


def start(client, data, path="folder/file.bin", **extra):
    body = {"path": path, "name": "file.bin", "size": len(data), "modified": 1, **extra}
    return client.post("/api/uploads", headers=HEADERS, json=body)


def send(client, upload, data, index, compress=True):
    offset = index * upload["piece_size"]
    piece = data[offset : offset + upload["piece_size"]]
    headers = dict(HEADERS)
    if compress:
        piece = gzip.compress(piece)
        headers["Content-Encoding"] = "gzip"
    return client.put(
        f"/api/uploads/{upload['id']}/{index}", headers=headers, content=piece
    )


def finish(client, upload, **body):
    return client.post(f"/api/uploads/{upload['id']}", headers=HEADERS, json=body)


def test_pieces_in_any_order_resume_and_join(client, tmp_path):
    data = random.Random(1).randbytes(2_000_003)
    upload = start(client, data).json()
    assert upload["pieces"] == 100
    order = random.Random(2).sample(range(100), 100)
    for index in order[:60]:
        assert send(client, upload, data, index, index % 2).status_code == 200
    missing = finish(client, upload)
    assert missing.status_code == 409 and missing.json()["restart"]
    resumed = start(client, data).json()
    assert resumed["id"] == upload["id"]
    assert resumed["received"] == sorted(order[:60])
    for index in order[60:]:
        send(client, upload, data, index)
    result = finish(client, upload)
    assert result.status_code == 201
    assert (tmp_path / "folder/file.bin").read_bytes() == data
    # A repeated request, after a lost response, reports the same result.
    assert finish(client, upload).json() == result.json()
    client.delete(f"/api/uploads/{upload['id']}", headers=HEADERS)
    assert not (tmp_path / FOLDER / upload["id"]).exists()
    assert [e["name"] for e in client.get("/api/browse").json()["entries"]] == [
        "folder"
    ]


@pytest.mark.parametrize("data,pieces", [(b"", 0), (b"x", 1), (b"x" * 40_000, 3)])
def test_small_files(client, tmp_path, data, pieces):
    upload = start(client, data).json()
    assert upload["pieces"] == pieces
    for index in range(pieces):
        send(client, upload, data, index)
    assert finish(client, upload).status_code == 201
    assert (tmp_path / "folder/file.bin").read_bytes() == data


def test_bad_pieces_are_not_recorded(client):
    data = b"x" * 40_000
    upload = start(client, data).json()
    url = f"/api/uploads/{upload['id']}/0"
    good = gzip.compress(data[: upload["piece_size"]])
    encoded = {**HEADERS, "Content-Encoding": "gzip"}
    bomb = gzip.compress(b"\0" * 50_000_000)
    for body in (b"junk", good[:-4], good + b"extra", gzip.compress(b"x"), bomb):
        assert client.put(url, headers=encoded, content=body).status_code == 422
    for body in (b"short", b"x" * 20_000):
        assert client.put(url, headers=HEADERS, content=body).status_code == 422
    encoded["Content-Encoding"] = "br"
    assert client.put(url, headers=encoded, content=b"x").status_code == 415
    assert send(client, upload, data, 3).status_code == 400
    assert start(client, data).json()["received"] == []


def test_conflicts(client, tmp_path):
    (tmp_path / "exists.txt").write_text("original")
    conflict = start(client, b"new", "exists.txt")
    assert conflict.status_code == 409
    version = conflict.json()["version"]
    upload = start(client, b"new", "exists.txt", version=version).json()
    send(client, upload, b"new", 0)
    assert finish(client, upload).status_code == 409
    assert (tmp_path / "exists.txt").read_text() == "original"
    assert finish(client, upload, version=version).status_code == 201
    assert (tmp_path / "exists.txt").read_text() == "new"


def test_unknown_expired_and_unsafe(client, tmp_path):
    fake = {"id": "0" * 32, "piece_size": 1}
    for response in (send(client, fake, b"x", 0), finish(client, fake)):
        assert response.status_code == 404 and response.json()["restart"]
    assert start(client, b"x", "../escape").status_code == 403
    old = start(client, b"old", "old").json()
    past = time.time() - EXPIRE_SECONDS - 10
    os.utime(tmp_path / FOLDER / old["id"], (past, past))
    start(client, b"new", "new")
    assert not (tmp_path / FOLDER / old["id"]).exists()


def test_symlinked_upload_folder_is_refused(client, tmp_path, tmp_path_factory):
    (tmp_path / FOLDER).symlink_to(tmp_path_factory.mktemp("outside"))
    assert start(client, b"x").status_code == 403
