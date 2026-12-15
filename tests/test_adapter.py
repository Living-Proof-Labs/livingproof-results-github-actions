# SPDX-License-Identifier: Apache-2.0
import json
import zipfile
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest
from livingproof_results import (
    MAX_PAGE_LIMIT,
    StoreUnavailableError,
    list_runs,
)
from livingproof_results.cli import results as results_cli

from conftest import (
    FIXTURE_RUN_ID,
    FIXTURE_STORE,
    ROOT,
    make_run,
    snapshot,
    zip_tree,
)
from livingproof_results_github_actions import adapter

ID_A = "0193a8f0-0000-7000-8000-00000000000a"
ID_B = "0193a8f0-0000-7000-8000-00000000000b"


def test_parse_owner_repo():
    assert adapter.parse_owner_repo("Living-Proof-Labs/demo") == ("Living-Proof-Labs", "demo")
    with pytest.raises(ValueError, match="Invalid repository"):
        adapter.parse_owner_repo("invalid")


def test_parse_run_ref():
    assert adapter.parse_run_ref("Living-Proof-Labs/demo#123") == (
        "Living-Proof-Labs",
        "demo",
        "123",
    )
    assert adapter.parse_run_ref("Living-Proof-Labs/demo/artifacts/456") == (
        "Living-Proof-Labs",
        "demo",
        "456",
    )


@pytest.mark.parametrize("bad_ref", ["", "demo#1", "owner/repo", "owner/repo#0"])
def test_rejects_invalid_run_ref(bad_ref):
    with pytest.raises(ValueError, match="Invalid RUN_REF"):
        adapter.parse_run_ref(bad_ref)


def test_adapter_uses_only_the_public_results_api():
    """No private ``livingproof_results.store`` names: only names the package exports."""
    import ast

    import livingproof_results

    exported = set(livingproof_results.__all__)
    for source in sorted((ROOT / "src").rglob("*.py")):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module:
                assert not node.module.startswith("livingproof_results."), (source, node.module)
                if node.module == "livingproof_results":
                    private = {a.name for a in node.names} - exported
                    assert not private, (source, private)
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("livingproof_results."), (source, alias.name)
            if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                assert node.value.id != "store", (source, node.lineno)


def test_stage_then_load_roundtrips_golden_run_byte_for_byte_and_verifies(tmp_path):
    stage_dir = tmp_path / "stage"
    adapter.stage_results(FIXTURE_STORE, stage_dir)
    assert snapshot(stage_dir) == snapshot(FIXTURE_STORE)

    out_dir = tmp_path / "out"
    result = adapter.load_artifact(
        "Living-Proof-Labs/demo#99",
        out_dir,
        "token-123",
        fetcher=lambda _o, _r, _a, _t: zip_tree(stage_dir),
    )
    assert result["runs"] == [FIXTURE_RUN_ID]
    assert result["index"] == str(out_dir / "index.json")
    assert result["manifests"] == {
        FIXTURE_RUN_ID: str(out_dir / "runs" / FIXTURE_RUN_ID / "run.json")
    }
    assert snapshot(out_dir) == snapshot(FIXTURE_STORE)

    from click.testing import CliRunner

    verified = CliRunner().invoke(results_cli, ["verify", str(out_dir / "runs" / FIXTURE_RUN_ID)])
    assert verified.exit_code == 0, verified.output
    assert verified.output.strip() == FIXTURE_RUN_ID


def test_stage_lists_every_page_of_runs(tmp_path):
    source = tmp_path / "source"
    from livingproof_results import save_run

    ids = set()
    for n in range(MAX_PAGE_LIMIT + 5):
        ids.add(make_run(tmp_path / f"run-{n}", f"payload-{n}".encode()))
        save_run(source, tmp_path / f"run-{n}")
    assert len(list_runs(source, limit=MAX_PAGE_LIMIT)) == MAX_PAGE_LIMIT

    adapter.stage_results(source, tmp_path / "stage")
    staged = {path.name for path in (tmp_path / "stage" / "runs").iterdir()}
    assert staged == ids


def test_stage_single_run_id_and_unknown_id(tmp_path):
    source = tmp_path / "source"
    from livingproof_results import save_run

    first = make_run(tmp_path / "a", b"a")
    second = make_run(tmp_path / "b", b"b")
    save_run(source, tmp_path / "a")
    save_run(source, tmp_path / "b")

    adapter.stage_results(source, tmp_path / "stage", run_id=second)
    assert [p.name for p in (tmp_path / "stage" / "runs").iterdir()] == [second]
    assert first != second
    with pytest.raises(FileNotFoundError):
        adapter.stage_results(
            source, tmp_path / "stage2", run_id="0193a8f0-0000-7000-8000-0000000000ff"
        )
    assert not (tmp_path / "stage2").exists()


def test_stage_refuses_a_corrupt_source_run_and_leaves_stage_untouched(tmp_path):
    source = tmp_path / "source"
    from livingproof_results import RunVerificationError, save_run

    make_run(tmp_path / "good", b"good", run_id=ID_A)
    make_run(tmp_path / "bad", b"bad", run_id=ID_B)
    save_run(source, tmp_path / "good")
    save_run(source, tmp_path / "bad")
    (source / "runs" / ID_B / "media" / "evidence.bin").write_bytes(b"tampered")

    stage_dir = tmp_path / "stage"
    with pytest.raises(RunVerificationError, match="sha256 mismatch"):
        adapter.stage_results(source, stage_dir)
    assert snapshot(stage_dir) == {}


