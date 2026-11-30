# 文件用途：冻结公开 PR 的提交、原始补丁、代码与同提交 CI。
import json
import os
import subprocess
import tarfile
import tempfile
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from hashlib import sha256
from http.client import HTTPException
from io import BytesIO
from types import SimpleNamespace

from devflow.code import service
from devflow.code.capture import blob_hash, collect, text_lines
from devflow.core.errors import DomainError
from devflow.evaluation.evaluation import digest, read_json, write_json
from devflow.repositories.fixed_files import safe_path
from devflow.repositories.github_client import GitHubClient, parse_repository_url, repo_path
from devflow.storage.artifact_store import ArtifactStore
from devflow.workflows.evidence_capture import Captured, patch_complete


def write_record(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(".tmp")
    write_json(temporary, record)
    temporary.replace(path)


def frozen_record(path):
    record = read_json(path)
    if digest(record["data"]) != record["sha256"]:
        raise ValueError(f"冻结记录哈希不匹配：{path}")
    return record["data"]


def seal(path, data):
    write_record(path, {"data": data, "sha256": digest(data)})


def save_bytes(store, raw):
    key, sha, _ = store.put_bytes(raw)
    return {"key": key, "sha256": sha}


def load_bytes(store, ref):
    raw = store._resolve(ref["key"]).read_bytes()
    if sha256(raw).hexdigest() != ref["sha256"]:
        raise ValueError(f"冻结制品哈希不匹配：{ref['key']}")
    return raw


def snapshot_path(root, repo, commit):
    return root / "snapshots" / (repo.replace("/", "--") + "--" + commit + ".json")


class GitArchiveClient(GitHubClient):
    def code_archive(self, full_name, commit, guard):
        # GitHub 的归档 CDN 可能中断传输，Git 对象传输仍能提供相同 SHA。
        # 生产采集器继续逐个核对目录、文件大小和 Git blob 哈希。
        full_name = parse_repository_url(full_name)
        with tempfile.TemporaryDirectory(prefix="devflow-eval-git-") as directory:
            env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}

            def git(*args):
                guard()
                return subprocess.run(
                    ["git", *args],
                    cwd=directory,
                    env=env,
                    capture_output=True,
                    timeout=80,
                    check=True,
                ).stdout

            git("init", "--bare", "--template=")
            git("fetch", "--no-tags", "--depth=1", f"https://github.com/{full_name}.git", commit)
            raw_archive = git("archive", "--format=tar", "--prefix=tree/", commit)
            if len(raw_archive) > 250 * 1024 * 1024:
                raise ValueError("固定提交归档超过评测读取上限")
            tree = {}
            for entry in git("ls-tree", "-r", "-z", commit).split(b"\0"):
                if entry:
                    metadata, path = entry.split(b"\t", 1)
                    tree["tree/" + path.decode("utf-8", "surrogateescape")] = metadata.rsplit(
                        b" ", 1
                    )[-1].decode()
            # git archive 会应用 export-subst。用对象库中的原始字节替换这些归档成员。
            buffer = BytesIO()
            with (
                tarfile.open(fileobj=BytesIO(raw_archive), mode="r:") as original,
                tarfile.open(fileobj=buffer, mode="w:gz") as restored,
            ):
                for entry in original:
                    guard()
                    if entry.isfile() and entry.name in tree:
                        raw = original.extractfile(entry).read()
                        if blob_hash(raw) != tree[entry.name]:
                            raw = git("cat-file", "blob", tree[entry.name])
                        entry.size = len(raw)
                        restored.addfile(entry, BytesIO(raw))
                    else:
                        restored.addfile(entry)
            return BytesIO(buffer.getvalue())


