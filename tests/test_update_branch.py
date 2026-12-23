import os
import subprocess
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from src import main


class TestUpdateBranch(unittest.TestCase):
    def setUp(self):
        self.change = main.CommittedChanges(
            "Update foo",
            None,
            "9416508" + "0" * 33,
            "update-master-9416508",
            "master",
        )
        self.repo = MagicMock()
        self.repo.full_name = "owner/repo"
        self.repo.owner.login = "owner"
        self.repo.default_branch = "master"
        self.repo.get_pulls.return_value = []

    def run_open_pr(self, returncode=0, stdout="", stderr=""):
        with (
            patch.dict(os.environ, {"GITHUB_TOKEN": "test-secret"}),
            patch("src.main.Github") as github,
            patch("builtins.open", side_effect=FileNotFoundError),
            patch(
                "subprocess.check_output", return_value=b"https://github.com/owner/repo"
            ),
            patch(
                "subprocess.check_call",
                side_effect=subprocess.CalledProcessError(1, "git push"),
            ),
            patch(
                "subprocess.run",
                return_value=subprocess.CompletedProcess(
                    [], returncode, stdout, stderr
                ),
            ) as run,
        ):
            github.return_value.get_repo.return_value = self.repo
            result = main.open_pr(self.change, fork=False)
        return result, run

    def assert_push_command(self, run):
        run.assert_called_once()
        args = run.call_args.args[0]
        self.assertNotIn("test-secret", " ".join(args))
        push_index = args.index("push")
        self.assertEqual(
            args[push_index:],
            [
                "push",
                "--porcelain",
                "--force-with-lease=refs/heads/update-master-9416508:",
                "https://github.com/owner/repo",
                "HEAD:refs/heads/update-master-9416508",
            ],
        )
        return args[:push_index]

    def test_new_branch(self):
        result, run = self.run_open_pr()
        self.assertTrue(result)
        self.assert_push_command(run)
        self.repo.create_pull.assert_called_once()

    def test_push_credentials_only_for_github_https(self):
        _, run = self.run_open_pr()
        git = self.assert_push_command(run)
        for url in (
            "https://github.com",
            "http://github.com",
            "https://github.com.example.org",
        ):
            with self.subTest(url=url):
                result = subprocess.run(
                    [*git, "credential", "fill"],
                    input=f"url={url}/owner/repo\n\n",
                    env={
                        "GITHUB_TOKEN": "test-secret",
                        "GIT_CONFIG_GLOBAL": os.devnull,
                        "GIT_CONFIG_NOSYSTEM": "1",
                        "GIT_TERMINAL_PROMPT": "0",
                    },
                    cwd="/",
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if url == "https://github.com":
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("username=x-access-token", result.stdout)
                    self.assertIn("password=test-secret", result.stdout)
                else:
                    self.assertNotIn("test-secret", result.stdout + result.stderr)

    def check_collision(self, status):
        with self.assertLogs("src.main", "ERROR") as logs:
            result, run = self.run_open_pr(
                1,
                f"!\tHEAD:refs/heads/update-master-9416508\t{status}\n",
            )
        self.assertFalse(result)
        run.assert_called_once()
        self.assertIn(
            "--force-with-lease=refs/heads/update-master-9416508:",
            run.call_args.args[0],
        )
        self.repo.create_pull.assert_not_called()
        self.assertIn("update-master-9416508", " ".join(logs.output))
        self.assertIn("inspect", " ".join(logs.output))

    def test_orphan_branch(self):
        self.check_collision("[rejected] (stale info)")

    def test_concurrent_branch_creation(self):
        # Another writer creates the ref after the server advertises its refs.
        self.check_collision("[remote rejected] (failed to update ref)")

    def test_unrelated_push_error(self):
        with self.assertLogs("src.main", "ERROR") as logs:
            result, run = self.run_open_pr(
                128,
                stderr="fatal: authentication failed for "
                "https://x-access-token:test-secret@github.com/owner/repo",
            )
        self.assertFalse(result)
        run.assert_called_once()
        self.repo.create_pull.assert_not_called()
        self.assertIn("authentication failed", " ".join(logs.output))
        self.assertNotIn("test-secret", " ".join(logs.output))

    def test_existing_prs_still_deduplicate(self):
        for state in ("open", "closed"):
            self.repo.get_pulls.return_value = [MagicMock(state=state)]
            result, run = self.run_open_pr()
            self.assertTrue(result)
            run.assert_not_called()
            self.repo.create_pull.assert_not_called()


class TestPublicationFailure(unittest.IsolatedAsyncioTestCase):
    async def test_failure_is_reported_to_entrypoint(self):
        with (
            patch("src.main.manifest.ManifestChecker") as factory,
            patch("src.main.init_logging"),
            patch("src.main.is_end_of_life", return_value=False),
            patch("src.main.print_outdated_external_data", return_value=1),
            patch("src.main.get_manifest_git_checkout"),
            patch("src.main.ensure_git_safe_directory"),
            patch("src.main.indir"),
            patch("src.main.commit_changes"),
            patch("src.main.open_pr", return_value=False),
        ):
            checker = factory.return_value
            checker.check = AsyncMock()
            checker.update_manifests.return_value = ["Update foo"]
            result = await main.run_with_args(
                main.parse_cli_args(["--update", "/fake/manifest.json"])
            )
        self.assertEqual(result, (-1, -1, False))