def _store_with_a_and_b(tmp_path: Path, b_payload: bytes) -> Path:
    from livingproof_results import save_run

    store_dir = tmp_path / f"store-{b_payload.decode()}"
    make_run(tmp_path / f"a-{b_payload.decode()}", b"a", run_id=ID_A)
    make_run(tmp_path / f"b-{b_payload.decode()}", b_payload, run_id=ID_B)
    save_run(store_dir, tmp_path / f"a-{b_payload.decode()}")
    save_run(store_dir, tmp_path / f"b-{b_payload.decode()}")
    return store_dir


def _destination_holding_a_different_b(tmp_path: Path) -> Path:
    from livingproof_results import save_run

    destination = tmp_path / "destination"
    make_run(tmp_path / "other-b", b"a different run with the same id", run_id=ID_B)
    save_run(destination, tmp_path / "other-b")
    return destination


def test_stage_refuses_an_id_collision_before_saving_any_run(tmp_path):
    source = _store_with_a_and_b(tmp_path, b"b")
    destination = _destination_holding_a_different_b(tmp_path)
    before = snapshot(destination)

    with pytest.raises(FileExistsError, match="different run"):
        adapter.stage_results(source, destination)
    assert snapshot(destination) == before


def test_load_refuses_an_id_collision_before_saving_any_run(tmp_path):
    source = _store_with_a_and_b(tmp_path, b"b")
    archive = zip_tree(source)
    destination = _destination_holding_a_different_b(tmp_path)
    before = snapshot(destination)

    with pytest.raises(FileExistsError, match="different run"):
        adapter.materialize_results_zip(archive, destination)
    assert snapshot(destination) == before


def test_a_batch_holding_the_same_id_twice_saves_nothing(tmp_path):
    make_run(tmp_path / "first" / ID_B, b"one", run_id=ID_B)
    make_run(tmp_path / "second" / ID_B, b"two", run_id=ID_B)
    make_run(tmp_path / "zero" / ID_A, b"a", run_id=ID_A)
    folders = [tmp_path / "zero" / ID_A, tmp_path / "first" / ID_B, tmp_path / "second" / ID_B]

    destination = tmp_path / "destination"
    with pytest.raises(ValueError, match="more than once"):
        adapter._save_all_or_none(destination, folders)
    assert not destination.exists()


def test_stage_rebuilds_a_stale_index_instead_of_skipping_runs(tmp_path):
    source = _store_with_a_and_b(tmp_path, b"b")
    index = source / "index.json"
    stale = json.loads(index.read_text(encoding="utf-8"))
    stale["runs"] = [entry for entry in stale["runs"] if entry["id"] == ID_A]
    index.write_text(json.dumps(stale), encoding="utf-8")

    adapter.stage_results(source, tmp_path / "stage")
    assert sorted(p.name for p in (tmp_path / "stage" / "runs").iterdir()) == [ID_A, ID_B]


def _tree_state(root: Path) -> dict[str, tuple]:
    """Every path under ``root`` (and ``root`` itself) with its bytes, mode and mtime."""
    state = {}
    for path in [root, *sorted(root.rglob("*"))]:
        info = path.lstat()
        content = path.read_bytes() if path.is_file() else None
        state[path.relative_to(root).as_posix()] = (content, info.st_mode, info.st_mtime_ns)
    return state


def _read_only(root: Path) -> None:
    for path in [root, *root.rglob("*")]:
        path.chmod(0o555 if path.is_dir() else 0o444)


def _writable(root: Path) -> None:
    for path in [root, *root.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)


def test_stage_never_writes_to_a_read_only_source_with_a_stale_index(tmp_path):
    source = _store_with_a_and_b(tmp_path, b"b")
    index = source / "index.json"
    stale = json.loads(index.read_text(encoding="utf-8"))
    stale["runs"] = [entry for entry in stale["runs"] if entry["id"] == ID_A]
    index.write_text(json.dumps(stale), encoding="utf-8")
    _read_only(source)
    before = _tree_state(source)
    try:
        adapter.stage_results(source, tmp_path / "stage")
        after = _tree_state(source)
    finally:
        _writable(source)
    assert after == before
    assert sorted(p.name for p in (tmp_path / "stage" / "runs").iterdir()) == [ID_A, ID_B]


def test_a_refused_1x_stage_leaves_the_source_untouched(tmp_path):
    source = tmp_path / "source-1x"
    (source / "runs" / ID_A).mkdir(parents=True)
    (source / "runs" / ID_A / "run.json").write_text(
        json.dumps({"id": ID_A, "outcome": "PASS"}), encoding="utf-8"
    )
    (source / "index.json").write_text(json.dumps({"runs": [{"id": ID_A}]}), encoding="utf-8")
    before = _tree_state(source)

    stage_dir = tmp_path / "stage"
    with pytest.raises(ValueError, match="failed verification"):
        adapter.stage_results(source, stage_dir)
    assert _tree_state(source) == before
    assert not stage_dir.exists()


