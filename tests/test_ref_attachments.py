"""Ref attachments (images and other binaries under refs/): the upload route, the reads, and
``blast bb ref --attach``. Feature level: black-box over HTTP and the CLI entry point.

Table rows that share a kind of input loop inside one test over one server, so the table costs one
server start, not one per row."""
import base64
import json
import urllib.error
import urllib.request

import pytest

from blast import embeddings
from blast.cli import main
from blast.setup.projects import Project, init_project

pytestmark = [pytest.mark.feature, pytest.mark.usefixtures("reuse_coding_fleet")]


DECLARE = {
    "id": "t1#1",
    "task": "t1",
    "kind": "event", "action": "TASK_CREATED",
    "author": "human",
    "number": 1,
    "title": "Test Task",
    "timestamp": 1000.0,
}

PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\r\n\x00\x01 body\x00 end"  # NUL and CRLF inside
WORKSPACE_PNG = b"\x89PNG\r\n\x1a\nworkspace-image"
MAX_BYTES = 10 * 1024 * 1024
BOUNDARY = "blastTestBoundary7d1f"

ENV_KEYS = ("BLAST_TASK", "BLAST_AUTHOR", "BLAST_ITEM", "BLAST_TURN", "BLAST_RUN_ID", "BLAST_PROJECT",
            "BLAST_GATEWAY_SOCKET", "BLAST_GATEWAY_TOKEN")


def write_board(project, task, text):
    """Write a task's board.jsonl, making its directory (a claimed task)."""
    project.board_file(task).parent.mkdir(parents=True, exist_ok=True)
    project.board_file(task).write_text(text)


def refs_of(home, task="t1"):
    """The refs directory of task ``task`` in the project ``demo`` under blast home ``home``."""
    return home / "projects" / "demo" / "tasks" / task / "refs"


def tree(home):
    """Every file under blast home, with its bytes: equal trees mean nothing was written."""
    return {p.relative_to(home): p.read_bytes() for p in sorted(home.rglob("*")) if p.is_file()}


def multipart(parts):
    """parts: (name, filename or None, content type or None, bytes). Returns (body, content type)."""
    out = bytearray()
    for name, filename, ctype, data in parts:
        disposition = f'form-data; name="{name}"' + ("" if filename is None else f'; filename="{filename}"')
        out += f"--{BOUNDARY}\r\nContent-Disposition: {disposition}\r\n".encode()
        if ctype:
            out += f"Content-Type: {ctype}\r\n".encode()
        out += b"\r\n" + data + b"\r\n"
    out += f"--{BOUNDARY}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={BOUNDARY}"


