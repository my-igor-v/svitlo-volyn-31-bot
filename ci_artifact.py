"""Round-trip only synthetic deltas. Never enter production recovery."""
from io import BytesIO
import json
import os
from pathlib import Path
import sys
from zipfile import ZipFile

import history_artifacts as h
import test_state_sync as fixture


def payload(env):
    base = fixture.initial()
    local = fixture.initial()
    fixture.publish(local)
    return h.encode(dict(run=int(env["GITHUB_RUN_ID"]), sha=env["GITHUB_SHA"],
                         base=h.digest(h.encode(base)), edits=h.delta(base, local)))


def verify(root, env):
    metadata = json.loads((root / "metadata.json").read_bytes())
    raw = (root / "fixture.zip").read_bytes()
    origin = metadata["workflow_run"]
    repo = int(env["GITHUB_REPOSITORY_ID"])
    h.check(metadata["name"] == env["FIXTURE_NAME"] and metadata["expired"] is False
            and metadata["id"] == int(env["ARTIFACT_ID"])
            and origin["id"] == int(env["GITHUB_RUN_ID"])
            and origin["repository_id"] == origin["head_repository_id"] == repo
            and origin["head_branch"] == "platform-resilience"
            and origin["head_sha"] == env["GITHUB_SHA"])
    h.check(len(raw) <= h.LIMIT and metadata["digest"] == "sha256:" + h.digest(raw)
            and env["ARTIFACT_DIGEST"].removeprefix("sha256:") == h.digest(raw))
    with ZipFile(BytesIO(raw)) as archive:
        h.check(archive.namelist() == ["fixture.json"]
                and archive.getinfo("fixture.json").file_size <= h.LIMIT)
        data = archive.read("fixture.json")
    h.check(data == payload(env))
    base = fixture.initial()
    local = h.apply_delta(base, h.decode(data)["edits"])
    case = fixture.LocalRepos()
    try:
        case.setUp()
        case.advance()
        case.write(case.repo, fixture.FIRST, base)
        changes = {fixture.FIRST: (base, local)}
        case.client.run(changes)
        tip = case.git(case.origin, "rev-parse", "main")
        case.client.run(changes)
        h.check(case.git(case.origin, "rev-parse", "main") == tip)
        expected = fixture.initial()
        fixture.publish(expected)
        fixture.publish(expected["_viber"], 0)
        h.check(case.remote(fixture.FIRST) == expected and case.remote(fixture.SECOND)["_emergency"])
    finally:
        case.doCleanups()


if __name__ == "__main__":
    env = os.environ
    h.check(env["GITHUB_REF"] == "refs/heads/platform-resilience")
    root = Path(env["RUNNER_TEMP"])
    if sys.argv[1:] == ["prepare"]:
        folder = root / "resilience-fixture"
        folder.mkdir()
        (folder / "fixture.json").write_bytes(payload(env))
    elif sys.argv[1:] == ["verify"]:
        verify(root, env)
    else:
        raise SystemExit(2)
