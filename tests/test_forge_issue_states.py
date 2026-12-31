"""GraphQL batch issue state contract tests."""

import json
import subprocess

import pytest


class TestIssueStates:
    def test_partial_response(self, forge, gh_run):
        payload = {
            "data": {
                "repository": {
                    "i3": {"state": "OPEN"},
                    "i2": None,
                    "i1": {"state": "CLOSED"},
                    "i0": {"state": "CLOSED"},
                    "i4": {"state": "closed"},
                }
            },
            "errors": [{"path": ["repository", "i1", "state"]}],
        }
        gh_run.side_effect = subprocess.CalledProcessError(
            1, "gh", output=json.dumps(payload)
        )
        assert forge.get_issue_states([92, 7, 11, 39, 45, 80]) == {
            92: "CLOSED",
            39: "OPEN",
        }
        gh_run.assert_called_once()
        args = gh_run.call_args.args[0]
        assert args[:3] == ["gh", "api", "graphql"]
        assert "n0=92" in args and "n3=39" in args
        assert "i3: issue(number: $n3)" in args[8]

    @pytest.mark.parametrize(
        "response",
        [
            "bad",
            "[]",
            '{"data":null}',
            '{"data":{"repository":{"i0":{"state":"CLOSED"}}},"errors":[{"message":"Forbidden"}]}',
        ],
    )
    def test_invalid_response(self, forge, gh_run, response):
        gh_run.stdout(response)
        assert forge.get_issue_states([22]) == {}

    def test_batch_size(self, forge, gh_run):
        assert forge.get_issue_states([]) == {}
        gh_run.assert_not_called()
        gh_run.stdout('{"data":{"repository":{"i49":{"state":"OPEN"}}}}')
        assert forge.get_issue_states(list(range(1, 51))) == {50: "OPEN"}
        gh_run.assert_called_once()

    def test_auth_failure_discards_partial_data(self, forge, gh_run):
        gh_run.side_effect = subprocess.CalledProcessError(
            1,
            "gh",
            stderr="HTTP 401: Bad credentials",
            output='{"data":{"repository":{"i0":{"state":"CLOSED"}}},"errors":[{"path":["repository","i1"]}]}',
        )
        assert forge.get_issue_states([9, 12]) == {}
        gh_run.assert_called_once()

    def test_rejects_oversized_batch(self, forge, gh_run):
        with pytest.raises(ValueError):
            forge.get_issue_states(list(range(1, 52)))
        gh_run.assert_not_called()