def request(srv, method, path, body=None, ctype=None, headers=None):
    """(status, raw body, response headers) of one request; HTTP errors are answers, not raises."""
    hdrs = dict(headers or {})
    if ctype is not None:
        hdrs["Content-Type"] = ctype
    req = urllib.request.Request(srv.url + path, data=body, method=method, headers=hdrs)
    try:
        with embeddings._DIRECT.open(req, timeout=5) as r:
            return r.status, r.read(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def call(srv, method, path, body=None, ctype=None, headers=None):
    """Like test_dashboard's call: JSON answers are decoded, anything else stays bytes."""
    code, raw, resp = request(srv, method, path, body=body, ctype=ctype, headers=headers)
    if resp.get("Content-Type", "").startswith("application/json"):
        return code, json.loads(raw)
    return code, raw


def upload(srv, data=PNG, name="shot.png", ctype="image/png", description=None, task="t1", headers=None):
    parts = [("file", name, ctype, data)]
    if description is not None:
        parts.append(("description", None, None, description.encode()))
    body, mp = multipart(parts)
    return call(srv, "POST", f"/api/refs/{task}/upload?project=demo", body=body, ctype=mp, headers=headers)


@pytest.fixture
def blast_home(tmp_path):
    """Blast home with one project ``demo``: a task t1 with a note in its refs, and a workspace root
    holding a png."""
    root = tmp_path / "repo"
    root.mkdir()
    (root / "shot.png").write_bytes(WORKSPACE_PNG)
    p = init_project(tmp_path, "demo", roots=[str(root)])
    refs_of(tmp_path).mkdir(parents=True)
    (refs_of(tmp_path) / "b_note.md").write_text("# note\nline two\n")
    write_board(p, "t1", json.dumps(DECLARE) + "\n")
    return tmp_path


@pytest.fixture
def srv(blast_home, start_server):
    return start_server(None, home=blast_home)


@pytest.fixture
def cli(blast_home, capsys, monkeypatch):
    """Run ``blast bb <argv>`` in process against blast_home, with no server running.
    ``env`` sets the variables for that one call only."""
    def run(*argv, env=None):
        for name in ENV_KEYS:
            monkeypatch.delenv(name, raising=False)
        for name, value in (env or {}).items():
            monkeypatch.setenv(name, value)
        try:
            code = main(["--home", str(blast_home), "--project", "demo", "bb", *argv])
        except SystemExit as e:  # argparse refusals end here
            code = e.code if isinstance(e.code, int) else 2
        out = capsys.readouterr()
        return code, out.out, out.err
    return run


# ---------------------------------------------------------------- upload: success

def test_upload_stores_the_bytes_beside_a_meta_file(srv, blast_home):
    code, res = upload(srv, PNG, description="login screen")
    assert code == 200, res
    assert res["path"] == "refs/t1/shot.png" and res["filename"] == "shot.png"
    assert (res["mime_type"], res["original_name"], res["description"], res["size"]) == (
        "image/png", "shot.png", "login screen", len(PNG))
    assert (refs_of(blast_home) / "shot.png").read_bytes() == PNG  # NUL and CRLF survive
    meta = json.loads((refs_of(blast_home) / "shot.png.meta.json").read_text())
    assert (meta["mime_type"], meta["original_name"], meta["description"]) == (
        "image/png", "shot.png", "login screen")


def test_a_second_upload_under_the_same_name_is_kept_apart(srv, blast_home):
    assert upload(srv, PNG, description="first")[0] == 200
    code, res = upload(srv, b"second", description="again")
    assert code == 200, res
    assert (res["path"], res["filename"], res["original_name"]) == ("refs/t1/shot-2.png", "shot-2.png", "shot.png")
    assert (refs_of(blast_home) / "shot.png").read_bytes() == PNG  # the first file is untouched
    assert (refs_of(blast_home) / "shot-2.png").read_bytes() == b"second"


def test_upload_without_origin_or_from_the_same_origin_is_allowed(srv, blast_home):
    for name, headers in [("bare.png", {}), ("same.png", {"Origin": srv.url})]:
        code, res = upload(srv, PNG, name=name, headers=headers)
        assert code == 200, (name, res)
        assert (refs_of(blast_home) / name).read_bytes() == PNG, name


# ---------------------------------------------------------------- upload: refusals

# (id, task, make() -> (body, content type), extra headers, expected status)
REFUSALS = [
    ("unknown-task", "t9", lambda: multipart([("file", "shot.png", "image/png", PNG)]), {}, 404),
    ("not-multipart", "t1", lambda: (b"plain bytes", "application/octet-stream"), {}, 415),
    ("json-body", "t1", lambda: (b'{"file": 1}', "application/json"), {}, 415),
    ("no-file-field", "t1", lambda: multipart([("description", None, None, b"text")]), {}, 400),
    ("traversal-name", "t1", lambda: multipart([("file", "../x.png", "image/png", PNG)]), {}, 400),
    ("dotenv-name", "t1", lambda: multipart([("file", ".env", "text/plain", b"S=1")]), {}, 400),
    ("meta-name", "t1", lambda: multipart([("file", "x.meta.json", "application/json", b"{}")]), {}, 400),
    ("over-10-mib", "t1", lambda: multipart([("file", "big.png", "image/png", b"x" * (MAX_BYTES + 1))]), {}, 413),
    ("cross-origin-http", "t1", lambda: multipart([("file", "shot.png", "image/png", PNG)]),
     {"Origin": "http://evil.example"}, 403),
    ("cross-origin-https", "t1", lambda: multipart([("file", "shot.png", "image/png", PNG)]),
     {"Origin": "https://evil.example"}, 403),
    ("cross-port", "t1", lambda: multipart([("file", "shot.png", "image/png", PNG)]),
     {"Origin": "http://127.0.0.1:1"}, 403),
]


def test_a_refused_upload_writes_nothing(srv, blast_home):
    for case, task, make, headers, code in REFUSALS:
        before = tree(blast_home)
        body, ctype = make()
        got, res = call(srv, "POST", f"/api/refs/{task}/upload?project=demo",
                        body=body, ctype=ctype, headers=headers)
        assert got == code, (case, got, res)
        assert tree(blast_home) == before, case


# ---------------------------------------------------------------- reads

def test_state_lists_images_and_binaries_with_their_meta(srv, blast_home):
    assert upload(srv, PNG, description="login screen")[0] == 200
    assert upload(srv, b"\x00\x01dump", name="data.bin", ctype="application/octet-stream",
                  description="crash dump")[0] == 200
    (refs_of(blast_home) / "sub").mkdir()  # a directory is not a file entry
    _, state = call(srv, "GET", "/api/state")
    files = state["files"]
    assert files["refs/t1/shot.png"]["kind"] == "image"
    assert (files["refs/t1/shot.png"]["mime_type"], files["refs/t1/shot.png"]["size"],
            files["refs/t1/shot.png"]["description"]) == ("image/png", len(PNG), "login screen")
    assert files["refs/t1/data.bin"]["kind"] == "binary"
    assert (files["refs/t1/data.bin"]["mime_type"], files["refs/t1/data.bin"]["size"],
            files["refs/t1/data.bin"]["description"]) == ("application/octet-stream", 8, "crash dump")
    assert "refs/t1/shot.png.meta.json" not in files and "refs/t1/sub" not in files
    assert files["refs/t1/b_note.md"] == {"path": "refs/t1/b_note.md", "filename": "t1/b_note.md",
                                          "lines": 2, "lang": "markdown", "lazy": True}


IMAGE_TYPES = [
    ("shot.png", "image/png", PNG),
    ("photo.jpg", "image/jpeg", b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01"),
    ("pic.webp", "image/webp", b"RIFF\x0c\x00\x00\x00WEBPVP8 \x00"),
    ("anim.gif", "image/gif", b"GIF89a\x01\x00\x01\x00\x00\x00\x00"),
    ("icon.svg", "image/svg+xml", b'<svg xmlns="http://www.w3.org/2000/svg"><script>x()</script></svg>'),
]


def test_file_serves_each_image_type_as_its_own_bytes(srv, blast_home):
    for name, _, data in IMAGE_TYPES:
        (refs_of(blast_home) / name).write_bytes(data)
    for name, mime, data in IMAGE_TYPES:
        code, body, headers = request(srv, "GET", f"/api/file?project=demo&path=refs/t1/{name}")
        assert code == 200, name
        assert body == data, name
        assert headers["Content-Type"].split(";")[0].strip() == mime, name
        assert headers["X-Content-Type-Options"] == "nosniff", name
        if name.endswith(".svg"):
            assert "sandbox" in headers["Content-Security-Policy"], name


def test_a_binary_ref_downloads_as_an_attachment(srv, blast_home):
    (refs_of(blast_home) / "data.bin").write_bytes(b"\x00\x01\x02")
    code, body, headers = request(srv, "GET", "/api/file?project=demo&path=refs/t1/data.bin")
    assert code == 200 and body == b"\x00\x01\x02"
    assert headers["Content-Type"].split(";")[0].strip() == "application/octet-stream"
    assert headers["Content-Disposition"].startswith("attachment")


def test_a_workspace_root_png_is_served_as_an_image(srv):
    code, body, headers = request(srv, "GET", "/api/file?project=demo&path=shot.png")
    assert code == 200 and body == WORKSPACE_PNG
    assert headers["Content-Type"].split(";")[0].strip() == "image/png"


# ---------------------------------------------------------------- CLI: bb ref --attach

def test_attach_copies_the_file_and_writes_its_meta_with_no_server(cli, blast_home, tmp_path):
    src = tmp_path / "in" / "shot.png"
    src.parent.mkdir()
    src.write_bytes(PNG)
    code, out, err = cli("ref", "--attach", str(src), "--description", "login screen", "--task", "t1")
    assert code == 0, err
    assert "refs/t1/shot.png" in out
    assert (refs_of(blast_home) / "shot.png").read_bytes() == PNG
    meta = json.loads((refs_of(blast_home) / "shot.png.meta.json").read_text())
    assert (meta["mime_type"], meta["original_name"], meta["description"]) == (
        "image/png", "shot.png", "login screen")


def test_attach_takes_the_task_from_blast_task_or_the_only_open_task(cli, blast_home, tmp_path):
    rows = [("env", {"BLAST_TASK": "t1"}), ("only-open", {})]
    for tag, env in rows:
        src = tmp_path / f"{tag}.png"
        src.write_bytes(PNG)
        code, out, err = cli("ref", "--attach", str(src), env=env)
        assert code == 0, (tag, err)
        assert f"refs/t1/{tag}.png" in out, tag
        assert (refs_of(blast_home) / f"{tag}.png").read_bytes() == PNG, tag


def test_attach_refusals_exit_nonzero_and_write_nothing(cli, blast_home, tmp_path):
    src = tmp_path / "shot.png"
    src.write_bytes(PNG)
    missing = tmp_path / "nope.png"
    rows = [
        ("missing-source", ["ref", "--attach", str(missing), "--task", "t1"]),
        ("ref-and-attach", ["refs/t1/b_note.md", "--attach", str(src), "--task", "t1"]),
    ]
    for tag, argv in rows:
        before = tree(blast_home)
        code, out, err = cli(*argv)
        assert code != 0, tag
        assert tree(blast_home) == before, tag
    code, out, err = cli("ref", "--attach", str(missing), "--task", "t1")
    assert "nope.png" in err  # the refusal names the missing source


def test_refs_lists_an_attachment_with_its_description_and_no_meta_or_bytes(cli, tmp_path):
    png = tmp_path / "shot.png"
    png.write_bytes(PNG)
    blob = tmp_path / "data.bin"
    blob.write_bytes(b"\x00\xff\xfe binary\x00")
    assert cli("ref", "--attach", str(png), "--description", "login screen", "--task", "t1")[0] == 0
    assert cli("ref", "--attach", str(blob), "--task", "t1")[0] == 0
    code, out, err = cli("refs", "t1")
    assert code == 0, err
    assert "shot.png" in out and "login screen" in out
    assert "meta.json" not in out
    assert "\x00" not in out and all(ch.isprintable() or ch == "\n" for ch in out)


def test_ref_of_an_attachment_gives_its_meta_and_disk_path_not_its_bytes(cli, blast_home, tmp_path):
    marked = b"IMGMARK\x00" + PNG
    src = tmp_path / "shot.png"
    src.write_bytes(marked)
    assert cli("ref", "--attach", str(src), "--description", "login screen", "--task", "t1")[0] == 0
    code, out, err = cli("ref", "refs/t1/shot.png")
    assert code == 0, err
    assert "image/png" in out and "login screen" in out
    stored = refs_of(blast_home) / "shot.png"
    assert str(stored) in out or str(stored.resolve()) in out
    assert "IMGMARK" not in out and "\x00" not in out
    assert base64.b64encode(marked).decode() not in out and marked.hex() not in out