def freeze_snapshot(root, repo, commit, settings, store):
    path = snapshot_path(root, repo, commit)
    if path.exists():
        return
    for client_type in (GitHubClient, GitArchiveClient):
        try:
            rows, contents, coverage = collect(
                SimpleNamespace(full_name=repo, data_source="github"),
                commit,
                client_type(settings),
                settings,
                lambda: None,
            )
            break
        except (DomainError, OSError, HTTPException, subprocess.SubprocessError) as exc:
            if client_type is GitArchiveClient:
                code = exc.code if isinstance(exc, DomainError) else type(exc).__name__
                message = exc.message if isinstance(exc, DomainError) else "归档传输中断"
                seal(path, {"commit": commit, "error": code, "message": message})
                return
    files = {}
    for row in rows:
        raw = contents.get(row["path"])
        if raw is not None:
            files[row["path"]] = save_bytes(store, raw)
        row.update(
            content_sha256=files[row["path"]]["sha256"] if raw is not None else None,
            line_count=len(text_lines(raw)) if raw is not None else 0,
        )
    seal(
        path,
        {
            "repo": repo,
            "commit": commit,
            "policy": service.POLICY,
            "coverage": coverage,
            "manifest_sha256": service.digest(rows),
            "manifest": rows,
            "files": files,
        },
    )


def load_snapshot(root, repo, commit):
    snapshot = frozen_record(snapshot_path(root, repo, commit))
    if snapshot["commit"] != commit:
        raise ValueError(f"冻结快照提交不匹配：{repo}@{commit}")
    if "error" not in snapshot and (
        snapshot["repo"] != repo
        or snapshot["policy"] != service.POLICY
        or service.digest(snapshot["manifest"]) != snapshot["manifest_sha256"]
    ):
        raise ValueError(f"冻结快照清单不匹配：{repo}@{commit}")
    return snapshot


