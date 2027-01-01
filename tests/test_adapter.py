# SPDX-License-Identifier: Apache-2.0
import json
import zipfile
from datetime import UTC, datetime
from io import BytesIO
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest
from livingproof_results import (
    MAX_PAGE_LIMIT,
    SnapshotConflictError,
    StoreUnavailableError,
    assert_conforms,
    list_runs,
    save_run,
)
from livingproof_results.cli import results as results_cli

from conftest import (
    FIXTURE_RUN_ID,
    FIXTURE_STORE,
    ROOT,
    assert_same_results,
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
    assert_same_results(stage_dir, FIXTURE_STORE)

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
    assert_same_results(out_dir, FIXTURE_STORE)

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


def test_list_artifacts_filters_prefix_and_expired():
    def fake_json(_url, _token):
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
        json_fetcher=fake_json,
    )
    assert page.total == 1
    assert page.items[0]["run_ref"] == "Living-Proof-Labs/demo#1"


def test_list_artifacts_finds_a_run_prefix_match_that_is_only_on_server_page_two():
    run_uuid = "0193a8f0-0000-7000-8000-000000000001"
    wanted = f"livingproof-results-{run_uuid}-r1"
    requested = []

    def fake_json(url, _token):
        requested.append(url)
        if url.endswith("&page=1"):
            return {
                "artifacts": [
                    {"id": n, "name": f"livingproof-results-{n}-1"} for n in range(1, 101)
                ]
            }
        assert url.endswith("&page=2"), url
        return {"artifacts": [{"id": 500, "name": wanted}]}

    page = adapter.list_artifacts_page(
        "o",
        "r",
        "tok",
        name_prefix=f"livingproof-results-{run_uuid}-r",
        json_fetcher=fake_json,
    )
    assert [item["name"] for item in page.items] == [wanted]
    assert page.total == 1
    assert len(requested) == 2


def test_list_artifacts_offset_and_limit_span_server_pages():
    def fake_json(url, _token):
        if url.endswith("&page=1"):
            return {"artifacts": [{"id": n, "name": f"a-{n}"} for n in range(1, 101)]}
        return {"artifacts": [{"id": n, "name": f"a-{n}"} for n in range(101, 106)]}

    page = adapter.list_artifacts_page("o", "r", "tok", limit=10, offset=98, json_fetcher=fake_json)
    assert [item["id"] for item in page.items] == list(range(99, 106))
    assert page.total == 105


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