def test_stage_ignores_files_and_dot_folders_in_runs(tmp_path):
    source = _store_with_a_and_b(tmp_path, b"b")
    (source / "runs" / ".incoming-leftover").mkdir()
    (source / "runs" / "notes.txt").write_text("not a run", encoding="utf-8")

    adapter.stage_results(source, tmp_path / "stage")
    assert sorted(p.name for p in (tmp_path / "stage" / "runs").iterdir()) == [ID_A, ID_B]


def test_refuses_a_duplicate_archive_entry(tmp_path, fixture_archive):
    import warnings

    buf = BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        with zipfile.ZipFile(buf, "w") as archive:
            for name, content in _fixture_entries(fixture_archive).items():
                archive.writestr(name, content)
            archive.writestr(f"runs/{FIXTURE_RUN_ID}/media/sample.txt", b"second copy")
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="Duplicate archive entry"):
        adapter.materialize_results_zip(buf.getvalue(), out)
    assert not out.exists()


def _fixture_entries(archive_bytes: bytes) -> dict[str, bytes]:
    with zipfile.ZipFile(BytesIO(archive_bytes)) as archive:
        return {info.filename: archive.read(info) for info in archive.infolist()}


def _zip(entries: dict[str, bytes]) -> bytes:
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, content in entries.items():
            archive.writestr(name, content)
    return buf.getvalue()


def _tampered(entries):
    return {**entries, f"runs/{FIXTURE_RUN_ID}/media/sample.txt": b"tampered"}


def _missing(entries):
    return {k: v for k, v in entries.items() if not k.endswith("sample.txt")}


def _unlisted(entries):
    return {**entries, f"runs/{FIXTURE_RUN_ID}/media/extra.txt": b"unlisted"}


def _run_json_edited(entries):
    key = f"runs/{FIXTURE_RUN_ID}/run.json"
    return {**entries, key: entries[key].replace(b"PASS", b"FAIL", 1) + b" "}


def _wrong_folder_name(entries):
    return {
        k.replace(FIXTURE_RUN_ID, "0193a8f0-0000-7000-8000-000000000002"): v
        for k, v in entries.items()
    }


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (_tampered, "sha256 mismatch"),
        (_missing, "missing file"),
        (_unlisted, "unlisted file"),
        (_wrong_folder_name, "holds run"),
    ],
)
def test_refuses_a_bad_archive_and_leaves_the_output_store_unchanged(
    tmp_path, fixture_archive, mutate, message
):
    from livingproof_results import save_run

    existing = tmp_path / "existing"
    other = make_run(tmp_path / "other", b"other")
    save_run(existing, tmp_path / "other")
    before = snapshot(existing)

    with pytest.raises(ValueError, match=message):
        adapter.materialize_results_zip(_zip(mutate(_fixture_entries(fixture_archive))), existing)
    assert snapshot(existing) == before
    assert other in {e["id"] for e in list_runs(existing)}

    fresh = tmp_path / "fresh"
    with pytest.raises(ValueError, match=message):
        adapter.materialize_results_zip(_zip(mutate(_fixture_entries(fixture_archive))), fresh)
    assert not fresh.exists()


@pytest.mark.parametrize(
    "bad_name",
    [
        f"runs/{FIXTURE_RUN_ID}/../../escape.txt",
        f"/runs/{FIXTURE_RUN_ID}/media/abs.txt",
        f"runs/{FIXTURE_RUN_ID}/media\\win.txt",
        f"runs/{FIXTURE_RUN_ID}//media/double.txt",
        "../escape.json",
    ],
)
def test_refuses_an_unsafe_archive_path_and_leaves_the_output_untouched(
    tmp_path, fixture_archive, bad_name
):
    entries = {**_fixture_entries(fixture_archive), bad_name: b"x"}
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="Unsafe archive entry path"):
        adapter.materialize_results_zip(_zip(entries), out)
    assert not out.exists()
    assert not (tmp_path / "escape.txt").exists()


def test_refuses_a_symlink_entry(tmp_path, fixture_archive):
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, content in _fixture_entries(fixture_archive).items():
            archive.writestr(name, content)
        link = zipfile.ZipInfo(f"runs/{FIXTURE_RUN_ID}/media/link.txt")
        link.create_system = 3
        link.external_attr = 0o120777 << 16
        archive.writestr(link, "/etc/passwd")
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="Unsafe archive entry path"):
        adapter.materialize_results_zip(buf.getvalue(), out)
    assert not out.exists()


def test_refuses_an_archive_with_no_runs(tmp_path):
    out = tmp_path / "out"
    with pytest.raises(ValueError, match="no runs"):
        adapter.materialize_results_zip(_zip({"index.json": b"{}"}), out)
    assert not out.exists()


def test_repeating_a_load_is_a_no_op(tmp_path, fixture_archive):
    out = tmp_path / "out"
    adapter.materialize_results_zip(fixture_archive, out)
    first = snapshot(out)
    adapter.materialize_results_zip(fixture_archive, out)
    assert snapshot(out) == first