def freeze_case(root, case, settings, store):
    target = root / "cases" / (case["id"] + ".json")
    if target.exists():
        return
    repo = case["repo"]
    path = f"{repo_path(repo)}/pulls/{case['number']}"
    client = GitHubClient(settings)
    expected = (case["base"], case["head"])

    def versions(pr):
        return pr["base"]["sha"], pr["head"]["sha"]

    pr = client.get(path)
    if pr["base"]["repo"]["private"] or versions(pr) != expected:
        raise ValueError(f"{case['id']} 的 PR 版本和公开状态与索引不一致")
    comparison = client.get(f"{repo_path(repo)}/compare/{case['base']}...{case['head']}")
    merge_base = comparison["merge_base_commit"]["sha"]
    if merge_base == case["head"]:
        raise ValueError(f"{case['id']} 的 head 已包含在当前 base，请重新选择时点")
    files, limited = client.paginate(path + "/files")
    if versions(client.get(path)) != expected:
        raise ValueError(f"{case['id']} 的 PR 在冻结期间更新")
    compare_files = comparison.get("files", [])
    if len(compare_files) < 300 and {
        (f["filename"], f.get("previous_filename"), f.get("patch")) for f in files
    } != {(f["filename"], f.get("previous_filename"), f.get("patch")) for f in compare_files}:
        raise ValueError(f"{case['id']} 的 PR 文件列表和固定提交对比不一致")
    freeze_snapshot(root, repo, merge_base, settings, store)
    snapshots = {sha: load_snapshot(root, repo, sha) for sha in {*expected, merge_base}}
    captured_at = datetime.now(UTC).isoformat()
    payload = {
        "kind": "pull_request",
        "external_id": str(case["number"]),
        "base_sha": case["base"],
        "head_sha": case["head"],
        "merge_base_sha": merge_base,
        "captured_at": captured_at,
        "metadata": {"url": case["url"], "base_sha": case["base"], "head_sha": case["head"]},
        "warnings": [
            {"path": "pull-request-description", "code": "historical_revision_unverified"},
            {"path": "pull-request-discussion", "code": "excluded_from_review_inputs"},
        ],
        "coverage": [],
        "files_limited": limited or len(files) != pr["changed_files"],
        "related_ci": [],
    }
    sources = []

    def add(kind, path, version, raw):
        sources.append({"type": kind, "path": path, "version": version, **save_bytes(store, raw)})

    for changed in files:
        file_path = safe_path(changed["filename"])
        old_path = safe_path(changed.get("previous_filename", file_path))
        status = changed["status"]
        patch = changed.get("patch")
        complete = patch_complete(patch, changed["additions"], changed["deletions"])
        row = {"path": file_path, "previous_path": old_path, "status": status}
        row["patch_complete"] = complete
        payload["coverage"].append(row)
        if patch is not None:
            add("diff", file_path + ".diff", merge_base + ".." + case["head"], patch.encode())
        if not complete:
            payload["warnings"].append({"path": file_path, "code": "patch_missing_or_partial"})
        for sha, name, absent in (
            (merge_base, old_path, status == "added"),
            (case["head"], file_path, status == "removed"),
        ):
            if absent:
                continue
            evidence = snapshots[sha].get("files", {}).get(name)
            if evidence:
                sources.append({"type": "file", "path": name, "version": sha, **evidence})
            else:
                payload["warnings"].append({"path": name, "version": sha, "code": "file_missing"})
    try:
        runs, ci_limited = client.paginate(
            repo_path(repo) + "/actions/runs",
            key="workflow_runs",
            limit=10,
            params={"head_sha": case["head"]},
        )
        if ci_limited:
            payload["warnings"].append({"path": "related-ci", "code": "ci_list_partial"})
        for run in runs:
            if (
                run["head_sha"] == case["head"]
                and run["status"] == "completed"
                and run["updated_at"] <= captured_at
                and run["run_attempt"] == 1
            ):
                payload["related_ci"].append(
                    {k: run[k] for k in ("id", "name", "head_sha", "run_attempt", "conclusion")}
                )
        payload["warnings"].append(
            {
                "path": "related-ci",
                "code": "ci_logs_not_verified" if payload["related_ci"] else "same_head_ci_missing",
            }
        )
    except DomainError as exc:
        payload["warnings"].append({"path": "related-ci", "code": exc.code})
    payload["coverage_complete"] = (
        not payload["files_limited"]
        and all(row["patch_complete"] for row in payload["coverage"])
        and not any(row["code"] == "file_missing" for row in payload["warnings"])
    )
    add(
        "document",
        f"github/pull_request-{case['number']}.json",
        digest(payload),
        json.dumps(payload, ensure_ascii=False, indent=2).encode(),
    )
    seal(target, {"case": case, "payload": payload, "sources": sources})


def freeze(root, cases, settings):
    store = ArtifactStore(root / "blobs")
    with ThreadPoolExecutor(max_workers=5) as executor:
        for result in executor.map(
            lambda key: freeze_snapshot(root, *key, settings, store),
            dict.fromkeys(
                (case["repo"], case[side]) for case in cases for side in ("base", "head")
            ),
        ):
            assert result is None
    # Cases can share an off-branch merge base.
    for case in cases:
        freeze_case(root, case, settings, store)
        print(f"已冻结 {case['id']}", flush=True)


def captured(frozen, store):
    data = frozen["payload"]
    return Captured(
        data["kind"],
        data["external_id"],
        data,
        [(s["type"], s["path"], s["version"], load_bytes(store, s)) for s in frozen["sources"]],
    )


def checked_blobs(snapshot, store):
    for row in snapshot.get("manifest", ()):
        source = snapshot["files"].get(row["path"])
        raw = load_bytes(store, source) if source else None
        if (
            (source is None) != (row["content_sha256"] is None)
            or raw is not None
            and (
                sha256(raw).hexdigest() != row["content_sha256"]
                or blob_hash(raw) != row["blob_sha"]
                or len(raw) != row["size_bytes"]
                or len(text_lines(raw)) != row["line_count"]
            )
        ):
            raise ValueError(f"冻结文件与原提交清单不一致：{row['path']}")
        yield row, raw