def test_terminal_http_rate_context_is_numeric_and_redacted():
    exc = HTTPError(
        "https://api.github.com/x?token=never-log",
        403,
        "Forbidden",
        {
            "X-RateLimit-Remaining": "0",
            "X-RateLimit-Reset": "1234567890",
            "Retry-After": "private-text",
        },
        None,
    )
    with pytest.raises(RuntimeError) as err:
        adapter._raise_terminal_http(exc, exc.url)
    message = str(err.value)
    assert "HTTP 403" in message
    assert "X-RateLimit-Remaining=0" in message
    assert "X-RateLimit-Reset=1234567890" in message
    assert "private-text" not in message
    assert "never-log" not in message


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
        if url.endswith("/repos/Living-Proof-Labs/demo"):
            return {"default_branch": "main"}
        if "/actions/workflows?" in url:
            return {
                "workflows": [
                    {"id": 101, "name": "Verify", "path": ".github/workflows/verify.yml"},
                ]
            }
        if "/actions/workflows/101/runs?" in url:
            return {
                "workflow_runs": [
                    {
                        "id": 2002,
                        "run_number": 12,
                        "event": "push",
                        "head_branch": "main",
                        "head_sha": "abc",
                    },
                    {
                        "id": 2001,
                        "run_number": 11,
                        "event": "push",
                        "head_branch": "main",
                        "head_sha": "def",
                    },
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
    older_archive = _make_run_archive(tmp_path / "a501", "0193a8f0-0000-7000-8000-000000000000")
    loaded = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        out_dir,
        "tok",
        name_prefix="fixture-results-",
        json_fetcher=fake_json_fetch,
        zip_fetcher=lambda o, r, aid, _t: {
            ("Living-Proof-Labs", "demo", "502"): zip_bytes,
            ("Living-Proof-Labs", "demo", "501"): older_archive,
        }[(o, r, aid)],
    )
    assert loaded["runs"] == [FIXTURE_RUN_ID]
    assert loaded["index"] == str(out_dir / "index.json")
    assert (loaded["limit"], loaded["more_available"]) == (1, True)
    assert sorted(p.name for p in (out_dir / "runs").iterdir()) == [FIXTURE_RUN_ID]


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
        if url.endswith("/repos/o/r"):
            return {"default_branch": "main"}
        if "/actions/workflows?" in url:
            return {
                "workflows": [{"id": 101, "name": "Verify", "path": ".github/workflows/verify.yml"}]
            }
        if "/actions/workflows/101/runs?" in url:
            return {
                "workflow_runs": [
                    {"id": run_id, "event": "push", "head_branch": "main"}
                    for run_id in artifacts_by_run
                ]
            }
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
        assert_same_results(out, FIXTURE_STORE)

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
        if url.endswith("/repos/Living-Proof-Labs/livingproof-results-github-actions"):
            return {"default_branch": "main"}
        if "/actions/workflows/7/runs" in url:
            return {
                "workflow_runs": [
                    {"id": 10, "event": "push", "head_branch": "main", "head_sha": "abc"},
                    {"id": 9, "event": "push", "head_branch": "main", "head_sha": "def"},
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
        if url.endswith("/repos/Living-Proof-Labs/livingproof-results-github-actions"):
            return {"default_branch": "main"}
        if "/actions/workflows/7/runs" in url:
            return {
                "workflow_runs": [
                    {"id": 10, "event": "push", "head_branch": "main", "head_sha": "abc"},
                    {"id": 9, "event": "push", "head_branch": "main", "head_sha": "def"},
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


def _make_run_archive(base_dir, run_id: str) -> bytes:
    source = _copy_fixture_store(base_dir)
    old_dir = source / "runs" / FIXTURE_RUN_ID
    new_dir = source / "runs" / run_id
    old_dir.rename(new_dir)
    manifest = json.loads((new_dir / "run.json").read_text(encoding="utf-8"))
    manifest["id"] = run_id
    (new_dir / "run.json").write_text(json.dumps(manifest), encoding="utf-8")
    buf = BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for path in (source / "runs").rglob("*"):
            if path.is_file():
                zf.write(path, path.relative_to(source).as_posix())
    return buf.getvalue()


def test_workflow_history_defaults_to_default_branch_and_honors_include_pull_requests(tmp_path):
    main_push_id = "0194f0f0-0000-7000-8000-000000000010"
    main_dispatch_id = "0194f0f0-0000-7000-8000-000000000011"
    main_schedule_id = "0194f0f0-0000-7000-8000-000000000012"
    pr_run_id = "0194f0f0-0000-7000-8000-000000000013"
    pr_target_id = "0194f0f0-0000-7000-8000-000000000014"

    archives = {
        "840": _make_run_archive(tmp_path / "a840", main_push_id),
        "830": _make_run_archive(tmp_path / "a830", main_dispatch_id),
        "820": _make_run_archive(tmp_path / "a820", main_schedule_id),
        "900": _make_run_archive(tmp_path / "a900", pr_run_id),
        "890": _make_run_archive(tmp_path / "a890", pr_target_id),
    }

    runs = [
        {
            "id": 90,
            "run_number": 90,
            "event": "pull_request",
            "head_branch": "feat/topic",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 89,
            "run_number": 89,
            "event": "pull_request_target",
            "head_branch": "trunk",
            "head_repository": {"full_name": "contributor/demo"},
        },
        {
            "id": 88,
            "run_number": 88,
            "event": "push",
            "head_branch": "trunk",
            "head_repository": {"full_name": "contributor/demo"},
        },
        {
            "id": 87,
            "run_number": 87,
            "event": "merge_group",
            "head_branch": "gh-readonly-queue/trunk/pr-50-abc",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 86,
            "run_number": 86,
            "event": "push",
            "head_branch": "feature/branch",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 85,
            "run_number": 85,
            "event": None,
            "head_branch": "trunk",
        },
        {
            "id": 84,
            "run_number": 84,
            "event": "push",
            "head_branch": "trunk",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 83,
            "run_number": 83,
            "event": "workflow_dispatch",
            "head_branch": "trunk",
        },
        {
            "id": 82,
            "run_number": 82,
            "event": "schedule",
            "head_branch": "trunk",
        },
    ]

    # Artifact names deliberately do not encode branch/event, proving filtering uses run metadata.
    artifacts_by_run = {
        90: [{"id": 900, "name": "livingproof-results-main-looking-name", "expired": False}],
        89: [{"id": 890, "name": "livingproof-results-fork-pr-target", "expired": False}],
        88: [{"id": 880, "name": "livingproof-results-fork-trunk", "expired": False}],
        87: [{"id": 870, "name": "livingproof-results-merge-group", "expired": False}],
        86: [{"id": 860, "name": "livingproof-results-feature-push", "expired": False}],
        85: [{"id": 850, "name": "livingproof-results-missing-event", "expired": False}],
        84: [{"id": 840, "name": "custom-arbitrary-artifact-name", "expired": False}],
        83: [{"id": 830, "name": "livingproof-results-dispatch", "expired": False}],
        82: [{"id": 820, "name": "livingproof-results-schedule", "expired": False}],
    }

    fetched_artifact_runs: list[int] = []

    def fake_json_fetch(url: str, _token: str) -> dict:
        if url.endswith("/repos/Living-Proof-Labs/demo"):
            return {"default_branch": "trunk"}
        if "/actions/workflows?" in url:
            return {
                "workflows": [{"id": 101, "name": "Verify", "path": ".github/workflows/verify.yml"}]
            }
        if "/actions/workflows/101/runs?" in url:
            return {"workflow_runs": runs}
        for run_id, items in artifacts_by_run.items():
            if f"/actions/runs/{run_id}/artifacts?" in url:
                fetched_artifact_runs.append(run_id)
                return {"artifacts": items}
        raise AssertionError(f"Unexpected URL: {url}")

    default_page = adapter.list_workflow_artifacts_page(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        "tok",
        limit=10,
        json_fetcher=fake_json_fetch,
    )
    assert [item["id"] for item in default_page.items] == [840, 830, 820]
    assert [item["event"] for item in default_page.items] == [
        "push",
        "workflow_dispatch",
        "schedule",
    ]
    assert default_page.total == 3
    assert set(fetched_artifact_runs) == {84, 83, 82}

    paged_default = adapter.list_workflow_artifacts_page(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        "tok",
        limit=2,
        offset=1,
        json_fetcher=fake_json_fetch,
    )
    assert [item["id"] for item in paged_default.items] == [830, 820]
    assert paged_default.total == 3

    default_loaded = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        tmp_path / "default-loaded",
        "tok",
        limit=5,
        json_fetcher=fake_json_fetch,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    assert default_loaded["runs"] == [main_push_id, main_dispatch_id, main_schedule_id]

    opt_in_page = adapter.list_workflow_artifacts_page(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        "tok",
        include_pull_requests=True,
        limit=2,
        offset=1,
        json_fetcher=fake_json_fetch,
    )
    assert [item["id"] for item in opt_in_page.items] == [890, 840]
    assert opt_in_page.total == 5

    opt_in_loaded = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        tmp_path / "opt-in-loaded",
        "tok",
        limit=5,
        include_pull_requests=True,
        json_fetcher=fake_json_fetch,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    assert opt_in_loaded["runs"] == [
        pr_run_id,
        pr_target_id,
        main_push_id,
        main_dispatch_id,
        main_schedule_id,
    ]


def test_workflow_history_filters_across_multiple_run_pages_without_pr_crowding(tmp_path):
    page_one_prs = [
        {"id": 5000 - i, "event": "pull_request", "head_branch": f"pr-{i}"}
        for i in range(adapter.MAX_PAGE_LIMIT)
    ]
    page_two_runs = [
        {"id": 4900, "event": "push", "head_branch": "main"},
        {"id": 4899, "event": "workflow_dispatch", "head_branch": "main"},
    ]
    requested_artifact_runs: list[str] = []
    main_run_id = "0194f0f0-0000-7000-8000-000000000021"
    main_archive = _make_run_archive(tmp_path / "m4900", main_run_id)
    older_archive = _make_run_archive(tmp_path / "m4899", "0194f0f0-0000-7000-8000-000000000020")

    def fake_json_fetch(url: str, _token: str) -> dict:
        if url.endswith("/repos/Living-Proof-Labs/demo"):
            return {"default_branch": "main"}
        if "/actions/workflows?" in url:
            return {
                "workflows": [{"id": 101, "name": "Verify", "path": ".github/workflows/verify.yml"}]
            }
        if "/actions/workflows/101/runs?" in url:
            if "&page=2" in url:
                return {"workflow_runs": page_two_runs}
            return {"workflow_runs": page_one_prs}
        requested_artifact_runs.append(url)
        if "/actions/runs/4900/artifacts?" in url:
            return {
                "artifacts": [{"id": 7490, "name": "livingproof-results-4900", "expired": False}]
            }
        if "/actions/runs/4899/artifacts?" in url:
            return {
                "artifacts": [{"id": 7489, "name": "livingproof-results-4899", "expired": False}]
            }
        raise AssertionError(f"Should not inspect PR run artifacts: {url}")

    page = adapter.list_workflow_artifacts_page(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        "tok",
        limit=2,
        json_fetcher=fake_json_fetch,
    )
    assert [item["id"] for item in page.items] == [7490, 7489]
    assert page.total == 2
    assert len(requested_artifact_runs) == 2

    loaded = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        tmp_path / "loaded",
        "tok",
        limit=1,
        json_fetcher=fake_json_fetch,
        zip_fetcher=lambda _o, _r, aid, _t: {"7490": main_archive, "7489": older_archive}[aid],
    )
    assert loaded["runs"] == [main_run_id]
    assert loaded["more_available"] is True


def test_load_workflow_artifact_only_pr_runs_raises_actionable_error_and_direct_id_unchanged(
    tmp_path,
):
    pr_run_id = "0194f0f0-0000-7000-8000-000000000031"
    pr_archive = _make_run_archive(tmp_path / "pr900", pr_run_id)

    def fake_json_fetch(url: str, _token: str) -> dict:
        if url.endswith("/repos/Living-Proof-Labs/demo"):
            return {"default_branch": "main"}
        if "/actions/workflows?" in url:
            return {
                "workflows": [{"id": 101, "name": "Verify", "path": ".github/workflows/verify.yml"}]
            }
        if "/actions/workflows/101/runs?" in url:
            return {
                "workflow_runs": [
                    {"id": 90, "event": "pull_request", "head_branch": "feat/x"},
                ]
            }
        if "/actions/runs/90/artifacts?" in url:
            return {"artifacts": [{"id": 900, "name": "livingproof-results-pr", "expired": False}]}
        raise AssertionError(f"Unexpected URL: {url}")

    with pytest.raises(FileNotFoundError, match="--include-pull-requests"):
        adapter.load_workflow_artifact(
            "Living-Proof-Labs",
            "demo",
            "verify.yml",
            tmp_path / "default-empty",
            "tok",
            json_fetcher=fake_json_fetch,
            zip_fetcher=lambda *_args: pr_archive,
        )

    opt_in = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        tmp_path / "opt-in",
        "tok",
        include_pull_requests=True,
        json_fetcher=fake_json_fetch,
        zip_fetcher=lambda *_args: pr_archive,
    )
    assert opt_in["runs"] == [pr_run_id]

    direct = adapter.load_artifact(
        "Living-Proof-Labs/demo#900",
        tmp_path / "direct",
        "tok",
        fetcher=lambda *_args: pr_archive,
    )
    assert direct["runs"] == [pr_run_id]


def test_resolve_default_branch_requires_non_empty_string():
    with pytest.raises(ValueError, match="has no default_branch"):
        adapter.resolve_default_branch(
            "Living-Proof-Labs",
            "demo",
            "tok",
            json_fetcher=lambda _u, _t: {"default_branch": ""},
        )


def test_load_workflow_artifact_stops_scanning_once_limit_is_met(tmp_path):
    first_id = "0194f0f0-0000-7000-8000-000000000041"
    first_archive = _make_run_archive(tmp_path / "r200", first_id)
    second_archive = _make_run_archive(tmp_path / "r199", "0194f0f0-0000-7000-8000-000000000040")
    fetched_run_artifacts: list[str] = []

    def fake_json_fetch(url: str, _token: str) -> dict:
        if url.endswith("/repos/Living-Proof-Labs/demo"):
            return {"default_branch": "main"}
        if "/actions/workflows?" in url:
            return {
                "workflows": [{"id": 101, "name": "Verify", "path": ".github/workflows/verify.yml"}]
            }
        if "/actions/workflows/101/runs?" in url:
            if "&page=2" in url:
                raise AssertionError("load_workflow_artifact should not fetch page 2")
            return {
                "workflow_runs": [
                    {"id": 200, "event": "push", "head_branch": "main"},
                    *[
                        {"id": 199 - i, "event": "push", "head_branch": "main"}
                        for i in range(adapter.MAX_PAGE_LIMIT - 1)
                    ],
                ]
            }
        fetched_run_artifacts.append(url)
        if "/actions/runs/200/artifacts?" in url:
            return {"artifacts": [{"id": 800, "name": "livingproof-results-200", "expired": False}]}
        if "/actions/runs/199/artifacts?" in url:
            return {"artifacts": [{"id": 799, "name": "livingproof-results-199", "expired": False}]}
        raise AssertionError(f"load_workflow_artifact scanned past limit + 1: {url}")

    loaded = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        tmp_path / "out",
        "tok",
        limit=1,
        json_fetcher=fake_json_fetch,
        zip_fetcher=lambda _o, _r, aid, _t: {"800": first_archive, "799": second_archive}[aid],
    )
    assert loaded["runs"] == [first_id]
    assert loaded["more_available"] is True
    assert sorted(p.name for p in (tmp_path / "out" / "runs").iterdir()) == [first_id]
    assert len(fetched_run_artifacts) == 2


def _make_revision_archive(
    base_dir: Path,
    run_id: str,
    *,
    revision: int | None = None,
    payload: bytes = b"evidence",
    extra_evaluator: tuple[str, str] | None = None,
) -> bytes:
    """Build a verified Results zip for ``run_id`` at an optional ``revision``."""
    from livingproof_results import RunWriter, verify_run

    run_dir = base_dir / "src"
    run_dir.parent.mkdir(parents=True, exist_ok=True)
    evidence = base_dir / "evidence.bin"
    evidence.write_bytes(payload)
    writer = RunWriter(run_dir, run_id=run_id)
    writer.add_file(
        evidence,
        "file",
        title="Evidence",
        description="Evidence bytes for revision history tests.",
        dest="media/evidence.bin",
    )
    writer.add_evaluator("demo", title="Demo", version="1.0.0", verdict="PASS")
    if extra_evaluator is not None:
        eval_id, eval_payload = extra_evaluator
        eval_result = base_dir / f"{eval_id}.json"
        eval_result.write_text(
            json.dumps({"verdict": "PASS", "note": eval_payload}), encoding="utf-8"
        )
        writer.add_file(
            eval_result,
            "evaluator-result",
            title="Late review result",
            description="Recorded evaluator result in successor revision.",
            producer=eval_id,
            dest=f"evaluators/{eval_id}/result.json",
        )
        writer.add_evaluator(
            eval_id,
            title=f"{eval_id} title",
            version="1.0.0",
            verdict="PASS",
        )
    writer.finish(trial="demo-trial", verdict="PASS", started_at="2026-12-07T06:00:00Z")
    if revision is not None:
        manifest_path = run_dir / "run.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["revision"] = revision
        manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    verify_run(run_dir)
    store = base_dir / "store"
    save_run(store, run_dir)
    return zip_tree(store)


def _revision_workflow_fetch(runs_with_artifacts: list[tuple[int, list[dict]]]):
    artifacts_by_run = dict(runs_with_artifacts)

    def fake_json_fetch(url: str, _token: str) -> dict:
        if url.endswith("/repos/Living-Proof-Labs/demo"):
            return {"default_branch": "main"}
        if "/actions/workflows?" in url:
            return {
                "workflows": [{"id": 101, "name": "Verify", "path": ".github/workflows/verify.yml"}]
            }
        if "/actions/workflows/101/runs?" in url:
            return {
                "workflow_runs": [
                    {"id": run_id, "event": "push", "head_branch": "main"}
                    for run_id, _ in runs_with_artifacts
                ]
            }
        for run_id, artifacts in artifacts_by_run.items():
            if f"/actions/runs/{run_id}/artifacts?" in url:
                return {"artifacts": artifacts}
        raise AssertionError(f"Unexpected URL: {url}")

    return fake_json_fetch


@pytest.mark.parametrize("limit", [3, 2])
def test_load_workflow_artifact_selects_latest_revision_for_three_candidates_and_keeps_distinct_runs(
    tmp_path, limit
):
    run_a = "0194f0f0-0000-7000-8000-000000000001"
    run_b = "0194f0f0-0000-7000-8000-000000000002"
    a_r1 = _make_revision_archive(tmp_path / "a1", run_a, payload=b"run-a")
    b_r1 = _make_revision_archive(tmp_path / "b1", run_b, payload=b"run-b")
    a_r2 = _make_revision_archive(
        tmp_path / "a2",
        run_a,
        revision=2,
        payload=b"run-a",
        extra_evaluator=("late-review", "accepted"),
    )

    fetch = _revision_workflow_fetch(
        [
            (30, [{"id": 300, "name": f"livingproof-results-{run_a}-r2", "expired": False}]),
            (20, [{"id": 200, "name": f"livingproof-results-{run_b}-r1", "expired": False}]),
            (10, [{"id": 100, "name": f"livingproof-results-{run_a}-r1", "expired": False}]),
        ]
    )
    archives = {"300": a_r2, "200": b_r1, "100": a_r1}
    out = tmp_path / f"out-{limit}"
    loaded = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        out,
        "tok",
        limit=limit,
        json_fetcher=fetch,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    assert loaded["runs"] == [run_a, run_b]
    assert loaded["more_available"] is False
    index = json.loads((out / "index.json").read_text(encoding="utf-8"))
    assert [entry["id"] for entry in index["runs"]] == [run_a, run_b]
    assert [entry["manifest"] for entry in index["runs"]] == [
        f"runs/{run_a}/run.json",
        f"runs/{run_b}/run.json",
    ]
    a_manifest = json.loads((out / "runs" / run_a / "run.json").read_text(encoding="utf-8"))
    b_manifest = json.loads((out / "runs" / run_b / "run.json").read_text(encoding="utf-8"))
    assert a_manifest["revision"] == 2
    assert [ev["id"] for ev in a_manifest["evaluators"]] == ["demo", "late-review"]
    assert b_manifest.get("revision", 1) == 1
    assert_conforms(out)


def test_load_workflow_artifact_limit_two_does_not_drop_b_when_revisions_precede_it(tmp_path):
    run_a = "0194f0f0-0000-7000-8000-000000000001"
    run_b = "0194f0f0-0000-7000-8000-000000000002"
    a_r1 = _make_revision_archive(tmp_path / "a1", run_a, payload=b"run-a")
    a_r2 = _make_revision_archive(
        tmp_path / "a2",
        run_a,
        revision=2,
        payload=b"run-a",
        extra_evaluator=("late-review-1", "r2"),
    )
    a_r3 = _make_revision_archive(
        tmp_path / "a3",
        run_a,
        revision=3,
        payload=b"run-a",
        extra_evaluator=("late-review-2", "r3"),
    )
    b_r1 = _make_revision_archive(tmp_path / "b1", run_b, payload=b"run-b")

    # Even when multiple revisions of A appear ahead of B, limit=2 keeps A-r3 and B-r1.
    fetch_four = _revision_workflow_fetch(
        [
            (40, [{"id": 400, "name": f"livingproof-results-{run_a}-r3", "expired": False}]),
            (30, [{"id": 300, "name": f"livingproof-results-{run_a}-r2", "expired": False}]),
            (20, [{"id": 200, "name": f"livingproof-results-{run_a}-r1", "expired": False}]),
            (10, [{"id": 100, "name": f"livingproof-results-{run_b}-r1", "expired": False}]),
        ]
    )
    archives = {"400": a_r3, "300": a_r2, "200": a_r1, "100": b_r1}
    out_two = tmp_path / "out-two"
    loaded_two = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        out_two,
        "tok",
        limit=2,
        json_fetcher=fetch_four,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    assert loaded_two["runs"] == [run_a, run_b]
    assert loaded_two["more_available"] is False
    assert (
        json.loads((out_two / "runs" / run_a / "run.json").read_text(encoding="utf-8"))["revision"]
        == 3
    )
    assert (out_two / "runs" / run_b / "run.json").is_file()
    assert_conforms(out_two)

    # With limit=1 and [A-r2, A-r1, B-r1], A-r1 does not take B's extra distinct-run slot.
    fetch_three = _revision_workflow_fetch(
        [
            (30, [{"id": 300, "name": f"livingproof-results-{run_a}-r2", "expired": False}]),
            (20, [{"id": 200, "name": f"livingproof-results-{run_a}-r1", "expired": False}]),
            (10, [{"id": 100, "name": f"livingproof-results-{run_b}-r1", "expired": False}]),
        ]
    )
    out_one = tmp_path / "out-one"
    loaded_one = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        out_one,
        "tok",
        limit=1,
        json_fetcher=fetch_three,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    assert loaded_one["more_available"] is True
    assert (out_one / "runs" / run_a / "run.json").is_file()
    assert not (out_one / "runs" / run_b).exists()
    assert sorted(p.name for p in (out_one / "runs").iterdir()) == [run_a]
    assert (
        json.loads((out_one / "runs" / run_a / "run.json").read_text(encoding="utf-8"))["revision"]
        == 2
    )
    assert_conforms(out_one)


def test_load_workflow_artifact_handles_out_of_order_revisions_and_identical_copies(tmp_path):
    run_a = "0194f0f0-0000-7000-8000-000000000001"
    run_b = "0194f0f0-0000-7000-8000-000000000002"
    a_r1 = _make_revision_archive(tmp_path / "a1", run_a, payload=b"run-a")
    b_r1 = _make_revision_archive(tmp_path / "b1", run_b, payload=b"run-b")
    a_r2 = _make_revision_archive(
        tmp_path / "a2",
        run_a,
        revision=2,
        payload=b"run-a",
        extra_evaluator=("late-review", "r2"),
    )

    # All three in one workflow run, plus an identical duplicate copy of A-r2.
    fetch = _revision_workflow_fetch(
        [
            (
                10,
                [
                    {"id": 101, "name": "custom-a-r1", "expired": False},
                    {"id": 102, "name": "custom-b-r1", "expired": False},
                    {"id": 103, "name": "custom-a-r2-copy1", "expired": False},
                    {"id": 104, "name": "custom-a-r2-copy2", "expired": False},
                ],
            )
        ]
    )
    archives = {"101": a_r1, "102": b_r1, "103": a_r2, "104": a_r2}
    out = tmp_path / "out"
    loaded = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        out,
        "tok",
        limit=2,
        json_fetcher=fetch,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    assert set(loaded["runs"]) == {run_a, run_b}
    assert (
        json.loads((out / "runs" / run_a / "run.json").read_text(encoding="utf-8"))["revision"] == 2
    )
    assert_conforms(out)


def test_load_workflow_artifact_rejects_mismatched_canonical_name_and_preserves_destination(
    tmp_path,
):
    run_a = "0194f0f0-0000-7000-8000-000000000001"
    run_b = "0194f0f0-0000-7000-8000-000000000002"
    run_c = "0194f0f0-0000-7000-8000-000000000003"
    a_r1 = _make_revision_archive(tmp_path / "a1", run_a, payload=b"run-a")
    b_r2 = _make_revision_archive(
        tmp_path / "b2",
        run_b,
        revision=2,
        payload=b"run-b",
        extra_evaluator=("late-review", "b"),
    )

    destination = tmp_path / "existing"
    make_run(tmp_path / "c", b"existing-c", run_id=run_c)
    save_run(destination, tmp_path / "c")
    before = snapshot(destination)

    # Canonical name claims A-r2, but archive holds A-r1.
    fetch_wrong_rev = _revision_workflow_fetch(
        [(10, [{"id": 100, "name": f"livingproof-results-{run_a}-r2", "expired": False}])]
    )
    with pytest.raises(ValueError, match="revision"):
        adapter.load_workflow_artifact(
            "Living-Proof-Labs",
            "demo",
            "verify.yml",
            destination,
            "tok",
            limit=2,
            json_fetcher=fetch_wrong_rev,
            zip_fetcher=lambda *_a: a_r1,
        )
    assert snapshot(destination) == before

    # Canonical name claims A-r2, but archive holds B-r2.
    with pytest.raises(ValueError, match=run_a):
        adapter.load_workflow_artifact(
            "Living-Proof-Labs",
            "demo",
            "verify.yml",
            destination,
            "tok",
            limit=2,
            json_fetcher=fetch_wrong_rev,
            zip_fetcher=lambda *_a: b_r2,
        )
    assert snapshot(destination) == before


def test_load_workflow_artifact_rejects_conflicting_revision_and_preserves_destination(tmp_path):
    run_a = "0194f0f0-0000-7000-8000-000000000001"
    run_c = "0194f0f0-0000-7000-8000-000000000003"
    a_r1_one = _make_revision_archive(tmp_path / "a1-one", run_a, payload=b"payload-one")
    a_r1_two = _make_revision_archive(tmp_path / "a1-two", run_a, payload=b"payload-two")
    a_r2 = _make_revision_archive(
        tmp_path / "a2",
        run_a,
        revision=2,
        payload=b"payload-one",
        extra_evaluator=("late-review", "r2"),
    )

    destination = tmp_path / "existing"
    make_run(tmp_path / "c", b"existing-c", run_id=run_c)
    save_run(destination, tmp_path / "c")
    before = snapshot(destination)

    fetch = _revision_workflow_fetch(
        [
            (30, [{"id": 300, "name": f"livingproof-results-{run_a}-r2", "expired": False}]),
            (20, [{"id": 200, "name": f"livingproof-results-{run_a}-r1", "expired": False}]),
            (10, [{"id": 100, "name": f"livingproof-results-{run_a}-r1", "expired": False}]),
        ]
    )
    archives = {"300": a_r2, "200": a_r1_one, "100": a_r1_two}
    with pytest.raises(SnapshotConflictError, match="conflicting manifest digests"):
        adapter.load_workflow_artifact(
            "Living-Proof-Labs",
            "demo",
            "verify.yml",
            destination,
            "tok",
            limit=2,
            json_fetcher=fetch,
            zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
        )
    assert snapshot(destination) == before


def test_load_workflow_artifact_keeps_store_collision_guard_on_nonempty_destination(
    tmp_path, monkeypatch
):
    run_a = "0194f0f0-0000-7000-8000-000000000001"
    run_b = "0194f0f0-0000-7000-8000-000000000002"
    a_r2 = _make_revision_archive(
        tmp_path / "a2",
        run_a,
        revision=2,
        payload=b"run-a",
        extra_evaluator=("late-review", "r2"),
    )
    b_r1 = _make_revision_archive(tmp_path / "b1", run_b, payload=b"run-b")

    destination = tmp_path / "existing"
    make_run(tmp_path / "a1-existing", b"run-a-old", run_id=run_a)
    save_run(destination, tmp_path / "a1-existing")
    before = snapshot(destination)

    fetch = _revision_workflow_fetch(
        [
            (20, [{"id": 200, "name": f"livingproof-results-{run_a}-r2", "expired": False}]),
            (10, [{"id": 100, "name": f"livingproof-results-{run_b}-r1", "expired": False}]),
        ]
    )
    archives = {"200": a_r2, "100": b_r1}
    with pytest.raises(FileExistsError, match="different run"):
        adapter.load_workflow_artifact(
            "Living-Proof-Labs",
            "demo",
            "verify.yml",
            destination,
            "tok",
            limit=2,
            json_fetcher=fetch,
            zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
        )
    assert snapshot(destination) == before

    # Repeating a workflow load into a store that already holds the exact same snapshots succeeds.
    # Successful loads rebuild the derived index, including its generation time.
    # Force the two loads across a clock boundary rather than relying on test speed.
    from livingproof_results import store

    first_time = datetime(2026, 12, 7, 6, 0, 1, tzinfo=UTC)
    second_time = datetime(2026, 12, 7, 6, 0, 2, tzinfo=UTC)
    monkeypatch.setattr(store, "_utc_now", lambda: first_time)
    fresh = tmp_path / "fresh"
    adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        fresh,
        "tok",
        limit=2,
        json_fetcher=fetch,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    first = snapshot(fresh)
    monkeypatch.setattr(store, "_utc_now", lambda: second_time)
    adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "verify.yml",
        fresh,
        "tok",
        limit=2,
        json_fetcher=fetch,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    second = snapshot(fresh)
    first_index = json.loads(first.pop("index.json"))
    second_index = json.loads(second.pop("index.json"))
    assert first_index.pop("generated_at") == "2026-12-07T06:00:01Z"
    assert second_index.pop("generated_at") == "2026-12-07T06:00:02Z"
    assert second_index == first_index
    assert second == first


def test_load_artifact_exact_id_loads_exact_revision_and_keeps_collision_guard(tmp_path):
    run_a = "0194f0f0-0000-7000-8000-000000000001"
    a_r1 = _make_revision_archive(tmp_path / "a1", run_a, payload=b"run-a")
    a_r2 = _make_revision_archive(
        tmp_path / "a2",
        run_a,
        revision=2,
        payload=b"run-a",
        extra_evaluator=("late-review", "r2"),
    )

    out_r1 = tmp_path / "direct-r1"
    adapter.load_artifact(
        "Living-Proof-Labs/demo#101",
        out_r1,
        "tok",
        fetcher=lambda *_a: a_r1,
    )
    assert (
        json.loads((out_r1 / "runs" / run_a / "run.json").read_text(encoding="utf-8")).get(
            "revision", 1
        )
        == 1
    )

    out_r2 = tmp_path / "direct-r2"
    adapter.load_artifact(
        "Living-Proof-Labs/demo#102",
        out_r2,
        "tok",
        fetcher=lambda *_a: a_r2,
    )
    assert (
        json.loads((out_r2 / "runs" / run_a / "run.json").read_text(encoding="utf-8"))["revision"]
        == 2
    )

    before_r1 = snapshot(out_r1)
    with pytest.raises(FileExistsError, match="different run"):
        adapter.load_artifact(
            "Living-Proof-Labs/demo#102",
            out_r1,
            "tok",
            fetcher=lambda *_a: a_r2,
        )
    assert snapshot(out_r1) == before_r1


def test_stage_accepts_review_revision_with_results_4_8_fields(tmp_path):
    """Stage a graded review revision written with the livingproof-results 4.8.0 fields.

    The revision records ``automated_verdict`` and ``predecessor_sha256``, an
    ``instructional`` evaluator entry without a verdict, and a ``grading`` evaluator
    entry. livingproof-results 4.7.1 rejects all of these as schema errors.
    """
    import hashlib

    from livingproof_results import RunWriter, verify_run

    first = tmp_path / "first" / "run"
    run_id = make_run(first)
    predecessor = hashlib.sha256((first / "run.json").read_bytes()).hexdigest()

    review = tmp_path / "review" / "run"
    evidence = tmp_path / "review" / "evidence.bin"
    evidence.parent.mkdir(parents=True, exist_ok=True)
    evidence.write_bytes(b"evidence")
    writer = RunWriter(review, run_id=run_id)
    writer.add_file(
        evidence,
        "file",
        title="Evidence",
        description="Evidence bytes for the store adapter tests.",
        dest="media/evidence.bin",
    )
    writer.add_evaluator("demo", title="Demo", version="1.0.0", verdict="PASS")
    writer.add_evaluator("ai-agent", title="AI agent", version="1.0.0", verdict="INCONCLUSIVE")
    writer.add_evaluator("human-review", title="Human review", version="1.0.0", verdict="PASS")
    writer.finish(trial="demo-trial", verdict="PASS", started_at="2026-12-07T06:00:00Z")
    manifest_path = review / "run.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["evaluators"][1]["participation"] = "instructional"
    del manifest["evaluators"][1]["verdict"]
    manifest["evaluators"][2]["participation"] = "grading"
    manifest.update(revision=2, automated_verdict="PASS", predecessor_sha256=predecessor)
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    verify_run(review)

    source = tmp_path / "source"
    save_run(source, review)
    stage_dir = tmp_path / "stage"
    name = f"livingproof-results-{run_id}-r2"
    staged, artifact_name = adapter.stage_for_upload(source, stage_dir, artifact_name=name)
    assert artifact_name == name
    staged_manifest = json.loads(
        (staged / "runs" / run_id / "run.json").read_text(encoding="utf-8")
    )
    assert staged_manifest == manifest
    assert (staged / "runs" / run_id / "run.json").read_bytes() == manifest_path.read_bytes()


def test_workflow_history_honors_include_workflow_dispatch_and_keeps_guards(tmp_path):
    dispatch_same_repo_id = "0194f0f0-0000-7000-8000-000000000101"
    dispatch_casefold_id = "0194f0f0-0000-7000-8000-000000000102"
    dispatch_no_repo_id = "0194f0f0-0000-7000-8000-000000000103"
    main_push_id = "0194f0f0-0000-7000-8000-000000000104"
    pr_run_id = "0194f0f0-0000-7000-8000-000000000105"

    archives = {
        "901": _make_run_archive(tmp_path / "a901", dispatch_same_repo_id),
        "902": _make_run_archive(tmp_path / "a902", dispatch_casefold_id),
        "903": _make_run_archive(tmp_path / "a903", dispatch_no_repo_id),
        "904": _make_run_archive(tmp_path / "a904", main_push_id),
        "905": _make_run_archive(tmp_path / "a905", pr_run_id),
    }

    runs = [
        {
            "id": 201,
            "run_number": 201,
            "event": "workflow_dispatch",
            "head_branch": "feat/pr-branch",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 202,
            "run_number": 202,
            "event": "workflow_dispatch",
            "head_branch": "feat/casefold",
            "head_repository": {"full_name": "living-proof-labs/DEMO"},
        },
        {
            "id": 203,
            "run_number": 203,
            "event": "workflow_dispatch",
            "head_branch": "feat/omitted-head-repo",
        },
        {
            "id": 204,
            "run_number": 204,
            "event": "workflow_dispatch",
            "head_branch": "feat/fork",
            "head_repository": {"full_name": "contributor/demo"},
        },
        {
            "id": 205,
            "run_number": 205,
            "event": "push",
            "head_branch": "feat/push",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 206,
            "run_number": 206,
            "event": "pull_request",
            "head_branch": "feat/pr",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 207,
            "run_number": 207,
            "event": "merge_group",
            "head_branch": "gh-readonly-queue/main/pr-1-abc",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 208,
            "run_number": 208,
            "event": "push",
            "head_branch": "main",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 209,
            "run_number": 209,
            "event": "",
            "head_branch": "feat/blank-event",
        },
        {
            "id": 210,
            "run_number": 210,
            "event": "workflow_dispatch",
            "head_branch": "   ",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 211,
            "run_number": 211,
            "event": "workflow_dispatch_extra",
            "head_branch": "feat/lookalike",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 212,
            "run_number": 212,
            "event": "repository_dispatch",
            "head_branch": "feat/repo-dispatch",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 213,
            "run_number": 213,
            "event": "workflow_call",
            "head_branch": "feat/call",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 214,
            "run_number": 214,
            "event": "schedule",
            "head_branch": "feat/schedule",
            "head_repository": {"full_name": "Living-Proof-Labs/demo"},
        },
        {
            "id": 215,
            "run_number": 215,
            "event": "workflow_dispatch",
            "head_branch": "feat/padded-fork",
            "head_repository": {"full_name": " contributor/demo "},
        },
        {
            "id": 216,
            "run_number": 216,
            "event": "pull_request_target",
            "head_branch": "main",
            "head_repository": {"full_name": "contributor/demo"},
        },
    ]

    artifacts_by_run = {
        201: [{"id": 901, "name": "livingproof-results-201-1-walk-hallway", "expired": False}],
        202: [{"id": 902, "name": "livingproof-results-202-1-walk-corner", "expired": False}],
        203: [{"id": 903, "name": "livingproof-results-203-1-walk-turn", "expired": False}],
        204: [{"id": 9040, "name": "livingproof-results-fork-dispatch", "expired": False}],
        205: [{"id": 9050, "name": "livingproof-results-branch-push", "expired": False}],
        206: [{"id": 905, "name": "livingproof-results-pr", "expired": False}],
        207: [{"id": 9070, "name": "livingproof-results-merge-group", "expired": False}],
        208: [{"id": 904, "name": "livingproof-results-main-push", "expired": False}],
        209: [{"id": 9090, "name": "livingproof-results-blank-event", "expired": False}],
        210: [{"id": 9100, "name": "livingproof-results-blank-branch", "expired": False}],
        211: [{"id": 9110, "name": "livingproof-results-lookalike", "expired": False}],
        212: [{"id": 9120, "name": "livingproof-results-repo-dispatch", "expired": False}],
        213: [{"id": 9130, "name": "livingproof-results-workflow-call", "expired": False}],
        214: [{"id": 9140, "name": "livingproof-results-branch-schedule", "expired": False}],
        215: [{"id": 9150, "name": "livingproof-results-padded-fork", "expired": False}],
        216: [{"id": 9160, "name": "livingproof-results-pr-target", "expired": False}],
    }

    fetched_artifact_runs: list[int] = []

    def fake_json_fetch(url: str, _token: str) -> dict:
        if url.endswith("/repos/Living-Proof-Labs/demo"):
            return {"default_branch": "main"}
        if "/actions/workflows?" in url:
            return {
                "workflows": [
                    {"id": 301, "name": "Scenarios", "path": ".github/workflows/scenarios.yml"}
                ]
            }
        if "/actions/workflows/301/runs?" in url:
            return {"workflow_runs": runs}
        for run_id, items in artifacts_by_run.items():
            if f"/actions/runs/{run_id}/artifacts?" in url:
                fetched_artifact_runs.append(run_id)
                return {"artifacts": items}
        raise AssertionError(f"Unexpected URL: {url}")

    default_page = adapter.list_workflow_artifacts_page(
        "Living-Proof-Labs",
        "demo",
        "scenarios.yml",
        "tok",
        limit=10,
        json_fetcher=fake_json_fetch,
    )
    assert [item["id"] for item in default_page.items] == [904]
    assert set(fetched_artifact_runs) == {208}

    fetched_artifact_runs.clear()
    dispatch_page = adapter.list_workflow_artifacts_page(
        "Living-Proof-Labs",
        "demo",
        "scenarios.yml",
        "tok",
        include_workflow_dispatch=True,
        limit=2,
        offset=1,
        json_fetcher=fake_json_fetch,
    )
    assert [item["id"] for item in dispatch_page.items] == [902, 903]
    assert dispatch_page.total == 4
    assert set(fetched_artifact_runs) == {201, 202, 203, 208}

    dispatch_loaded = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "scenarios.yml",
        tmp_path / "dispatch-loaded",
        "tok",
        limit=5,
        include_workflow_dispatch=True,
        json_fetcher=fake_json_fetch,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    assert dispatch_loaded["runs"] == [
        dispatch_same_repo_id,
        dispatch_casefold_id,
        dispatch_no_repo_id,
        main_push_id,
    ]
    assert dispatch_loaded["source"] == {
        "kind": adapter.SOURCE_KIND,
        "location": "Living-Proof-Labs/demo",
    }

    prefixed_loaded = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "scenarios.yml",
        tmp_path / "prefixed-loaded",
        "tok",
        name_prefix="livingproof-results-201-1-",
        limit=5,
        include_workflow_dispatch=True,
        json_fetcher=fake_json_fetch,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    assert prefixed_loaded["runs"] == [dispatch_same_repo_id]

    pr_target_id = "0194f0f0-0000-7000-8000-000000000106"
    archives["9160"] = _make_run_archive(tmp_path / "a9160", pr_target_id)
    both_loaded = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "scenarios.yml",
        tmp_path / "both-loaded",
        "tok",
        limit=10,
        include_pull_requests=True,
        include_workflow_dispatch=True,
        json_fetcher=fake_json_fetch,
        zip_fetcher=lambda _o, _r, aid, _t: archives[aid],
    )
    assert both_loaded["runs"] == [
        dispatch_same_repo_id,
        dispatch_casefold_id,
        dispatch_no_repo_id,
        pr_run_id,
        main_push_id,
        pr_target_id,
    ]
    assert both_loaded["source"] == {
        "kind": adapter.SOURCE_KIND,
        "location": "Living-Proof-Labs/demo",
    }


def test_load_workflow_artifact_only_dispatch_or_pr_reports_matching_flag(tmp_path):
    dispatch_run_id = "0194f0f0-0000-7000-8000-000000000201"
    dispatch_archive = _make_run_archive(tmp_path / "d201", dispatch_run_id)
    pr_run_id = "0194f0f0-0000-7000-8000-000000000202"
    pr_archive = _make_run_archive(tmp_path / "p202", pr_run_id)

    def make_fetcher(runs, artifacts):
        def fake_json_fetch(url: str, _token: str) -> dict:
            if url.endswith("/repos/Living-Proof-Labs/demo"):
                return {"default_branch": "main"}
            if "/actions/workflows?" in url:
                return {
                    "workflows": [
                        {"id": 401, "name": "Scenarios", "path": ".github/workflows/scenarios.yml"}
                    ]
                }
            if "/actions/workflows/401/runs?" in url:
                return {"workflow_runs": runs}
            for run_id, items in artifacts.items():
                if f"/actions/runs/{run_id}/artifacts?" in url:
                    return {"artifacts": items}
            raise AssertionError(f"Unexpected URL: {url}")

        return fake_json_fetch

    dispatch_only_fetch = make_fetcher(
        [{"id": 50, "event": "workflow_dispatch", "head_branch": "feat/x"}],
        {50: [{"id": 500, "name": "livingproof-results-50-1-walk", "expired": False}]},
    )
    with pytest.raises(FileNotFoundError) as default_exc:
        adapter.load_workflow_artifact(
            "Living-Proof-Labs",
            "demo",
            "scenarios.yml",
            tmp_path / "default-empty",
            "tok",
            json_fetcher=dispatch_only_fetch,
            zip_fetcher=lambda *_args: dispatch_archive,
        )
    assert "--include-pull-requests" in str(default_exc.value)
    assert "--include-workflow-dispatch" in str(default_exc.value)

    with pytest.raises(FileNotFoundError) as pr_only_exc:
        adapter.load_workflow_artifact(
            "Living-Proof-Labs",
            "demo",
            "scenarios.yml",
            tmp_path / "pr-only-empty",
            "tok",
            include_pull_requests=True,
            json_fetcher=dispatch_only_fetch,
            zip_fetcher=lambda *_args: dispatch_archive,
        )
    assert "--include-workflow-dispatch" in str(pr_only_exc.value)
    assert "--include-pull-requests" not in str(pr_only_exc.value)

    loaded_dispatch = adapter.load_workflow_artifact(
        "Living-Proof-Labs",
        "demo",
        "scenarios.yml",
        tmp_path / "dispatch-ok",
        "tok",
        include_workflow_dispatch=True,
        json_fetcher=dispatch_only_fetch,
        zip_fetcher=lambda *_args: dispatch_archive,
    )
    assert loaded_dispatch["runs"] == [dispatch_run_id]

    pr_only_fetch = make_fetcher(
        [{"id": 60, "event": "pull_request", "head_branch": "feat/y"}],
        {60: [{"id": 600, "name": "livingproof-results-pr", "expired": False}]},
    )
    with pytest.raises(FileNotFoundError) as dispatch_only_exc:
        adapter.load_workflow_artifact(
            "Living-Proof-Labs",
            "demo",
            "scenarios.yml",
            tmp_path / "dispatch-only-empty",
            "tok",
            include_workflow_dispatch=True,
            json_fetcher=pr_only_fetch,
            zip_fetcher=lambda *_args: pr_archive,
        )
    assert "--include-pull-requests" in str(dispatch_only_exc.value)
    assert "--include-workflow-dispatch" not in str(dispatch_only_exc.value)

    empty_fetch = make_fetcher([], {})
    with pytest.raises(
        FileNotFoundError,
        match="No active artifacts found for workflow 'scenarios.yml' in Living-Proof-Labs/demo.",
    ):
        adapter.load_workflow_artifact(
            "Living-Proof-Labs",
            "demo",
            "scenarios.yml",
            tmp_path / "both-empty",
            "tok",
            include_pull_requests=True,
            include_workflow_dispatch=True,
            json_fetcher=empty_fetch,
            zip_fetcher=lambda *_args: pr_archive,
        )