def test_list_artifacts_pagination_and_filtering():
    def fake_fetch(_owner, _repo, _token):
        return {
            "artifacts": [
                {"id": 1, "name": "results-a", "expired": False, "size_in_bytes": 10},
                {"id": 2, "name": "other-b", "expired": False, "size_in_bytes": 20},
                {"id": 3, "name": "results-expired", "expired": True, "size_in_bytes": 30},
            ]
        }

    page = adapter.list_artifacts_page(
        "Living-Proof-Labs",
        "demo",
        "tok",
        name_prefix="results-",
        fetcher=fake_fetch,
    )
    assert page.total == 1
    assert page.items[0]["run_ref"] == "Living-Proof-Labs/demo#1"


class _HttpBody:
    def __init__(self, payload: bytes):
        self._payload = payload

    def read(self) -> bytes:
        return self._payload

    def __enter__(self):
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


_ARTIFACT_ID = "16173030083"
_ZIP_URL = (
    "https://api.github.com/repos/Living-Proof-Labs/livingproof/actions/artifacts/"
    f"{_ARTIFACT_ID}/zip"
)


def _scripted_http(monkeypatch, statuses: list[int], body: bytes = b"zip-ok") -> list[str]:
    """Install a fake opener that returns each status, then ``body`` for 200."""
    calls: list[str] = []
    pending = list(statuses)

    def fake_open(request, timeout=60):
        calls.append(request.full_url)
        if not pending:
            raise AssertionError(f"unexpected extra GET {request.full_url}")
        code = pending.pop(0)
        if code == 200:
            return _HttpBody(body)
        raise HTTPError(request.full_url, code, "status", {}, None)

    monkeypatch.setattr(adapter, "_open_request", fake_open)
    return calls


def _download(sleeper):
    return adapter.download_artifact_zip(
        "Living-Proof-Labs",
        "livingproof",
        _ARTIFACT_ID,
        "secret-tok",
        sleeper=sleeper,
    )


def test_artifact_download_retries_404_then_200(monkeypatch):
    calls = _scripted_http(monkeypatch, [404, 200])
    sleeps: list[float] = []
    assert _download(sleeps.append) == b"zip-ok"
    assert calls == [_ZIP_URL, _ZIP_URL]
    assert sleeps == [2]


def test_artifact_download_retries_503_then_200(monkeypatch):
    calls = _scripted_http(monkeypatch, [503, 200])
    sleeps: list[float] = []
    assert _download(sleeps.append) == b"zip-ok"
    assert calls == [_ZIP_URL, _ZIP_URL]
    assert sleeps == [2]


def test_artifact_download_retries_429_then_200(monkeypatch):
    calls = _scripted_http(monkeypatch, [429, 200])
    sleeps: list[float] = []
    assert _download(sleeps.append) == b"zip-ok"
    assert calls == [_ZIP_URL, _ZIP_URL]
    assert sleeps == [2]


def test_artifact_download_retries_a_connection_error_then_200(monkeypatch):
    calls: list[str] = []
    steps = ["drop", "ok"]

    def fake_open(request, timeout=60):
        calls.append(request.full_url)
        if steps.pop(0) == "drop":
            raise URLError("connection reset")
        return _HttpBody(b"zip-ok")

    monkeypatch.setattr(adapter, "_open_request", fake_open)
    sleeps: list[float] = []
    assert _download(sleeps.append) == b"zip-ok"
    assert calls == [_ZIP_URL, _ZIP_URL]
    assert sleeps == [2]


def test_persistent_404_stops_after_six_attempts(monkeypatch):
    calls: list[str] = []

    def always_404(request, timeout=60):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(adapter, "_open_request", always_404)
    sleeps: list[float] = []
    with pytest.raises(FileNotFoundError):
        _download(sleeps.append)
    assert len(calls) == 6
    assert sleeps == [2, 4, 8, 16, 30]


def test_persistent_404_names_the_artifact_and_attempt_count(monkeypatch):
    def always_404(request, timeout=60):
        raise HTTPError(request.full_url, 404, "Not Found", {}, None)

    monkeypatch.setattr(adapter, "_open_request", always_404)
    with pytest.raises(FileNotFoundError, match=r"after 6 attempts") as caught:
        _download(lambda _seconds: None)
    message = str(caught.value)
    assert f"artifact {_ARTIFACT_ID}" in message
    assert _ZIP_URL in message
    assert "secret-tok" not in message


def test_http_403_fails_on_the_first_attempt_without_sleep(monkeypatch):
    calls: list[str] = []

    def always_403(request, timeout=60):
        calls.append(request.full_url)
        raise HTTPError(request.full_url, 403, "Forbidden", {}, None)

    monkeypatch.setattr(adapter, "_open_request", always_403)
    sleeps: list[float] = []
    with pytest.raises(RuntimeError, match=r"GitHub Actions API request failed with HTTP 403\."):
        _download(sleeps.append)
    assert sleeps == []
    assert calls == [_ZIP_URL]


def test_each_artifact_download_attempt_is_logged(monkeypatch, capsys):
    _scripted_http(monkeypatch, [404, 200])
    _download(lambda _seconds: None)
    err = capsys.readouterr().err
    assert err.splitlines() == [
        f"GitHub artifact {_ARTIFACT_ID} download attempt 1/6: HTTP 404; retrying in 2s",
        f"GitHub artifact {_ARTIFACT_ID} download attempt 2/6: HTTP 200",
    ]
    assert "secret-tok" not in err


