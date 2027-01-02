"""Real target-only execution and interruption evidence for the durable application plan."""

from __future__ import annotations

import hashlib
import json
import shutil
import subprocess
from typing import Any

import httpx
from connection_profile_probe import certificate
from gitferry.application_package import write_package
from gitferry.content_inventory import CONTENT_CLASSES, parse_inventory
from gitferry.git_bundle import create_git_bundle
from gitferry.package_archive import write_package_archive
from gitferry.package_inventory import attach_inventory
from support import (
    ADMIN,
    COMPOSE,
    PACKAGE,
    ROOT,
    TARGET_URL,
    USER_PASSWORD,
    WORK,
    ProbeFailure,
    api,
    docker_copy,
    docker_service_exec,
    run,
)

REPOSITORY = "application-plan-lab/selected"
REMOTE_ROOT = "/state/application-plans"
ASSERTIONS = frozenset(
    {
        "structure_bundle_and_metadata_confirmed",
        "distinct_native_authors",
        "parent_mapping_confirmed",
        "target_only_context",
        "application_package_bundle_received_and_used",
        "portable_metadata_confirmed",
        "label_assignment_uses_mapped_label",
        "attachment_parent_and_bytes_confirmed",
        "release_author_and_asset_confirmed",
        "metadata_update_same_ids_and_timestamps",
        "metadata_update_replay_no_writes",
        "label_and_release_collisions_blocked",
        "release_tag_target_collision_blocked",
        "metadata_omission_no_deletion",
        "metadata_drift_blocks_overwrite",
        "confirmed_restart_no_duplicates",
        "cancel_structure_resume_same_plan_and_push_bundle_once",
        "target_stage_hard_stops_reuse_confirmed_operations",
        "cancel_after_confirmed_write_restart_resume_no_repeat",
        "interrupted_write_unknown_parent_blocks_child_without_duplicate",
        "confirmed_repackage_no_duplicates",
        "crash_remote_post_accepted",
        "crash_restart_outcome_unknown",
        "crash_no_second_post",
        "lost_remote_post_accepted",
        "lost_restart_outcome_unknown",
        "lost_no_second_post",
        "asset_lost_remote_post_accepted",
        "asset_lost_restart_outcome_unknown",
        "asset_lost_no_second_post",
        "asset_lost_repackage_still_blocked",
        "asset_candidate_without_receipt_stays_unknown_without_post",
        "supported_metadata_creates_restart_and_reconcile_without_repeat",
        "new_packaging_cannot_bypass_unknown",
        "explicit_resolution_rejects_wrong_parent_author_and_content",
        "explicit_resolution_then_restart_confirms_without_post",
        "control_repository_unchanged",
        "credentials_absent_from_state_and_report",
        "source_catalog_lists_real_organization_and_repository_without_writes",
        "backup_restore_preserves_real_plan_state_and_replay_has_no_writes",
    }
)

ISSUE_ASSET = b"portable issue attachment\n"
RELEASE_ASSET = b"portable release asset\n"


def _observation(content_class: str) -> dict[str, Any]:
    objects: list[dict[str, Any]] = []
    if content_class == "git_refs":
        objects = [
            {
                "key": "refs/heads/main",
                "namespace": "git-ref",
                "facts": {"ref": "refs/heads/main", "sha": "0" * 40},
            }
        ]
    elif content_class == "organizations":
        objects = [
            {
                "key": "50",
                "native_id": "50",
                "namespace": "organization-id",
                "facts": {"name": "application-plan-lab"},
            }
        ]
    elif content_class == "issues":
        objects = [
            {
                "key": "53",
                "native_id": "53",
                "namespace": "global-issue-id",
                "issue_index": "1",
                "author": {"account_id": "11", "login": "issue-author"},
                "facts": {
                    "title": "Application plan",
                    "body": "Issue body",
                    "state": "open",
                    "created_at": "2026-01-01T00:00:00Z",
                    "updated_at": "2026-01-01T00:00:00Z",
                },
            }
        ]
    elif content_class == "labels":
        objects = [
            {
                "key": "57",
                "native_id": "57",
                "namespace": "label-id",
                "facts": {
                    "name": "portable-priority",
                    "color": "336699",
                    "description": "Portable synthetic label",
                },
            }
        ]
    elif content_class == "attachments":
        objects = [
            {
                "key": "59",
                "native_id": "59",
                "namespace": "attachment-id",
                "parent": {"content_class": "issues", "key": "53"},
                "facts": {
                    "uuid": "source-issue-asset",
                    "name": "issue-proof.txt",
                    "created_at": "2026-01-01T00:00:00Z",
                },
                "size_bytes": len(ISSUE_ASSET),
            }
        ]
    elif content_class == "releases":
        objects = [
            {
                "key": "58",
                "native_id": "58",
                "namespace": "release-id",
                "author": {"account_id": "11", "login": "issue-author"},
                "facts": {
                    "tag_name": "portable-v1",
                    "target_commitish": "main",
                    "name": "Portable release",
                    "body": "Portable release notes",
                    "draft": False,
                    "prerelease": False,
                    "created_at": "2026-01-01T00:00:00Z",
                    "published_at": "2026-01-01T00:00:00Z",
                },
            }
        ]
    elif content_class == "release_assets":
        objects = [
            {
                "key": "60",
                "native_id": "60",
                "namespace": "release-asset-id",
                "parent": {"content_class": "releases", "key": "58"},
                "facts": {
                    "uuid": "source-release-asset",
                    "name": "release-proof.txt",
                    "created_at": "2026-01-01T00:00:00Z",
                },
                "size_bytes": len(RELEASE_ASSET),
            }
        ]
    requested = content_class in {
        "git_refs",
        "organizations",
        "teams",
        "permissions",
        "issues",
        "comments",
        "labels",
        "attachments",
        "releases",
        "release_assets",
    }
    return {
        "content_class": content_class,
        "status": "observed" if requested else "excluded",
        "count": len(objects) if requested else None,
        "objects": objects if requested else [],
        "reason": "" if requested else "Not selected for this bounded package",
        "limitations": [],
    }


