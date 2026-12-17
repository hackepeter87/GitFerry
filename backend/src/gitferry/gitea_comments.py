"""Bounded Gitea issue-comment reads and writes with explicit parent verification."""

from __future__ import annotations

import ssl
from collections.abc import Mapping
from typing import Any

import httpx

from gitferry.plan_diagnostics import bounded_observation
from gitferry.state_store import TargetConfirmation


class CommentTargetConflict(RuntimeError):
    """A mapped comment is absent from, or does not belong to, its expected issue."""


class GiteaCommentClient:
    """Small adapter for normal issue comments; credentials remain outside durable state."""

    def __init__(
        self,
        base_url: str,
        *,
        username: str,
        password: str | None = None,
        token: str | None = None,
        verify: bool | str | ssl.SSLContext = True,
        timeout: float = 20.0,
        transport: httpx.BaseTransport | None = None,
    ):
        if (password is None) == (token is None):
            raise ValueError("supply one local credential mechanism")
        self.authenticated_login = username
        self._client = httpx.Client(
            base_url=base_url.rstrip("/") + "/api/v1",
            auth=(username, password) if password is not None else None,
            headers={"Authorization": "token " + token} if token is not None else None,
            verify=verify,
            timeout=timeout,
            transport=transport,
            follow_redirects=False,
            trust_env=False,
        )

    def close(self) -> None:
        self._client.close()

    def __enter__(self) -> GiteaCommentClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> Any:
        response = self._client.request(method, path, **kwargs)
        response.raise_for_status()
        return response.json()

    def list_comments(self, repository: str, issue_index: int) -> list[dict[str, Any]]:
        """Read the complete issue comment list without a time-window filter."""

        comments: list[dict[str, Any]] = []
        page = 1
        while True:
            batch = self._request(
                "GET",
                f"/repos/{repository}/issues/{issue_index}/comments",
                params={"page": page, "limit": 50},
            )
            if not isinstance(batch, list):
                raise CommentTargetConflict("Gitea comment list response is not an array")
            comments.extend(batch)
            if len(batch) < 50:
                return comments
            page += 1

    @staticmethod
    def _belongs_to_issue(comment: Mapping[str, Any], issue_index: int) -> bool:
        issue_url = comment.get("issue_url")
        return isinstance(issue_url, str) and issue_url.rstrip("/").endswith(f"/{issue_index}")

    def verify_parent_issue(self, repository: str, issue_index: int, issue_global_id: str) -> None:
        try:
            value = self._request("GET", f"/repos/{repository}/issues/{issue_index}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code != 404:
                raise
            raise CommentTargetConflict("mapped parent issue is absent") from None
        if (
            not isinstance(value, dict)
            or value.get("pull_request") is not None
            or type(value.get("number")) is not int
            or value["number"] != issue_index
            or type(value.get("id")) is not int
            or str(value["id"]) != issue_global_id
        ):
            raise CommentTargetConflict("live parent issue differs from the immutable mapping")

    def verified_comment(
        self, repository: str, issue_index: int, comment_global_id: str
    ) -> dict[str, Any]:
        matches = [
            comment
            for comment in self.list_comments(repository, issue_index)
            if str(comment.get("id")) == comment_global_id
        ]
        if len(matches) != 1 or not self._belongs_to_issue(matches[0], issue_index):
            raise CommentTargetConflict(
                "mapped comment is not uniquely present on the expected parent issue"
            )
        return matches[0]

    def create_comment(self, repository: str, issue_index: int, body: str) -> dict[str, Any]:
        value = self._request(
            "POST",
            f"/repos/{repository}/issues/{issue_index}/comments",
            json={"body": body},
        )
        if not isinstance(value, dict) or not self._belongs_to_issue(value, issue_index):
            raise CommentTargetConflict("created comment response has the wrong parent issue")
        return value

    def update_comment(self, repository: str, comment_global_id: str, body: str) -> dict[str, Any]:
        value = self._request(
            "PATCH",
            f"/repos/{repository}/issues/comments/{comment_global_id}",
            json={"body": body},
        )
        if not isinstance(value, dict):
            raise CommentTargetConflict("updated comment response is not an object")
        return value


def confirmation_from_comment(comment: Mapping[str, Any], issue_index: int) -> TargetConfirmation:
    identifier = comment.get("id")
    if not isinstance(identifier, int) and not (
        isinstance(identifier, str) and identifier.isdecimal()
    ):
        raise CommentTargetConflict("comment response has no stable numeric id")
    created_at = comment.get("created_at")
    return TargetConfirmation(
        target_global_id=str(identifier),
        target_issue_index=issue_index,
        target_native_created_at=created_at if isinstance(created_at, str) else None,
        observed_state=bounded_observation({"body": comment["body"]}),
    )


def verify_comment_facts(
    comment: Mapping[str, Any],
    *,
    issue_index: int,
    expected_body: str,
    expected_author_login: str,
    expected_author_id: int | None = None,
    expected_created_at: str | None = None,
) -> None:
    if not GiteaCommentClient._belongs_to_issue(comment, issue_index):
        raise CommentTargetConflict("comment belongs to another parent issue")
    user = comment.get("user")
    actual_login = user.get("login") if isinstance(user, Mapping) else None
    if actual_login != expected_author_login:
        raise CommentTargetConflict("native comment author does not match identity binding")
    if expected_author_id is not None and (
        not isinstance(user, Mapping) or str(user.get("id")) != str(expected_author_id)
    ):
        raise CommentTargetConflict("native comment author ID does not match identity binding")
    if expected_created_at is not None and comment.get("created_at") != expected_created_at:
        raise CommentTargetConflict("native comment creation time changed")
    if comment.get("body") != expected_body:
        raise CommentTargetConflict("comment body does not match the expected content")