def test_json_get_does_not_retry_a_404(monkeypatch):
    calls = _scripted_http(monkeypatch, [404])
    sleeps: list[float] = []
    monkeypatch.setattr(adapter, "_sleep", sleeps.append)
    with pytest.raises(FileNotFoundError, match=r"GitHub Actions resource not found"):
        adapter._github_get(_ZIP_URL, "secret-tok", accept="application/vnd.github+json")
    assert calls == [_ZIP_URL]
    assert sleeps == []


def test_github_get_maps_transient_errors_to_store_unavailable(monkeypatch):
    monkeypatch.setattr(adapter, "_sleep", lambda _seconds: None)

    def fake_open_503(_req, timeout=60):
        raise HTTPError("https://api.github.com/x", 503, "Service Unavailable", {}, None)

    monkeypatch.setattr(adapter, "_open_request", fake_open_503)
    with pytest.raises(StoreUnavailableError, match="retry later"):
        adapter.download_artifact_zip("o", "r", "1", "secret-tok")

    def fake_open_404(_req, timeout=60):
        raise HTTPError("https://api.github.com/x", 404, "Not Found", {}, None)

    monkeypatch.setattr(adapter, "_open_request", fake_open_404)
    with pytest.raises(FileNotFoundError):
        adapter.download_artifact_zip("o", "r", "1", "secret-tok")

    def fake_open_net(_req, timeout=60):
        raise URLError("connection reset")

    monkeypatch.setattr(adapter, "_open_request", fake_open_net)
    with pytest.raises(StoreUnavailableError, match="unavailable"):
        adapter.download_artifact_zip("o", "r", "1", "secret-tok")


def test_cross_origin_redirect_strips_authorization_header():
    from urllib.request import Request

    handler = adapter._StripAuthOnCrossOriginRedirect()
    req = Request(
        "https://api.github.com/repos/o/r/actions/artifacts/1/zip",
        headers={"Authorization": "Bearer secret-tok"},
    )
    redirected = handler.redirect_request(
        req,
        None,
        302,
        "Found",
        {},
        "https://pipelines.actions.githubusercontent.com/dl?sig=abc",
    )
    assert redirected is not None
    assert "Authorization" not in redirected.headers


def test_list_and_load_workflow_artifacts(tmp_path, fixture_archive):
    zip_bytes = fixture_archive

    def fake_json_fetch(url, _token):
        if "/actions/workflows?" in url:
            return {
                "workflows": [
                    {"id": 101, "name": "Verify", "path": ".github/workflows/verify.yml"},
                ]
            }
        if "/actions/workflows/101/runs?" in url:
            return {
                "workflow_runs": [
                    {"id": 2002, "run_number": 12, "head_branch": "main", "head_sha": "abc"},
                    {"id": 2001, "run_number": 11, "head_branch": "main", "head_sha": "def"},
                ]
            }
        if "/actions/runs/2002/artifacts?" in url:
            return {
                "artifacts": [
                    {"id": 502, "name": "fixture-results-2002-1", "expired": False},
                    {"id": 500, "name": "junit-report", "expired": False},
                ]
            }
        if "/actions/runs/2001/artifacts?" in url:
            return {
                "artifacts": [
                    {"id": 501, "name": "fixture-results-2001-1", "expired": False},
                ]
            }
        raise AssertionError(f"Unexpected URL: {url}")

    page = adapter.list_workflow_artifacts_page(
        "Living-Proof-Labs",
        "demo",
        "Verify",
        "tok",
        name_prefix="fixture-results-",
        json_fetcher=fake_json_fetch,
    )
    assert page.total == 2
    assert [item["run_ref"] for item in page.items] == [
        "Living-Proof-Labs/demo#502",
        "Living-Proof-Labs/demo#501",
    ]
    assert page.items[0]["workflow_run_id"] == 2002

    out_dir = tmp_path / "wf-out"
    loaded = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        out_dir,
        "tok",
        name_prefix="fixture-results-",
        json_fetcher=fake_json_fetch,
        zip_fetcher=lambda o, r, aid, _t: (
            zip_bytes if (o, r, aid) == ("Living-Proof-Labs", "demo", "502") else b""
        ),
    )
    assert loaded["runs"] == [FIXTURE_RUN_ID]
    assert loaded["index"] == str(out_dir / "index.json")


def test_a_bad_run_later_in_the_archive_stops_the_earlier_runs_being_saved(tmp_path):
    first = make_run(tmp_path / "a", b"a", run_id="0193a8f0-0000-7000-8000-00000000000a")
    second = make_run(tmp_path / "b", b"b", run_id="0193a8f0-0000-7000-8000-00000000000b")
    (tmp_path / "b" / "media" / "evidence.bin").write_bytes(b"tampered")
    entries = {
        f"runs/{run_id}/{path.relative_to(tmp_path / folder).as_posix()}": path.read_bytes()
        for run_id, folder in ((first, "a"), (second, "b"))
        for path in (tmp_path / folder).rglob("*")
        if path.is_file()
    }
    assert len(entries) == 4

    out = tmp_path / "out"
    with pytest.raises(ValueError, match="sha256 mismatch"):
        adapter.materialize_results_zip(_zip(entries), out)
    assert not out.exists()