def _portable_content() -> list[dict[str, Any]]:
    def origin(kind: str, identifier: str) -> dict[str, str]:
        return {
            "instance_key": "source",
            "repository": REPOSITORY,
            "object_type": kind,
            "global_id": identifier,
        }

    return [
        {
            "kind": "label",
            "origin": origin("label", "57"),
            "repository": REPOSITORY,
            "source_native_id": "57",
            "values": {
                "name": "portable-priority",
                "color": "336699",
                "description": "Portable synthetic label",
            },
        },
        {
            "kind": "release",
            "origin": origin("release", "58"),
            "repository": REPOSITORY,
            "source_native_id": "58",
            "author": {
                "realm_key": "synthetic-source",
                "login": "issue-author",
                "external_id": "source-issue-author",
                "ou_path": "OU=Source",
            },
            "values": {
                "tag_name": "portable-v1",
                "target_commitish": "main",
                "name": "Portable release",
                "body": "Portable release notes",
                "draft": False,
                "prerelease": False,
            },
            "source_created_at": "2026-01-01T00:00:00Z",
            "source_published_at": "2026-01-01T00:00:00Z",
        },
        {
            "kind": "attachment",
            "origin": origin("attachment", "59"),
            "repository": REPOSITORY,
            "source_native_id": "59",
            "parent_origin": origin("issue", "53"),
            "name": "issue-proof.txt",
            "media_type": "text/plain",
            "source_created_at": "2026-01-01T00:00:00Z",
            "file": {
                "path": "assets/issue-proof.txt",
                "size": len(ISSUE_ASSET),
                "sha256": hashlib.sha256(ISSUE_ASSET).hexdigest(),
            },
        },
        {
            "kind": "release_asset",
            "origin": origin("release_asset", "60"),
            "repository": REPOSITORY,
            "source_native_id": "60",
            "parent_origin": origin("release", "58"),
            "name": "release-proof.txt",
            "media_type": "text/plain",
            "source_created_at": "2026-01-01T00:00:00Z",
            "file": {
                "path": "assets/release-proof.txt",
                "size": len(RELEASE_ASSET),
                "sha256": hashlib.sha256(RELEASE_ASSET).hexdigest(),
            },
        },
    ]


def worker(
    mode: str,
    case: str = "initial",
    expected: int = 0,
    *,
    target_object_id: str | None = None,
    target_issue_index: int | None = None,
    cancel_after: str | None = None,
) -> dict[str, Any]:
    command = ["python", "/probe/plan_worker.py", mode, "--case", case]
    if target_object_id is not None:
        command.extend(["--target-object-id", target_object_id])
    if target_issue_index is not None:
        command.extend(["--target-issue-index", str(target_issue_index)])
    if cancel_after is not None:
        command.extend(["--cancel-after", cancel_after])
    result = docker_service_exec(
        "gitferry-b",
        command,
        check=False,
        timeout=90,
    )
    if result.returncode != expected:
        raise ProbeFailure(
            f"Application plan worker {mode} exited {result.returncode}; expected {expected}"
        )
    if expected:
        return {}
    return json.loads(result.stdout)


def events() -> list[dict[str, Any]]:
    value = docker_service_exec("gitferry-b", ["cat", REMOTE_ROOT + "/remote-events.jsonl"])
    return [json.loads(line) for line in value.stdout.splitlines()]


def write_events() -> list[dict[str, Any]]:
    return [
        event
        for event in events()
        if event["method"] not in ("GET", "HEAD") and not event["path"].endswith("/git-upload-pack")
    ]


