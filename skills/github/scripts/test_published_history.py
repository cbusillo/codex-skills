# /// script
# requires-python = ">=3.13"
# dependencies = []
# ///
from __future__ import annotations

import os
import subprocess
import sys
import unittest
from pathlib import Path

from test_landed_worktrees import Fixture


def git(*args: str, cwd: Path | None = None, input_text: str | None = None) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, input=input_text, capture_output=True, text=True, errors="surrogateescape", check=True
    ).stdout.strip()


class PublicationTests(Fixture):
    def setUp(self) -> None:
        super().setUp()
        self.env = dict(os.environ)

    def create(self) -> Path:
        worktree = self.worktree("task-1")
        git("config", "user.name", "Fixture", cwd=worktree)
        git("config", "user.email", "fixture@example.invalid", cwd=worktree)
        (worktree / "change.txt").write_text("change\n")
        git("add", "change.txt", cwd=worktree)
        git("commit", "-q", "-m", "change", cwd=worktree)
        return worktree

    def read_publication(self, worktree: Path) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(Path(__file__).with_name("published_history.py")), str(worktree)],
            env=self.env,
            capture_output=True,
            text=True,
        )

    def add_upstream(self, name: str = "upstream.git") -> Path:
        upstream = self.base / name
        git("init", "--bare", "-q", "-b", "main", str(upstream))
        git("remote", "add", "upstream", str(upstream), cwd=self.repo)
        return upstream

    def add_fork(self) -> Path:
        fork = self.base / "fork.git"
        git("init", "--bare", "-q", "-b", "main", str(fork))
        git("remote", "add", "fork", str(fork), cwd=self.repo)
        return fork

    def test_environment_cannot_redirect_proof_to_a_published_repository(self) -> None:
        worktree = self.create()
        self.env.update(GIT_DIR=str(self.repo / ".git"), GIT_WORK_TREE=str(self.repo))
        self.assertNotEqual(self.read_publication(worktree).returncode, 0)

    @staticmethod
    def amend(worktree: Path, content: str) -> None:
        (worktree / "change.txt").write_text(content)
        git("commit", "-q", "--amend", "-a", "-m", "change", cwd=worktree)

    def test_accepts_drafts_an_amend_replaced(self) -> None:
        worktree = self.create()
        self.amend(worktree, "second draft\n")
        self.amend(worktree, "published\n")
        self.assertNotEqual(self.read_publication(worktree).returncode, 0)
        git("push", "-q", "origin", "HEAD:refs/heads/published", cwd=worktree)
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_keeps_an_amended_result_that_was_reset_away(self) -> None:
        worktree = self.create()
        self.amend(worktree, "never published\n")
        git("reset", "-q", "--hard", "origin/main", cwd=worktree)
        self.assertNotEqual(self.read_publication(worktree).returncode, 0)

    def test_keeps_a_draft_restored_after_its_amend_and_then_reset_away(self) -> None:
        worktree = self.create()
        draft = git("rev-parse", "HEAD", cwd=worktree)
        self.amend(worktree, "published\n")
        git("push", "-q", "origin", "HEAD:refs/heads/published", cwd=worktree)
        published = git("rev-parse", "HEAD", cwd=worktree)
        git("reset", "-q", "--hard", draft, cwd=worktree)
        git("reset", "-q", "--hard", published, cwd=worktree)
        self.assertNotEqual(self.read_publication(worktree).returncode, 0)

    def test_keeps_other_work_beside_an_amend_after_a_log_entry_is_deleted(self) -> None:
        worktree = self.create()
        git("push", "-q", "origin", "HEAD:refs/heads/first-draft", cwd=worktree)
        git("switch", "-q", "--detach", "origin/main", cwd=worktree)
        (worktree / "other.txt").write_text("never published\n")
        git("add", "other.txt", cwd=worktree)
        git("commit", "-q", "-m", "other work", cwd=worktree)
        other_work = git("rev-parse", "HEAD", cwd=worktree)
        git("switch", "-q", "work/task-1", cwd=worktree)
        self.amend(worktree, "published\n")
        git("push", "-q", "origin", "HEAD:refs/heads/published", cwd=worktree)
        git("reflog", "delete", "HEAD@{1}", cwd=worktree)
        self.assertNotEqual(self.read_publication(worktree).returncode, 0)
        git("branch", "saved", other_work, cwd=worktree)
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_remote_refs_preserve_non_utf8_bytes(self) -> None:
        worktree = self.create()
        git("push", "origin", "HEAD:refs/heads/published", cwd=worktree)
        git("pack-refs", "--all", cwd=self.remote)
        packed = self.remote / "packed-refs"
        packed.write_bytes(packed.read_bytes().replace(b"refs/heads/published", b"refs/heads/branch-\xff"))
        result = self.read_publication(worktree)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_keeps_a_tip_on_an_unrelated_remote(self) -> None:
        self.add_fork()
        worktree = self.create()
        git("push", "-q", "fork", "HEAD:refs/heads/tested", cwd=worktree)
        completed = self.read_publication(worktree)
        self.assertNotEqual(completed.returncode, 0)

    def test_accepts_an_upstream_only_published_tip(self) -> None:
        self.add_upstream()
        worktree = self.create()
        git("push", "-q", "upstream", "HEAD:refs/heads/tested", cwd=worktree)
        git("remote", "remove", "origin", cwd=worktree)
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_accepts_an_ancestor_of_a_live_upstream_tip(self) -> None:
        self.add_upstream()
        worktree = self.create()
        tested_head = git("rev-parse", "HEAD", cwd=worktree)
        git("commit", "-q", "--allow-empty", "-m", "later upstream commit", cwd=worktree)
        git("push", "-q", "upstream", "HEAD:refs/heads/tested", cwd=worktree)
        git("reset", "--hard", tested_head, cwd=worktree)
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_accepts_a_tip_on_an_independent_file_url_remote(self) -> None:
        upstream = self.add_upstream("upstream repo.git")
        worktree = self.create()
        git("remote", "set-url", "upstream", upstream.as_uri(), cwd=worktree)
        git("push", "-q", "upstream", "HEAD:refs/heads/tested", cwd=worktree)
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_keeps_work_when_only_a_stale_upstream_tracking_ref_remains(self) -> None:
        upstream = self.add_upstream()
        worktree = self.create()
        git("push", "-q", "upstream", "HEAD:refs/heads/tested", cwd=worktree)
        git("fetch", "-q", "upstream", cwd=worktree)
        git("update-ref", "-d", "refs/heads/tested", cwd=upstream)
        self.assertEqual(git("rev-parse", "upstream/tested", cwd=worktree), git("rev-parse", "HEAD", cwd=worktree))
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 1)

    def test_origin_publication_does_not_require_upstream_to_be_available(self) -> None:
        self.add_upstream()
        worktree = self.create()
        git("push", "-q", "origin", "work/task-1", cwd=worktree)
        git("remote", "set-url", "upstream", str(self.base / "missing.git"), cwd=worktree)
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_keeps_work_when_upstream_points_back_to_the_same_repository(self) -> None:
        worktree = self.create()
        alias = self.base / "repo-alias"
        alias.symlink_to(self.repo, target_is_directory=True)
        colon_alias = self.base / "repo:alias"
        colon_alias.symlink_to(self.repo, target_is_directory=True)
        scheme_alias = self.base / "x:" / "alias"
        scheme_alias.parent.mkdir()
        scheme_alias.symlink_to(self.repo, target_is_directory=True)
        urls = (
            str(self.repo),
            str(alias),
            self.repo.as_uri(),
            self.repo.as_uri().replace("file://", "file:///%2e", 1),
            self.repo.as_uri().replace("file://", "file://somehost"),
            "~/" + os.path.relpath(self.repo, Path(self.env["HOME"])),
            str(colon_alias),
            os.path.relpath(colon_alias, worktree),
            os.path.relpath(scheme_alias, worktree).replace("x:/", "x://"),
            ".",
        )
        for url in urls:
            with self.subTest(url=url):
                git("config", "remote.upstream.url", url, cwd=worktree)
                completed = self.read_publication(worktree)
                self.assertEqual(completed.returncode, 1)

    def test_keeps_work_when_origin_points_back_to_the_same_repository(self) -> None:
        worktree = self.create()
        git("remote", "set-url", "origin", str(self.repo), cwd=worktree)
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 1)

    def test_keeps_work_when_a_local_remote_borrows_its_objects(self) -> None:
        worktree = self.create()
        upstream = self.base / "shared-clone.git"
        git("clone", "-q", "--shared", "--bare", str(self.repo), str(upstream))
        git("remote", "add", "upstream", str(upstream), cwd=worktree)
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 1)

    def test_keeps_an_ancestor_missing_from_a_shallow_local_remote(self) -> None:
        worktree = self.create()
        tested_head = git("rev-parse", "HEAD", cwd=worktree)
        git("commit", "-q", "--allow-empty", "-m", "later commit", cwd=worktree)
        upstream = self.base / "shallow.git"
        git("clone", "-q", "--bare", "--depth", "1", worktree.as_uri(), str(upstream))
        git("reset", "--hard", tested_head, cwd=worktree)
        git("remote", "add", "upstream", str(upstream), cwd=worktree)
        self.assertEqual(git("rev-parse", "--is-shallow-repository", cwd=upstream), "true")
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 1)

    def test_keeps_work_when_a_local_remote_relies_on_promised_objects(self) -> None:
        upstream = self.add_upstream()
        worktree = self.create()
        git("push", "-q", "upstream", "HEAD:refs/heads/tested", cwd=worktree)
        git("config", "remote.source.promisor", "true", cwd=upstream)
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 1)

    def test_keeps_work_when_git_transport_and_discovery_resolve_different_repositories(self) -> None:
        worktree = self.create()
        unrelated = self.base / "unrelated"
        git("init", "-q", "-b", "main", str(unrelated))
        child = unrelated / "child"
        child.mkdir()
        child.with_suffix(".git").symlink_to(self.repo / ".git", target_is_directory=True)
        git("remote", "add", "upstream", str(child), cwd=worktree)
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 1)

    def test_local_replace_refs_cannot_prove_publication(self) -> None:
        worktree = self.create()
        tested_head = git("rev-parse", "HEAD", cwd=worktree)
        fake_descendant = git(
            "commit-tree", git("rev-parse", "HEAD^{tree}", cwd=worktree), "-p", tested_head, "-m", "fake descendant", cwd=worktree
        )
        git("replace", git("rev-parse", "origin/main", cwd=worktree), fake_descendant, cwd=worktree)
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 1)

    def test_legacy_grafts_cannot_prove_publication(self) -> None:
        worktree = self.create()
        published = git("rev-parse", "origin/main", cwd=worktree)
        head = git("rev-parse", "HEAD", cwd=worktree)
        (self.repo / ".git" / "info" / "grafts").write_text(f"{published} {head}\n")
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 1)
        git("replace", "--convert-graft-file", cwd=worktree)
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 1)

    def test_global_promisor_settings_do_not_reject_an_independent_remote(self) -> None:
        self.add_upstream()
        worktree = self.create()
        git("push", "-q", "upstream", "HEAD:refs/heads/tested", cwd=worktree)
        global_config = self.base / "global.gitconfig"
        global_config.write_text('[remote "elsewhere"]\n    promisor = true\n')
        self.env["GIT_CONFIG_GLOBAL"] = str(global_config)
        completed = self.read_publication(worktree)
        self.assertEqual(completed.returncode, 0, completed.stderr)

    def test_external_grafts_cannot_prove_publication(self) -> None:
        worktree = self.create()
        git("push", "origin", "HEAD:refs/heads/published", cwd=worktree)
        published = git("rev-parse", "origin/main", cwd=worktree)
        head = git("rev-parse", "HEAD", cwd=worktree)
        grafts = self.base / "external.grafts"
        grafts.write_text(f"{published} {head}\n")
        for path in (str(grafts), str(os.path.relpath(grafts, worktree))):
            with self.subTest(path=path):
                self.env["GIT_GRAFT_FILE"] = path
                completed = self.read_publication(worktree)
                self.assertEqual(completed.returncode, 1)


if __name__ == "__main__":
    unittest.main()