# --- Initial Results archive name: livingproof-results-<run uuid>-r1 (issue #36) ---

FIXTURE_ARCHIVE_NAME = f"livingproof-results-{FIXTURE_RUN_ID}-r1"


def test_initial_artifact_name_is_the_staged_run_uuid_and_r1(tmp_path, monkeypatch):
    # A workflow or job identifier in the environment must never reach the name.
    monkeypatch.setenv("GITHUB_RUN_ID", "9999")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "3")
    staged = adapter.stage_results(FIXTURE_STORE, tmp_path / "stage")
    name = adapter.initial_artifact_name(staged)
    assert name == FIXTURE_ARCHIVE_NAME
    assert "9999" not in name
    # Names are simple: no trial or case name (the fixture's trial is "hallway-walk").
    assert "hallway" not in name


def test_initial_artifact_name_needs_exactly_one_staged_run(tmp_path):
    with pytest.raises(FileNotFoundError, match="No staged run"):
        adapter.initial_artifact_name(tmp_path / "empty")

    from livingproof_results import save_run

    stage = tmp_path / "stage"
    for run_id, label in ((ID_A, "a"), (ID_B, "b")):
        make_run(tmp_path / label, label.encode(), run_id=run_id)
        save_run(stage, tmp_path / label)
    with pytest.raises(ValueError, match="2 runs.*--run-id.*--artifact-name"):
        adapter.initial_artifact_name(stage)


def test_initial_artifact_name_reads_the_validated_run_json(tmp_path):
    staged = adapter.stage_results(FIXTURE_STORE, tmp_path / "stage")
    run_json = staged / "runs" / FIXTURE_RUN_ID / "run.json"
    run_json.write_text("{not json", encoding="utf-8")
    with pytest.raises(ValueError, match="not valid JSON"):
        adapter.initial_artifact_name(staged)


def test_stage_for_upload_names_the_archive_unless_the_caller_overrides_it(tmp_path):
    staged, name = adapter.stage_for_upload(FIXTURE_STORE, tmp_path / "default")
    assert (staged, name) == (tmp_path / "default", FIXTURE_ARCHIVE_NAME)

    _, blank = adapter.stage_for_upload(FIXTURE_STORE, tmp_path / "blank", artifact_name="  ")
    assert blank == FIXTURE_ARCHIVE_NAME

    _, override = adapter.stage_for_upload(
        FIXTURE_STORE, tmp_path / "override", artifact_name="livingproof-results-77-1"
    )
    assert override == "livingproof-results-77-1"


def test_stage_for_upload_refuses_an_unnameable_batch_before_staging_anything(tmp_path):
    from livingproof_results import save_run

    source = tmp_path / "source"
    for run_id, label in ((ID_A, "a"), (ID_B, "b")):
        make_run(tmp_path / label, label.encode(), run_id=run_id)
        save_run(source, tmp_path / label)

    stage = tmp_path / "stage"
    with pytest.raises(ValueError, match="more than one run.*--run-id.*--artifact-name"):
        adapter.stage_for_upload(source, stage)
    assert not stage.exists()

    # One run selected, or a caller-supplied name, still stages.
    _, single = adapter.stage_for_upload(source, tmp_path / "one", run_id=ID_B)
    assert single == f"livingproof-results-{ID_B}-r1"
    _, named = adapter.stage_for_upload(source, tmp_path / "many", artifact_name="my-batch")
    assert named == "my-batch"
    assert {p.name for p in (tmp_path / "many" / "runs").iterdir()} == {ID_A, ID_B}


def _name_fixture_fetch(artifacts_by_run):
    def fetch(url, _token):
        if "/actions/workflows?" in url:
            return {
                "workflows": [{"id": 101, "name": "Verify", "path": ".github/workflows/verify.yml"}]
            }
        if "/actions/workflows/101/runs?" in url:
            return {"workflow_runs": [{"id": run_id} for run_id in artifacts_by_run]}
        for run_id, artifacts in artifacts_by_run.items():
            if f"/actions/runs/{run_id}/artifacts?" in url:
                return {"artifacts": artifacts}
        raise AssertionError(f"Unexpected URL: {url}")

    return fetch