def interrupt_application_container(
    case: str, *, boundary: str = "interrupt-parent"
) -> dict[str, Any]:
    """Kill only the owned application container at an exact journal boundary."""
    app_id = run([*COMPOSE, "ps", "-q", "gitferry-b"]).stdout.strip()
    target_id = run([*COMPOSE, "ps", "-q", "target"]).stdout.strip()
    if not app_id or not target_id:
        raise ProbeFailure("isolated application or target container is missing")

    def started(container: str) -> str:
        return run(["docker", "inspect", "--format", "{{.State.StartedAt}}", container]).stdout

    app_before, target_before = started(app_id), started(target_id)
    command = [
        *COMPOSE,
        "exec",
        "-T",
        "gitferry-b",
        "python",
        "/probe/plan_worker.py",
        "interrupt-parent" if boundary == "interrupt-parent" else "resume",
        "--case",
        case,
    ]
    if boundary != "interrupt-parent":
        command.extend(["--pause-at", boundary])
    marker = f"{REMOTE_ROOT}/{boundary.replace(':', '-')}.boundary"
    with subprocess.Popen(command, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as child:
        try:
            checkpoint = docker_service_exec(
                "gitferry-b",
                ["sh", "-c", f"until test -s {marker}; do sleep .2; done"],
                timeout=35,
            )
            if checkpoint.returncode or child.poll() is not None:
                raise ProbeFailure("application did not stay alive at the accepted-write boundary")
            run([*COMPOSE, "kill", "-s", "SIGKILL", "gitferry-b"], timeout=20)
            exit_code = child.wait(timeout=15)
        finally:
            if child.poll() is None:
                child.kill()
    run([*COMPOSE, "start", "gitferry-b"], timeout=30)
    return {
        "checkpoint": json.loads(docker_service_exec("gitferry-b", ["cat", marker]).stdout),
        "application_restarted": app_before != started(app_id),
        "gitea_kept_running": target_before == started(target_id),
        "process_exit_code": exit_code,
    }


def target_stage_stops() -> dict[str, Any]:
    boundaries = {
        "before:create_repository": f"/api/v1/orgs/{REPOSITORY.split('/')[0]}/repos",
        "before:push_git_bundle": f"/{REPOSITORY}.git/git-receive-pack",
        "confirmed:push_git_bundle": f"/{REPOSITORY}.git/git-receive-pack",
        "before:create_issue": f"/api/v1/repos/{REPOSITORY}/issues",
        "confirmed:create_comment": f"/api/v1/repos/{REPOSITORY}/issues/1/comments",
    }
    results = {}
    for boundary, path in boundaries.items():
        result = interrupt_application_container("initial", boundary=boundary)
        results[boundary] = {
            **result,
            "path": path,
            "requests_at_stop": sum(event["path"] == path for event in write_events()),
        }
    return results


def qualify_metadata_create_recovery() -> dict[str, Any]:
    """Qualify remaining create operations at their real HTTP and process boundaries."""
    repository_path = f"/repos/{REPOSITORY}"
    releases = api(TARGET_URL, "GET", f"{repository_path}/releases")
    release = next(item for item in releases if item["tag_name"] == "portable-v1")
    original_comment = next(
        item for item in comments() if item["body"] == "Fähre 🚢\n**Kommentar**"
    )
    cases = {
        "issue": ("create_issue", "issues", ("crash", "lost")),
        "label": ("create_label", "labels", ("crash", "lost")),
        "release": ("create_release", "releases", ("crash", "lost")),
        "attachment": ("upload_attachment", "issues/1/assets", ("crash",)),
        "comment_attachment": (
            "upload_attachment",
            f"issues/comments/{original_comment['id']}/assets",
            ("crash", "lost"),
        ),
        "release_asset": (
            "upload_release_asset",
            f"releases/{release['id']}/assets",
            ("crash", "lost"),
        ),
    }
    evidence = {}
    for kind, (operation_type, suffix, modes) in cases.items():
        path = f"{repository_path}/{suffix}"
        for fault in modes:
            case = f"{kind}-{fault}"
            original = api(TARGET_URL, "GET", path)
            previous_ids = {item["id"] for item in original}
            before = len(events())
            exit_code = 91 if fault == "crash" else 0
            interrupted = worker("interrupt-create", case, exit_code)
            accepted = events()[before:]
            current = api(TARGET_URL, "GET", path)
            added = [item for item in current if item["id"] not in previous_ids]
            if (
                len(added) != 1
                or len(current) != len(original) + 1
                or len(accepted) != 1
                or accepted[0]
                != {
                    "method": "POST",
                    "path": f"/api/v1{path}",
                    "status": 201,
                    **({"response_dropped": True} if fault == "lost" else {}),
                }
            ):
                raise ProbeFailure(f"{case}: expected exactly one accepted create and native ID")
            restarted = worker("resume", case)["plan"]
            step = restarted["operations"][0]
            halted = (
                restarted["status"] == "blocked"
                and step["operation_type"] == operation_type
                and step["status"] == "outcome_unknown"
                and step["target_global_id"] is None
                and (fault == "crash" or interrupted["plan"]["status"] == "blocked")
            )
            if not halted or not worker("repackage", case)["blocked"]:
                raise ProbeFailure(f"{case}: restart or new plan round bypassed uncertainty")

            decoy_objects = original or api(TARGET_URL, "GET", f"{repository_path}/issues/1/assets")
            decoy, selected = decoy_objects[0], added[0]
            invalid = worker(
                "resolve",
                case,
                target_object_id=str(decoy["id"]),
                target_issue_index=decoy["number"] if kind == "issue" else None,
            )
            if (
                not invalid.get("rejected")
                or invalid["plan"]["operations"][0]["status"] != "outcome_unknown"
            ):
                raise ProbeFailure(f"{case}: accepted another native object")
            attempted = worker(
                "resolve",
                case,
                target_object_id=str(selected["id"]),
                target_issue_index=selected["number"] if kind == "issue" else None,
            )
            replayed = worker("resume", case)["plan"]
            final = api(TARGET_URL, "GET", path)
            final_status = "outcome_unknown" if fault == "lost" else "confirmed"
            remote_id = None if fault == "lost" else str(selected["id"])
            if (
                bool(attempted.get("rejected")) != (fault == "lost")
                or attempted["plan"]["operations"][0]["status"] != final_status
                or replayed["operations"][0]["status"] != final_status
                or replayed["operations"][0]["target_global_id"] != remote_id
                or len(events()) != before + 1
                or {item["id"] for item in final} != previous_ids | {selected["id"]}
            ):
                raise ProbeFailure(f"{case}: explicit resolution or replay changed remote effects")
            evidence[case] = {
                "worker_exit": exit_code,
                "accepted_remote_write": accepted[0],
                "unknown_after_restart": halted,
                "new_round_blocked": True,
                "wrong_native_id_rejected": True,
                "candidate_rejected_without_receipt": bool(attempted.get("rejected")),
                "target_native_id": str(selected["id"]),
                "http_writes_total": len(events()) - before,
                "final_operation_status": replayed["operations"][0]["status"],
            }
    return evidence


def comments() -> list[dict[str, Any]]:
    return api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues/1/comments")


def run_application_plan_probe() -> dict[str, Any]:
    package_root = WORK / "application-package"
    package_root.mkdir()
    (package_root / "assets").mkdir()
    (package_root / "assets/issue-proof.txt").write_bytes(ISSUE_ASSET)
    (package_root / "assets/release-proof.txt").write_bytes(RELEASE_ASSET)
    seed = WORK / "application-plan-seed"
    shutil.copytree(WORK / "permission-seed", seed)
    git = shutil.which("git")
    if git is None:
        raise ProbeFailure("git is required for the application-plan fixture")
    wrong_target = subprocess.check_output(
        [git, "-C", str(seed), "rev-parse", "HEAD"], text=True
    ).strip()
    (seed / "second-commit.txt").write_text("second synthetic commit\n")
    subprocess.run([git, "-C", str(seed), "add", "second-commit.txt"], check=True)
    subprocess.run(
        [git, "-C", str(seed), "commit", "-m", "Add second synthetic commit"],
        check=True,
        capture_output=True,
    )
    bundle = create_git_bundle(seed, package_root, "bundles/selected.bundle")
    package_document = json.loads((ROOT / "examples/application-package.v1.json").read_text())
    package_document["sender"] = {
        "instance_key": "source",
        "installation_marker": "source-plan-install",
    }
    package_document["recipient"] = {
        "instance_key": "target",
        "installation_marker": "target-plan-install",
    }
    selected = package_document["repositories"][0]
    selected["repository"] = REPOSITORY
    selected["organization"]["name"] = "application-plan-lab"
    selected["bundle"] = {"path": bundle.member, "size": bundle.size, "sha256": bundle.sha256}
    selected["lfs"] = None
    selected["wiki"] = None
    package_document["realms"] = [
        {
            "realm_key": "synthetic-source",
            "kind": "external",
            "description": "Synthetic source directory",
        }
    ]
    requested_classes = {
        "git_refs",
        "organizations",
        "teams",
        "permissions",
        "issues",
        "comments",
        "labels",
        "attachments",
        "releases",
        "release_assets",
    }
    inventory = parse_inventory(
        {
            "format": "gitferry.content-inventory",
            "schema_version": 3,
            "comparison_version": 3,
            "snapshot_id": "application-plan-v4",
            "created_at": "2026-01-01T00:00:00Z",
            "source_instance_key": "source",
            "source_installation_marker": "source-plan-install",
            "gitea_version": "28.4.0",
            "deletion_semantics": "absence-does-not-delete",
            "repositories": [
                {
                    "repository": REPOSITORY,
                    "native_id": "51",
                    "requested_classes": sorted(requested_classes),
                    "classes": [_observation(name) for name in CONTENT_CLASSES],
                    "git_size_estimate_bytes": bundle.size,
                    "size_assumptions": [],
                }
            ],
        }
    )
    attach_inventory(
        package_root,
        package_document,
        inventory,
        {
            "repositories": [
                {
                    "repository": REPOSITORY,
                    "global_id": "51",
                    "organization": {"global_id": "50"},
                    "teams": [],
                }
            ]
        },
        include_members=False,
        include_labels=True,
        include_attachments=True,
        include_releases=True,
        include_release_assets=True,
    )
    package_document["content"] = _portable_content()
    package_document["label_assignments"] = [
        {
            "repository": REPOSITORY,
            "issue_origin": {
                "instance_key": "source",
                "repository": REPOSITORY,
                "object_type": "issue",
                "global_id": "53",
            },
            "label_origins": [
                {
                    "instance_key": "source",
                    "repository": REPOSITORY,
                    "object_type": "label",
                    "global_id": "57",
                }
            ],
        }
    ]
    package_artifact = write_package(package_root, package_document)
    write_package_archive(package_root, PACKAGE / "application-plan.zip")
    directory = WORK / "application-plan-tls"
    directory.mkdir()
    cert, key = certificate(directory, "trusted")
    docker_service_exec("gitferry-b", ["mkdir", "-p", REMOTE_ROOT])
    docker_copy(cert, "gitferry-b:" + REMOTE_ROOT + "/trusted.pem")
    docker_copy(key, "gitferry-b:" + REMOTE_ROOT + "/trusted.key")
    control = api(TARGET_URL, "GET", "/repos/access-lab/control-private")
    stopped_plan = worker("initial", cancel_after="create_organization")["plan"]
    stopped_writes = write_events()
    stage_stops = target_stage_stops()
    first = worker("resume")
    plan = first["plan"]
    if plan["status"] != "confirmed":
        # The plan stores only non-secret intents; retain useful bounded diagnostics.
        (WORK / "application-plan-failure.json").write_text(json.dumps(plan, indent=2))
        raise ProbeFailure(
            "Application plan did not confirm; inspect application-plan-failure.json"
        )
    confirmed_steps = {step["operation_id"]: step for step in plan["operations"]}
    resumed_writes = write_events()
    for stop in stage_stops.values():
        operation = confirmed_steps[stop["checkpoint"]["operation_id"]]
        stop["status_after_resume"] = operation["status"]
        stop["target_global_id_after_resume"] = operation["target_global_id"]
        stop["requests_after_resume"] = sum(
            event["path"] == stop["path"] for event in resumed_writes
        )
    issue = api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues/1")
    initial_comments = comments()
    labels = api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/labels")
    target_label = next(value for value in labels if value["name"] == "portable-priority")
    release = api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/releases/tags/portable-v1")
    issue_assets = api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues/1/assets")
    release_assets = api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/releases/{release['id']}/assets")
    assertions = {
        "target_stage_hard_stops_reuse_confirmed_operations": all(
            proof["application_restarted"]
            and proof["gitea_kept_running"]
            and proof["process_exit_code"] == 137
            and proof["requests_at_stop"] == int(boundary.startswith("confirmed:"))
            and proof["checkpoint"]["status"]
            in (
                {"confirmed"}
                if boundary.startswith("confirmed:")
                else {"prepared", "blocked_parent"}
            )
            and proof["status_after_resume"] == "confirmed"
            and proof["checkpoint"]["plan_id"] == plan["plan_id"]
            and proof["checkpoint"]["plan_digest"] == plan["digest"]
            and (
                not boundary.startswith("confirmed:")
                or proof["checkpoint"]["target_global_id"] == proof["target_global_id_after_resume"]
            )
            and proof["requests_after_resume"] == 1
            for boundary, proof in stage_stops.items()
        )
        and len(stage_stops) == 5,
        "cancel_structure_resume_same_plan_and_push_bundle_once": (
            stopped_plan["status"] == "cancelled"
            and stopped_plan["plan_id"] == plan["plan_id"]
            and stopped_plan["digest"] == plan["digest"]
            and sum(
                step["operation_type"] == "create_organization" and step["status"] == "confirmed"
                for step in stopped_plan["operations"]
            )
            == 1
            and [(event["method"], event["path"]) for event in stopped_writes]
            == [("POST", "/api/v1/orgs")]
            and [event["path"] for event in write_events() if event["path"] == "/api/v1/orgs"]
            == ["/api/v1/orgs"]
            and sum(event["path"].endswith("/git-receive-pack") for event in write_events()) == 1
        ),
        "structure_bundle_and_metadata_confirmed": all(
            step["status"] == "confirmed" for step in plan["operations"]
        )
        and any(step["operation_type"] == "push_git_bundle" for step in plan["operations"]),
        "distinct_native_authors": issue["user"]["login"] == "issue-author"
        and len(initial_comments) == 1
        and initial_comments[0]["user"]["login"] == "comment-author",
        "parent_mapping_confirmed": len(initial_comments) == 1
        and initial_comments[0]["issue_url"].endswith("/1"),
        "target_only_context": first["isolated"] is True,
        "application_package_bundle_received_and_used": (
            first["package_digest"] == package_artifact.digest_sha256
            and first["isolated"] is True
            and any(
                step["operation_type"] == "push_git_bundle" and step["status"] == "confirmed"
                for step in plan["operations"]
            )
        ),
        "portable_metadata_confirmed": all(
            any(
                step["operation_type"] == kind and step["status"] == "confirmed"
                for step in plan["operations"]
            )
            for kind in (
                "create_label",
                "create_release",
                "upload_attachment",
                "upload_release_asset",
            )
        ),
        "label_assignment_uses_mapped_label": len(issue["labels"]) == 1
        and issue["labels"][0]["name"] == "portable-priority"
        and any(value["id"] == issue["labels"][0]["id"] for value in labels),
        "attachment_parent_and_bytes_confirmed": len(issue_assets) == 1
        and issue_assets[0]["name"] == "issue-proof.txt"
        and httpx.get(
            f"{TARGET_URL}/attachments/{issue_assets[0]['uuid']}", auth=ADMIN, timeout=15
        ).content
        == ISSUE_ASSET,
        "release_author_and_asset_confirmed": release["author"]["login"] == "issue-author"
        and len(release_assets) == 1
        and release_assets[0]["name"] == "release-proof.txt"
        and httpx.get(
            f"{TARGET_URL}/attachments/{release_assets[0]['uuid']}", auth=ADMIN, timeout=15
        ).content
        == RELEASE_ASSET,
    }
    details: dict[str, Any] = {
        "target_stage_stops": stage_stops,
        "target_stage_resumed_plan": {"plan_id": plan["plan_id"], "digest": plan["digest"]},
        "provisioning_restart": {
            "plan_id": stopped_plan["plan_id"],
            "stopped_status": stopped_plan["status"],
            "resumed_status": plan["status"],
            "writes_at_stop": stopped_writes,
        },
    }
    before = events()
    catalog = worker("browse")
    assertions["source_catalog_lists_real_organization_and_repository_without_writes"] = (
        any(item["name"] == "application-plan-lab" for item in catalog["organizations"]["entries"])
        and any(item["repository"] == REPOSITORY for item in catalog["repositories"]["entries"])
        and catalog["repositories"]["inventory_complete"] is False
        and events() == before
    )
    replay = worker("replay")
    assertions["confirmed_restart_no_duplicates"] = (
        replay["plan"]["status"] == "confirmed"
        and events() == before
        and comments() == initial_comments
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/labels")) == len(labels)
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/releases")) == 1
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues/1/assets")) == 1
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/releases/{release['id']}/assets")) == 1
    )
    cancel_case = "cancel-safe"
    cancel_before = events()
    cancel_writes_before = write_events()
    cancel_issue_ids = {
        item["id"] for item in api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues")
    }
    cancelled = worker("cancel-after-write", cancel_case)["plan"]
    cancel_after_first_write = events()
    cancel_writes_after_first = write_events()
    cancelled_issue = next(
        item
        for item in api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues")
        if item["id"] not in cancel_issue_ids
    )
    confirmed_at_cancel = next(
        step for step in cancelled["operations"] if step["operation_type"] == "create_issue"
    )
    no_comment_during_cancel = not any(
        event["method"] == "POST"
        and event["path"].endswith(f"/issues/{cancelled_issue['number']}/comments")
        for event in cancel_after_first_write[len(cancel_before) :]
    )
    resumed_cancel = worker("resume", cancel_case)["plan"]
    cancel_writes_after_resume = write_events()
    cancel_comments = [
        item
        for item in api(
            TARGET_URL,
            "GET",
            f"/repos/{REPOSITORY}/issues/{cancelled_issue['number']}/comments",
        )
        if item["body"] == "boundary-proof-cancel"
    ]
    assertions["cancel_after_confirmed_write_restart_resume_no_repeat"] = (
        cancelled["status"] == "cancelled"
        and confirmed_at_cancel["status"] == "confirmed"
        and confirmed_at_cancel["target_global_id"] == str(cancelled_issue["id"])
        and no_comment_during_cancel
        and resumed_cancel["status"] == "confirmed"
        and next(
            step
            for step in resumed_cancel["operations"]
            if step["operation_type"] == "create_issue"
        )["target_global_id"]
        == str(cancelled_issue["id"])
        and len(cancel_comments) == 1
        and len(cancel_writes_after_first) == len(cancel_writes_before) + 1
        and len(cancel_writes_after_resume) == len(cancel_writes_after_first) + 1
        and sum(
            event["method"] == "POST" and event["path"] == f"/api/v1/repos/{REPOSITORY}/issues"
            for event in cancel_writes_after_resume[len(cancel_writes_before) :]
        )
        == 1
        and sum(
            event["method"] == "POST"
            and event["path"].endswith(f"/issues/{cancelled_issue['number']}/comments")
            for event in cancel_writes_after_resume[len(cancel_writes_before) :]
        )
        == 1
    )
    details["cancel_restart"] = {
        "cancelled_plan_status": cancelled["status"],
        "resumed_plan_status": resumed_cancel["status"],
        "confirmed_issue_id": str(cancelled_issue["id"]),
        "issue_create_write_count": sum(
            event["method"] == "POST" and event["path"] == f"/api/v1/repos/{REPOSITORY}/issues"
            for event in cancel_writes_after_resume[len(cancel_writes_before) :]
        ),
        "comment_create_write_count": sum(
            event["method"] == "POST"
            and event["path"].endswith(f"/issues/{cancelled_issue['number']}/comments")
            for event in cancel_writes_after_resume[len(cancel_writes_before) :]
        ),
        "final_comment_ids": [str(item["id"]) for item in cancel_comments],
    }
    interrupted_parent_case = "interrupted-parent"
    issue_ids_before_interrupt = {
        item["id"] for item in api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues")
    }
    writes_before_interrupt = write_events()
    interruption = interrupt_application_container(interrupted_parent_case)
    writes_after_interrupt = write_events()
    interrupted_issue = next(
        item
        for item in api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues")
        if item["id"] not in issue_ids_before_interrupt
    )
    interrupted_restart = worker("resume", interrupted_parent_case)["plan"]
    unknown_parent = next(
        step for step in interrupted_restart["operations"] if step["status"] == "outcome_unknown"
    )
    blocked_child = next(
        step for step in interrupted_restart["operations"] if step["status"] == "blocked_parent"
    )
    writes_after_interrupted_restart = write_events()
    assertions["interrupted_write_unknown_parent_blocks_child_without_duplicate"] = (
        interrupted_restart["status"] == "blocked"
        and interruption["application_restarted"]
        and interruption["gitea_kept_running"]
        and interruption["process_exit_code"] != 0
        and unknown_parent["operation_type"] == "create_issue"
        and unknown_parent["target_global_id"] is None
        and blocked_child["operation_type"] == "create_comment"
        and unknown_parent["operation_id"]
        in interrupted_restart["document"]["dependencies"][blocked_child["operation_id"]]
        and len(writes_after_interrupt) == len(writes_before_interrupt) + 1
        and writes_after_interrupt[-1]["method"] == "POST"
        and writes_after_interrupt[-1]["path"] == f"/api/v1/repos/{REPOSITORY}/issues"
        and interrupted_issue["title"] == "Boundary proof interrupted"
        and writes_after_interrupted_restart == writes_after_interrupt
        and api(
            TARGET_URL,
            "GET",
            f"/repos/{REPOSITORY}/issues/{interrupted_issue['number']}/comments",
        )
        == []
    )
    details["interrupted_parent"] = {
        **interruption,
        "remote_issue_id": str(interrupted_issue["id"]),
        "parent_status": unknown_parent["status"],
        "child_status": blocked_child["status"],
        "remote_writes_before_restart": len(writes_after_interrupt) - len(writes_before_interrupt),
        "remote_writes_during_restart": len(writes_after_interrupted_restart)
        - len(writes_after_interrupt),
    }
    before_repackage_writes = write_events()
    repackaged = worker("confirmed-repackage")
    repackage_writes = write_events()[len(before_repackage_writes) :]
    assertions["confirmed_repackage_no_duplicates"] = (
        repackaged["plan"]["status"] == "confirmed"
        # A newly admitted package is preflighted against live Gitea again, but
        # stable origins must reuse confirmed operations without another write.
        and not repackage_writes
        and comments() == initial_comments
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/labels")) == len(labels)
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/releases")) == 1
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues/1/assets")) == 1
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/releases/{release['id']}/assets")) == 1
    )
    details["confirmed_repackage"] = {
        "plan_status": repackaged["plan"]["status"],
        "plan_reason": repackaged["plan"].get("reason"),
        "operations": [
            {
                "operation_type": item["operation_type"],
                "status": item["status"],
            }
            for item in repackaged["plan"]["operations"]
        ],
        "new_write_events": repackage_writes,
    }
    before_update = events()
    update = worker("metadata-update", "metadata-update")
    updated_labels = api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/labels")
    updated_label = next(value for value in updated_labels if value["name"] == "portable-priority")
    updated_release = api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/releases/tags/portable-v1")
    updated_issue = api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues/1")
    assertions["metadata_update_same_ids_and_timestamps"] = (
        update["plan"]["status"] == "confirmed"
        and updated_label["id"] == target_label["id"]
        and updated_label["color"].lower() == "224466"
        and updated_label["description"] == "Portable label updated on target"
        and updated_release["id"] == release["id"]
        and updated_release["name"] == "Portable release updated"
        and updated_release["body"] == "Updated release notes"
        and updated_release["author"] == release["author"]
        and updated_release["created_at"] == release["created_at"]
        and updated_issue["labels"][0]["id"] == target_label["id"]
        and len(events()) == len(before_update) + 2
    )
    after_update = events()
    update_replay = worker("resume", "metadata-update")
    assertions["metadata_update_replay_no_writes"] = (
        update_replay["plan"]["status"] == "confirmed" and events() == after_update
    )
    api(
        TARGET_URL,
        "POST",
        f"/repos/{REPOSITORY}/tags",
        json_body={"tag_name": "wrong-target", "target": wrong_target},
    )
    before_collisions = events()
    label_collision = worker("label-collision", "label-collision")
    release_collision = worker("release-collision", "release-collision")
    assertions["label_and_release_collisions_blocked"] = (
        label_collision["plan"]["status"] == "blocked"
        and release_collision["plan"]["status"] == "blocked"
        and events() == before_collisions
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/labels")) == len(labels)
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/releases")) == 1
    )
    target_collision = worker("release-target-collision", "release-target-collision")
    target_update = worker("release-target-update", "release-target-update")
    assertions["release_tag_target_collision_blocked"] = (
        target_collision["plan"]["status"] == "blocked"
        and target_update["plan"]["status"] == "blocked"
        and events() == before_collisions
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/releases")) == 1
    )
    omission = worker("metadata-omission", "metadata-omission")
    assertions["metadata_omission_no_deletion"] = (
        omission["plan"]["status"] == "confirmed"
        and events() == before_collisions
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/labels")) == len(labels)
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/releases")) == 1
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues/1/assets")) == 1
        and len(
            api(
                TARGET_URL,
                "GET",
                f"/repos/{REPOSITORY}/releases/{release['id']}/assets",
            )
        )
        == 1
    )
    before_drift = events()
    drift = worker("metadata-drift", "metadata-drift")
    drift_events = events()[len(before_drift) :]
    drifted_label = next(
        value
        for value in api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/labels")
        if value["id"] == target_label["id"]
    )
    assertions["metadata_drift_blocks_overwrite"] = (
        drift["plan"]["status"] == "blocked"
        and not drift_events
        and drifted_label["description"] == "Foreign drift"
        and drifted_label["color"].lower() == "778899"
    )
    if not assertions["metadata_drift_blocks_overwrite"]:
        raise ProbeFailure(
            "Metadata drift evidence differed: "
            + json.dumps(
                {
                    "plan_status": drift["plan"]["status"],
                    "plan_reason": drift["plan"].get("reason"),
                    "writes": drift_events,
                    "label": {
                        "id": drifted_label.get("id"),
                        "color": drifted_label.get("color"),
                        "description": drifted_label.get("description"),
                    },
                },
                sort_keys=True,
            )
        )
    for case, expected in (("crash", 91), ("lost", 0)):
        before = events()
        count = len(comments())
        interrupted = worker(case, case, expected)
        accepted = events()[len(before) :]
        assertions[case + "_remote_post_accepted"] = (
            len(accepted) == 1
            and accepted[0]["method"] == "POST"
            and accepted[0]["status"] == 201
            and len(comments()) == count + 1
        )
        after = events()
        resumed = worker("resume", case)
        resumed_operations = resumed["plan"]["operations"]
        states = [step["status"] for step in resumed_operations]
        unknown_steps = [step for step in resumed_operations if step["status"] == "outcome_unknown"]
        assertions[case + "_restart_outcome_unknown"] = (
            resumed["plan"]["status"] == "blocked"
            and len(unknown_steps) == 1
            and unknown_steps[0]["operation_type"] == "create_comment"
            and all(status in {"confirmed", "outcome_unknown"} for status in states)
        )
        assertions[case + "_no_second_post"] = events() == after and len(comments()) == count + 1
        repackaged = worker("repackage", case)
        if case == "lost":
            exact = next(comment for comment in comments() if comment["body"] == "lost comment")
            exact_attempt = worker("resolve", case, target_object_id=str(exact["id"]))
            assertions["lost_no_second_post"] = (
                assertions["lost_no_second_post"]
                and exact_attempt.get("rejected") is True
                and exact_attempt["plan"]["operations"][0]["status"] == "outcome_unknown"
                and events() == after
            )
        assertions["new_packaging_cannot_bypass_unknown"] = (
            assertions.get("new_packaging_cannot_bypass_unknown", True)
            and repackaged["blocked"]
            and events() == after
        )
        details[case] = {
            "remote": accepted,
            "worker_exit": expected,
            "restart_plan_status": resumed["plan"]["status"],
            "operation_statuses": states,
            "interrupted_status": interrupted.get("plan", {}).get(
                "status", "process exited before confirmation"
            ),
        }
    before = events()
    issue_asset_count = len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues/1/assets"))
    interrupted_asset = worker("asset-lost", "asset-lost")
    accepted_asset = events()[len(before) :]
    live_assets = api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues/1/assets")
    assertions["asset_lost_remote_post_accepted"] = (
        interrupted_asset["plan"]["status"] == "blocked"
        and len(accepted_asset) == 1
        and accepted_asset[0]["method"] == "POST"
        and accepted_asset[0]["path"].endswith("/issues/1/assets")
        and accepted_asset[0]["status"] == 201
        and len(live_assets) == issue_asset_count + 1
        and any(asset["name"] == "lost-response-proof.txt" for asset in live_assets)
    )
    after_asset = events()
    resumed_asset = worker("resume", "asset-lost")
    unknown_assets = [
        step for step in resumed_asset["plan"]["operations"] if step["status"] == "outcome_unknown"
    ]
    assertions["asset_lost_restart_outcome_unknown"] = (
        resumed_asset["plan"]["status"] == "blocked"
        and len(unknown_assets) == 1
        and unknown_assets[0]["operation_type"] == "upload_attachment"
        and unknown_assets[0]["target_global_id"] is None
    )
    assertions["asset_lost_no_second_post"] = (
        events() == after_asset
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues/1/assets"))
        == issue_asset_count + 1
    )
    repackaged_asset = worker("repackage", "asset-lost")
    assertions["asset_lost_repackage_still_blocked"] = (
        repackaged_asset["blocked"] and events() == after_asset
    )
    details["asset_lost"] = {
        "remote": accepted_asset,
        "restart_plan_status": resumed_asset["plan"]["status"],
        "operation_statuses": [step["status"] for step in resumed_asset["plan"]["operations"]],
        "target_id_known_locally": unknown_assets[0]["target_global_id"]
        if unknown_assets
        else None,
    }
    accepted_upload = next(
        asset for asset in live_assets if asset["name"] == "lost-response-proof.txt"
    )
    resolved_asset = worker("resolve", "asset-lost", target_object_id=str(accepted_upload["id"]))
    restarted_asset = worker("resume", "asset-lost")
    assertions["asset_candidate_without_receipt_stays_unknown_without_post"] = (
        resolved_asset.get("rejected") is True
        and restarted_asset["plan"]["status"] == "blocked"
        and restarted_asset["plan"]["operations"][0]["target_global_id"] is None
        and events() == after_asset
        and len(api(TARGET_URL, "GET", f"/repos/{REPOSITORY}/issues/1/assets"))
        == issue_asset_count + 1
    )
    # Only after restart/repackaging has proved the unresolved halt, simulate an
    # explicit operator selection. IDs are never fed into automatic recovery.
    other_issue = api(
        TARGET_URL,
        "POST",
        f"/repos/{REPOSITORY}/issues",
        json_body={"title": "Resolution decoy", "body": "synthetic"},
    )
    rejected = []
    for parent, username, body in (
        (other_issue["number"], "comment-author", "crash comment"),
        (1, "issue-author", "crash comment"),
        (1, "comment-author", "different content"),
        (1, "comment-author", "crash comment"),
    ):
        decoy = api(
            TARGET_URL,
            "POST",
            f"/repos/{REPOSITORY}/issues/{parent}/comments",
            auth=(username, USER_PASSWORD),
            json_body={"body": body},
        )
        result = worker("resolve", "crash", target_object_id=str(decoy["id"]))
        rejected.append(
            result.get("rejected") is True
            and sum(step["status"] == "outcome_unknown" for step in result["plan"]["operations"])
            == 1
        )
    assertions["explicit_resolution_rejects_wrong_parent_author_and_content"] = all(rejected)
    accepted_comment = next(
        value
        for value in comments()
        if value["body"] == "crash comment" and value["user"]["login"] == "comment-author"
    )
    before_resolution = events()
    comment_count = len(comments())
    resolved = worker("resolve", "crash", target_object_id=str(accepted_comment["id"]))
    restarted = worker("resume", "crash")
    resolved_comment = next(
        step
        for step in restarted["plan"]["operations"]
        if step["operation_type"] == "create_comment"
    )
    assertions["explicit_resolution_then_restart_confirms_without_post"] = (
        resolved["plan"]["status"] == restarted["plan"]["status"] == "confirmed"
        and resolved_comment["target_global_id"] == str(accepted_comment["id"])
        and events() == before_resolution
        and len(comments()) == comment_count
    )
    details["explicit_resolution"] = {
        "selection": "operator-selected target comment ID, supplied only after blocked recovery",
        "rejected_decoys": rejected,
        "target_comment_id": str(accepted_comment["id"]),
        "final_plan_status": restarted["plan"]["status"],
    }
    details["metadata_create_matrix"] = qualify_metadata_create_recovery()
    assertions["supported_metadata_creates_restart_and_reconcile_without_repeat"] = True
    assertions["control_repository_unchanged"] = (
        api(TARGET_URL, "GET", "/repos/access-lab/control-private") == control
    )
    scan = """from pathlib import Path
root=Path('/state/application-plans')
secrets=[p.read_bytes().strip() for p in (root/'secrets').iterdir()]
files=list(root.glob('*.sqlite*'))+[root/'remote-events.jsonl']
clean = all(secret not in path.read_bytes() for path in files for secret in secrets)
raise SystemExit(0 if clean else 1)
"""
    assertions["credentials_absent_from_state_and_report"] = (
        docker_service_exec("gitferry-b", ["python", "-c", scan], check=False).returncode == 0
    )
    backup_restore = worker("backup-restore-check")
    assertions["backup_restore_preserves_real_plan_state_and_replay_has_no_writes"] = (
        backup_restore.get("status") == "passed"
        and backup_restore.get("backup_status") == "backed_up"
        and backup_restore.get("restore_status") == "restored"
        and backup_restore.get("activation_required") is True
        and backup_restore.get("paths_exist") is True
        and backup_restore.get("held_before_activation") is True
        and backup_restore.get("held_ready_status") is True
        and backup_restore.get("held_status_no_remote_writes") is True
        and backup_restore.get("state_preserved") is True
        and backup_restore.get("confirmed_operations", 0) > 0
        and backup_restore.get("outcome_unknown_operations", 0) > 0
        and backup_restore.get("same_id_replay_confirmed") is True
        and backup_restore.get("remote_writes_unchanged") is True
        and backup_restore.get("unknown_replay_blocked") is True
        and backup_restore.get("corrupt_restore_refused_without_publication") is True
    )
    details["backup_restore"] = backup_restore
    if set(assertions) != ASSERTIONS or not all(assertions.values()):
        raise ProbeFailure(
            f"Application plan assertions failed: {assertions}; "
            f"repackage diagnostics: {details.get('confirmed_repackage')}"
        )
    return {
        "status": "passed",
        "assertions": assertions,
        "interruptions": details,
        "environment": (
            "target-only Linux application container with local HTTPS proxy to pinned Gitea"
        ),
        "limits": [
            "Bounded initial provisioning and metadata plan, not the complete import wizard",
            "Existing independent manifest roundtrip probes remain separate evidence",
            "No general exactly-once guarantee; interrupted creates remain blocked",
        ],
    }