def test_listing_handles_new_run_uuid_names_and_pre_existing_names_together(
    tmp_path, fixture_archive
):
    other = "0193a8f0-0000-7000-8000-0000000000aa"
    fetch = _name_fixture_fetch(
        {
            3: [
                {"id": 30, "name": FIXTURE_ARCHIVE_NAME},
                {"id": 31, "name": f"livingproof-results-{FIXTURE_RUN_ID}-r2"},
                {"id": 32, "name": f"livingproof-results-{other}-r1"},
                {"id": 33, "name": "livingproof-results-4242-1"},
            ],
            2: [{"id": 20, "name": "livingproof-results-4141-1"}],
            1: [{"id": 10, "name": "junit-report-abc"}],
        }
    )

    def names(prefix):
        page = adapter.list_workflow_artifacts_page(
            "o", "r", "verify.yml", "tok", name_prefix=prefix, json_fetcher=fetch
        )
        return [item["name"] for item in page.items]

    # The broad prefix still finds legacy names and every new name.
    assert names("livingproof-results-") == [
        FIXTURE_ARCHIVE_NAME,
        f"livingproof-results-{FIXTURE_RUN_ID}-r2",
        f"livingproof-results-{other}-r1",
        "livingproof-results-4242-1",
        "livingproof-results-4141-1",
    ]
    # The run-specific prefix finds only that run's archives.
    assert names(f"livingproof-results-{FIXTURE_RUN_ID}-r") == [
        FIXTURE_ARCHIVE_NAME,
        f"livingproof-results-{FIXTURE_RUN_ID}-r2",
    ]
    # An exact name finds exactly the initial snapshot.
    assert names(FIXTURE_ARCHIVE_NAME) == [FIXTURE_ARCHIVE_NAME]

    # Direct loads by artifact ID do not depend on the name, new or old.
    for artifact_id in ("30", "33"):
        out = tmp_path / f"direct-{artifact_id}"
        loaded = adapter.load_artifact(
            f"o/r#{artifact_id}", out, "tok", fetcher=lambda *_args: fixture_archive
        )
        assert loaded["runs"] == [FIXTURE_RUN_ID]
        assert snapshot(out) == snapshot(FIXTURE_STORE)

    # A prefix load picks the run's archive and materializes the unchanged folder.
    out = tmp_path / "by-prefix"
    loaded = adapter.load_workflow_artifact(
        "o",
        "r",
        "verify.yml",
        out,
        "tok",
        name_prefix=f"livingproof-results-{FIXTURE_RUN_ID}-r1",
        json_fetcher=fetch,
        zip_fetcher=lambda _o, _r, artifact_id, _t: fixture_archive if artifact_id == "30" else b"",
    )
    assert loaded["runs"] == [FIXTURE_RUN_ID]


_RESULTS_3_MANIFEST = {
    "format": "livingproof-run-result/2.0.0",
    "id": FIXTURE_RUN_ID,
    "trial": {"name": "hallway-walk"},
    "verdict": "PASS",
    "started_at": "2026-12-07T06:00:00Z",
    "provenance": {"robot": {"name": "fixture-bot"}},
    "evaluators": [
        {
            "id": "fixture-evaluator",
            "version": "1.0.0",
            "verdict": "PASS",
            "artifacts": ["media/sample.txt"],
        }
    ],
    "artifacts": [
        {
            "id": "media/sample.txt",
            "role": "file",
            "path": "media/sample.txt",
            "sha256": "ccf5e95f0fe5ea6d507f8ffa18c4b608653411cd4f045d12faa470988aff02b9",
            "media_type": "text/plain",
        }
    ],
}


def _copy_fixture_store(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    for path in sorted(FIXTURE_STORE.rglob("*")):
        if path.is_file():
            target = source / path.relative_to(FIXTURE_STORE)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
    return source


def test_stage_refuses_a_run_folder_that_results_3_accepted(tmp_path):
    """A results 3.x run folder (no titles, artifact ids, evaluator artifacts) is refused."""
    from livingproof_results import RunVerificationError

    source = _copy_fixture_store(tmp_path)
    run_json = source / "runs" / FIXTURE_RUN_ID / "run.json"
    run_json.write_text(json.dumps(_RESULTS_3_MANIFEST, indent=2), encoding="utf-8")
    before = snapshot(source)

    stage_dir = tmp_path / "stage"
    with pytest.raises(RunVerificationError) as excinfo:
        adapter.stage_results(source, stage_dir)
    assert any("artifacts/0" in problem for problem in excinfo.value.problems)
    assert any("evaluators/0" in problem for problem in excinfo.value.problems)
    assert snapshot(stage_dir) == {}
    assert snapshot(source) == before


def _drop(section: str, key: str):
    def edit(manifest: dict) -> None:
        del manifest[section][0][key]

    return edit


def _add(section: str, key: str, value):
    def edit(manifest: dict) -> None:
        manifest[section][0][key] = value

    return edit


@pytest.mark.parametrize(
    ("edit", "location"),
    [
        (_drop("artifacts", "title"), "artifacts/0"),
        (_drop("artifacts", "description"), "artifacts/0"),
        (_drop("artifacts", "size_bytes"), "artifacts/0"),
        (_drop("artifacts", "producer"), "artifacts/0"),
        (_add("artifacts", "id", "media/sample.txt"), "artifacts/0"),
        (_drop("evaluators", "title"), "evaluators/0"),
        (_add("evaluators", "artifacts", ["media/sample.txt"]), "evaluators/0"),
    ],
    ids=[
        "artifact-no-title",
        "artifact-no-description",
        "artifact-no-size",
        "artifact-no-producer",
        "artifact-id",
        "evaluator-no-title",
        "evaluator-artifacts",
    ],
)
def test_stage_refuses_a_run_folder_missing_one_self_describing_field(tmp_path, edit, location):
    from livingproof_results import RunVerificationError

    source = _copy_fixture_store(tmp_path)
    run_json = source / "runs" / FIXTURE_RUN_ID / "run.json"
    manifest = json.loads(run_json.read_text(encoding="utf-8"))
    edit(manifest)
    run_json.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    stage_dir = tmp_path / "stage"
    with pytest.raises(RunVerificationError) as excinfo:
        adapter.stage_results(source, stage_dir)
    assert [problem for problem in excinfo.value.problems if location in problem]
    assert snapshot(stage_dir) == {}


def test_later_revision_requires_an_explicit_name_before_staging(tmp_path):
    source = _copy_fixture_store(tmp_path)
    manifest_path = source / "runs" / FIXTURE_RUN_ID / "run.json"
    manifest = json.loads(manifest_path.read_bytes())
    manifest["revision"] = 2
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    stage_dir = tmp_path / "stage"
    with pytest.raises(ValueError, match="explicit artifact name"):
        adapter.stage_for_upload(source, stage_dir, run_id=FIXTURE_RUN_ID)
    assert not stage_dir.exists()
    explicit = f"livingproof-results-{FIXTURE_RUN_ID}-r2"
    assert adapter.stage_for_upload(source, stage_dir, artifact_name=explicit)[1] == explicit


def test_load_workflow_artifact_limit_two_distinct_runs(tmp_path, fixture_archive):
    second_run_id = "0194f0f0-0000-7000-8000-000000000002"
    second_source = _copy_fixture_store(tmp_path / "second")
    old_dir = second_source / "runs" / FIXTURE_RUN_ID
    new_dir = second_source / "runs" / second_run_id
    old_dir.rename(new_dir)
    manifest = json.loads((new_dir / "run.json").read_text(encoding="utf-8"))
    manifest["id"] = second_run_id
    (new_dir / "run.json").write_text(json.dumps(manifest), encoding="utf-8")
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for path in (second_source / "runs").rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(second_source).as_posix())
    second_archive = buf.getvalue()

    def fake_json_fetcher(url: str, token: str) -> dict:
        if "/actions/workflows/7/runs" in url:
            return {
                "workflow_runs": [
                    {"id": 10, "head_branch": "main", "head_sha": "abc"},
                    {"id": 9, "head_branch": "main", "head_sha": "def"},
                ]
            }
        if "/actions/workflows" in url:
            return {
                "workflows": [{"id": 7, "name": "Verify", "path": ".github/workflows/verify.yml"}]
            }
        if "/actions/runs/10/artifacts" in url:
            return {
                "artifacts": [
                    {
                        "id": 101,
                        "name": f"livingproof-results-{FIXTURE_RUN_ID}-r1",
                        "expired": False,
                        "created_at": "2026-01-02T00:00:00Z",
                    }
                ]
            }
        return {
            "artifacts": [
                {
                    "id": 102,
                    "name": "livingproof-results-0194f0f0-0000-7000-8000-000000000002-r1",
                    "expired": False,
                    "created_at": "2026-01-01T00:00:00Z",
                }
            ]
        }

    archives = {"101": fixture_archive, "102": second_archive}
    out = tmp_path / "out"
    loaded = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "livingproof-results-github-actions",
        "verify.yml",
        out,
        "tok",
        limit=2,
        json_fetcher=fake_json_fetcher,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    assert loaded["runs"] == [FIXTURE_RUN_ID, second_run_id]
    assert (out / "runs" / FIXTURE_RUN_ID / "run.json").is_file()
    assert (out / "runs" / second_run_id / "run.json").is_file()
    assert (out / "index.json").is_file()


def test_load_workflow_artifact_limit_two_failure_leaves_destination_unchanged(
    tmp_path, fixture_archive
):
    def fake_json_fetcher(url: str, token: str) -> dict:
        if "/actions/workflows/7/runs" in url:
            return {
                "workflow_runs": [
                    {"id": 10, "head_branch": "main", "head_sha": "abc"},
                    {"id": 9, "head_branch": "main", "head_sha": "def"},
                ]
            }
        if "/actions/workflows" in url:
            return {
                "workflows": [{"id": 7, "name": "Verify", "path": ".github/workflows/verify.yml"}]
            }
        if "/actions/runs/10/artifacts" in url:
            return {
                "artifacts": [
                    {
                        "id": 101,
                        "name": f"livingproof-results-{FIXTURE_RUN_ID}-r1",
                        "expired": False,
                        "created_at": "2026-01-02T00:00:00Z",
                    }
                ]
            }
        return {
            "artifacts": [
                {
                    "id": 102,
                    "name": "livingproof-results-0194f0f0-0000-7000-8000-000000000002-r1",
                    "expired": False,
                    "created_at": "2026-01-01T00:00:00Z",
                }
            ]
        }

    def failing_zip_fetcher(_o: str, _r: str, aid: str, _t: str) -> bytes:
        if aid == "101":
            return fixture_archive
        raise RuntimeError("second artifact unavailable")

    out = tmp_path / "out"
    with pytest.raises(RuntimeError, match="second artifact unavailable"):
        adapter.load_workflow_artifact(
            "Living-Proof-Labs",
            "livingproof-results-github-actions",
            "verify.yml",
            out,
            "tok",
            limit=2,
            json_fetcher=fake_json_fetcher,
            zip_fetcher=failing_zip_fetcher,
        )
    assert not out.exists()
