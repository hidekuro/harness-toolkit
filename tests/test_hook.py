import importlib.util
import json
import os
import subprocess
import sys
import unittest

from test_check import ACCOUNT_ID, HOME_SAMPLE, SECRET, TempTestCase, make_repo, run_git, write, write_words
from test_check import setUpModule, tearDownModule  # noqa: F401

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK = os.path.join(ROOT, "hooks", "leak-guard.py")

spec = importlib.util.spec_from_file_location("leak_guard_hook", HOOK)
hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(hook)

WORKTREE_NOTE = "commits changes that are not staged yet"


class HookTestCase(TempTestCase):
    def setUp(self):
        super().setUp()
        self.repo = make_repo(self.tmp.name)
        write(os.path.join(self.repo, "base.txt"), "base\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-q", "-m", "init")

    def run_hook(self, command, cwd=None, tool_name="Bash"):
        """hook をコマンドとして実行し、(標準出力の JSON か None, 標準エラー) を返す。"""
        payload = {
            "hook_event_name": "PreToolUse",
            "tool_name": tool_name,
            "tool_input": {"command": command},
            "cwd": cwd or self.repo,
        }
        result = subprocess.run(
            [sys.executable, HOOK], input=json.dumps(payload), capture_output=True, text=True, cwd=self.tmp.name,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout) if result.stdout.strip() else None
        return out, result.stderr

    def assertDenied(self, out):
        self.assertIsNotNone(out)
        self.assertEqual(out["hookSpecificOutput"]["permissionDecision"], "deny")
        return out["hookSpecificOutput"]["permissionDecisionReason"]

    def stage(self, name, content):
        write(os.path.join(self.repo, name), content)
        run_git(self.repo, "add", name)


class HookFlowTest(HookTestCase):
    def setUp(self):
        super().setUp()
        write_words(self.home)

    def test_commands_without_git_commit_pass(self):
        self.stage("a.txt", SECRET)
        for command in ("git status", "ls", "git log --grep commit", "git commit-tree HEAD^{tree}"):
            self.assertEqual(self.run_hook(command), (None, ""), command)
        self.assertEqual(self.run_hook("git commit -m x", tool_name="Write"), (None, ""))

    def test_commit_with_hit_is_denied_with_locations_only(self):
        self.stage("a.txt", "ok\n" + SECRET)
        reason = self.assertDenied(self.run_hook('git commit -m "add a"')[0])
        self.assertIn("a.txt:2: repo-name", reason)
        self.assertNotIn(SECRET, reason)
        self.assertIn("not listed in repos.json", reason)
        self.assertIn("check.py add-exception", reason)
        self.assertIn("collect.py drop", reason)
        self.assertNotIn(WORKTREE_NOTE, reason)

    def test_clean_commit_passes(self):
        self.stage("a.txt", "clean\n")
        self.assertEqual(self.run_hook('git commit -m "add a"'), (None, ""))

    def test_repo_in_check_list_omits_list_step(self):
        write(os.path.join(self.home, "repos.json"), json.dumps({"check": [os.path.realpath(self.repo)], "skip": []}))
        self.stage("a.txt", SECRET)
        reason = self.assertDenied(self.run_hook('git commit -m "add a"')[0])
        self.assertNotIn("not listed in repos.json", reason)

    def test_skipped_repo_passes(self):
        run_git(self.repo, "remote", "add", "origin", "git@github.com:example/private-repo.git")
        write(os.path.join(self.home, "repos.json"), json.dumps(
            {"check": [], "skip": ["github.com/example/private-repo"]}))
        self.stage("a.txt", SECRET)
        self.assertEqual(self.run_hook('git commit -m "add a"'), (None, ""))

    def test_git_dash_c_checks_that_repo(self):
        self.stage("a.txt", SECRET)
        other = os.path.join(self.tmp.name, "elsewhere")
        os.makedirs(other)
        reason = self.assertDenied(self.run_hook('git -C "{}" commit -m "add a"'.format(self.repo), cwd=other)[0])
        self.assertIn("a.txt:1: repo-name", reason)

    def test_git_dash_c_relative_path(self):
        self.stage("a.txt", SECRET)
        self.assertDenied(self.run_hook("git -C repo commit -m x", cwd=self.tmp.name)[0])

    def test_commit_outside_git_passes(self):
        other = os.path.join(self.tmp.name, "plain")
        os.makedirs(other)
        self.assertEqual(self.run_hook("git commit -m x", cwd=other), (None, ""))

    def test_commit_with_global_options_and_prefixes(self):
        self.stage("a.txt", SECRET)
        for command in (
            "git --no-pager commit -m x",
            "git -c commit.gpgsign=false commit -m x",
            "env FOO=1 git commit -m x",
            "FOO=1 git commit -m x",
            "if true; then git commit -m x; fi",
            "/usr/bin/git commit -m x",
        ):
            self.assertDenied(self.run_hook(command)[0])

    def test_exceptions_are_applied(self):
        write(os.path.join(self.home, "exceptions.json"), json.dumps([{"repo": "*", "path": "docs/*", "word": SECRET}]))
        self.stage("docs/a.md", SECRET)
        self.assertEqual(self.run_hook("git commit -m x"), (None, ""))


class HookDirectoryChangeTest(HookTestCase):
    """cd をたどって、移動先のリポジトリを検査することを確かめる。"""

    def setUp(self):
        super().setUp()
        write_words(self.home)
        self.stage("a.txt", SECRET)
        self.other_repo = make_repo(self.tmp.name, "other")
        self.plain = os.path.join(self.tmp.name, "plain")
        os.makedirs(self.plain)

    def test_cd_from_another_repository(self):
        reason = self.assertDenied(self.run_hook("cd {} && git commit -m x".format(self.repo), cwd=self.other_repo)[0])
        self.assertIn("a.txt:1: repo-name", reason)

    def test_cd_from_outside_git(self):
        self.assertDenied(self.run_hook("cd {} && git commit -m x".format(self.repo), cwd=self.plain)[0])

    def test_relative_quoted_and_pushd(self):
        for command in (
            "cd ../repo && git commit -m x",
            'cd "../repo" ; git commit -m x',
            "pushd ../repo && git commit -m x",
            "cd .. && cd repo && git commit -m x",
            "cd -P ../repo && git commit -m x",
        ):
            self.assertDenied(self.run_hook(command, cwd=self.plain)[0])

    def test_cd_then_dash_c(self):
        self.assertDenied(self.run_hook("cd {} && git -C repo commit -m x".format(self.tmp.name), cwd=self.plain)[0])

    def test_cd_into_clean_repository_passes(self):
        self.assertEqual(self.run_hook("cd {} && git commit -m x".format(self.other_repo)), (None, ""))

    def test_unresolvable_cd_is_denied(self):
        for command in (
            "cd $REPO && git commit -m x",
            'cd "$(git rev-parse --show-toplevel)" && git commit -m x',
            "cd `pwd` && git commit -m x",
            "cd - && git commit -m x",
            "cd ~someone/repo && git commit -m x",
            "popd && git commit -m x",
            'R={}; git -C "$R" commit -m x'.format(self.repo),
            "git -C $(pwd) commit -m x",
            "git -C ~other/repo commit -m x",
            "{{ cd {} && git commit -m x; }}".format(self.repo),
        ):
            reason = self.assertDenied(self.run_hook(command, cwd=self.plain)[0])
            self.assertIn("git -C <directory> commit", reason, command)

    def test_unresolvable_cd_without_word_list_passes(self):
        os.remove(os.path.join(self.home, "words.json"))
        self.assertEqual(self.run_hook("cd $REPO && git commit -m x", cwd=self.plain), (None, ""))

    def test_cd_after_commit_is_ignored(self):
        self.assertDenied(self.run_hook("git commit -m x && cd $HOME")[0])

    def test_cd_inside_parentheses_or_quotes_is_denied(self):
        for command in (
            "(cd {} && ls) && git commit -m x".format(self.plain),
            "echo $(cd {}; pwd) && git commit -m x".format(self.plain),
            "echo `cd {}` && git commit -m x".format(self.plain),
            'bash -c "cd {} && git commit -m x"'.format(self.repo),
            "sh -c 'pushd {}; git commit -m x'".format(self.repo),
        ):
            reason = self.assertDenied(self.run_hook(command)[0])
            self.assertIn("git -C <directory> commit", reason, command)


class HookSplitCommandTest(HookTestCase):
    """検査できない形のコマンドを、分けて実行し直すよう求めて止めることを確かめる。"""

    def setUp(self):
        super().setUp()
        write_words(self.home)
        self.stage("a.txt", "clean")
        self.other_repo = make_repo(self.tmp.name, "other")
        write(os.path.join(self.other_repo, "b.txt"), SECRET)
        run_git(self.other_repo, "add", "b.txt")

    def test_multiple_commits_are_denied(self):
        write(os.path.join(self.repo, "later.txt"), SECRET)
        for command in (
            "git commit -m one && git add later.txt && git commit -m two",
            "git commit -m one && git -C {} commit -m two".format(self.other_repo),
            "git commit -m one && cd {} && git commit -m two".format(self.other_repo),
        ):
            reason = self.assertDenied(self.run_hook(command)[0])
            self.assertIn("more than once", reason, command)

    def test_git_commit_in_message_is_not_counted(self):
        for command in (
            'git commit -m "explain git commit parsing"',
            "git commit -m 'a' -m 'run git commit twice'",
        ):
            self.assertEqual(self.run_hook(command), (None, ""), command)

    def test_commands_that_may_change_files_before_commit_are_denied(self):
        for command in (
            "git mv base.txt {}.txt && git commit -m x".format(SECRET),
            "echo {} > new.txt && git add new.txt && git commit -m x".format(SECRET),
            "mv a.txt {}.txt && git add -A && git commit -m x".format(SECRET),
            'sed -i "" s/clean/{}/ a.txt && git commit -am x'.format(SECRET),
            "npm test && git commit -m x",
            "git status > status.txt && git commit -m x",
            "git apply --cached fix.patch && git commit -m x",
            "git checkout HEAD -- base.txt && git commit -m x",
            "git add $(touch new.txt) && git commit -m x",
            "git diff --output=diff.txt && git commit -m x",
        ):
            reason = self.assertDenied(self.run_hook(command)[0])
            self.assertIn("Run the other commands first", reason, command)

    def test_git_commit_only_in_arguments_passes(self):
        for command in (
            'grep -rn "git commit" .',
            "rg 'git commit' hooks",
            'git grep "git commit"',
            'echo "run git commit later"',
            'gh pr create --title t --body "use git commit"',
        ):
            self.assertEqual(self.run_hook(command), (None, ""), command)

    def test_git_commit_in_shell_string_is_checked(self):
        reason = self.assertDenied(self.run_hook('bash -c "sed -i s/a/b/ f && git commit -m x"')[0])
        self.assertIn("Run the other commands first", reason)

    def test_forced_git_add_before_commit_is_denied(self):
        write(os.path.join(self.repo, ".gitignore"), "local/\n")
        write(os.path.join(self.repo, "local", "conf.txt"), SECRET)
        for command in (
            "git add -f local/conf.txt && git commit -m x",
            "git add --force local/conf.txt && git commit -m x",
            "git add -fA && git commit -m x",
            "git stage -f local/conf.txt && git commit -m x",
        ):
            reason = self.assertDenied(self.run_hook(command)[0])
            self.assertIn("Run the other commands first", reason, command)
            self.assertIn("git add (without -f or --force)", reason, command)

    def test_forced_git_add_run_separately_is_checked(self):
        write(os.path.join(self.repo, ".gitignore"), "local/\n")
        write(os.path.join(self.repo, "local", "conf.txt"), SECRET)
        run_git(self.repo, "add", "-f", "local/conf.txt")
        reason = self.assertDenied(self.run_hook("git commit -m x")[0])
        self.assertIn("local/conf.txt:1: repo-name", reason)

    def test_commands_that_do_not_change_files_before_commit_pass(self):
        for command in (
            "git add a.txt && git commit -m x",
            "R=1; export X=2 && git status >/dev/null 2>&1 && git diff --cached && git commit -m x",
            "git log -1 && git show HEAD > /dev/null; git commit -m x",
            "cd {} && pushd . && env FOO=1 git commit -m x".format(self.repo),
            "git -C {} rm --cached -q base.txt && git commit -m x".format(self.repo),
        ):
            self.assertEqual(self.run_hook(command), (None, ""), command)

    def test_git_mv_run_separately_is_checked(self):
        run_git(self.repo, "mv", "base.txt", SECRET + ".txt")
        reason = self.assertDenied(self.run_hook("git commit -m x")[0])
        self.assertIn("{}.txt: repo-name (path)".format(SECRET), reason)

    def test_split_forms_in_skipped_repo_pass(self):
        run_git(self.repo, "remote", "add", "origin", "git@github.com:example/private-repo.git")
        write(os.path.join(self.home, "repos.json"), json.dumps(
            {"check": [], "skip": ["github.com/example/private-repo"]}))
        for command in (
            "git commit -m one && git commit -m two",
            "git mv base.txt c.txt && git commit -m x",
            "npm test && git commit -m x",
        ):
            self.assertEqual(self.run_hook(command), (None, ""), command)
        reason = self.assertDenied(self.run_hook("git commit -m one && cd {} && git commit -m two".format(self.repo))[0])
        self.assertIn("more than once", reason)

    def test_split_forms_outside_git_pass(self):
        plain = os.path.join(self.tmp.name, "plain")
        os.makedirs(plain)
        for command in ("git commit -m one && git commit -m two", "git mv a b && git commit -m x", "npm test && git commit"):
            self.assertEqual(self.run_hook(command, cwd=plain), (None, ""), command)

    def test_split_forms_without_word_list_pass(self):
        os.remove(os.path.join(self.home, "words.json"))
        for command in ("git commit -m one && git commit -m two", "git mv base.txt c.txt && git commit -m x"):
            self.assertEqual(self.run_hook(command), (None, ""), command)


class HookMessageTest(HookTestCase):
    def setUp(self):
        super().setUp()
        write_words(self.home)
        self.stage("a.txt", "clean")

    def message_hit(self, command, expected):
        reason = self.assertDenied(self.run_hook(command)[0])
        self.assertIn(expected, reason, command)

    def test_dash_m_forms(self):
        self.message_hit('git commit -m "fix {}"'.format(HOME_SAMPLE), "<commit message>:1: home-path")
        self.message_hit("git commit -m 'fix {}'".format(ACCOUNT_ID), "<commit message>:1: aws-account-id")
        self.message_hit('git commit -m"fix {}"'.format(SECRET), "<commit message>:1: repo-name")
        self.message_hit("git commit -m {}".format(SECRET), "<commit message>:1: repo-name")
        self.message_hit("git commit --message={}".format(SECRET), "<commit message>:1: repo-name")
        self.message_hit('git commit --message "x {}"'.format(SECRET), "<commit message>:1: repo-name")
        self.message_hit("git commit -m 'don'\\''t leak {}'".format(SECRET), "<commit message>:1: repo-name")
        self.message_hit("git commit -m \"subject\"' {}'".format(SECRET), "<commit message>:1: repo-name")

    def test_heredoc_forms(self):
        for quote in ("'", '"', ""):
            command = 'git commit -m "$(cat <<{q}EOF{q}\nsubject\n\nbody mentions {w}\nEOF\n)"'.format(q=quote, w=SECRET)
            self.message_hit(command, "<commit message>:3: repo-name")

    def test_heredoc_and_dash_m_together(self):
        command = "git commit -m 'title {}' -m \"$(cat <<'EOF'\nclean body\nEOF\n)\"".format(SECRET)
        self.message_hit(command, "<commit message>:1: repo-name")

    def test_heredoc_body_is_not_read_as_commands(self):
        command = "git commit -F - <<'EOF'\ncd $SOMEWHERE && git add .\nEOF"
        self.assertEqual(self.run_hook(command), (None, ""))

    def test_quoted_double_angle_is_not_heredoc(self):
        self.message_hit("git commit -m 'fix << operator for {}'".format(SECRET), "<commit message>:1: repo-name")
        self.message_hit(
            "git commit -m 'fix << operator for {}\n\noperator\n'".format(SECRET), "<commit message>:1: repo-name")
        self.message_hit('git commit -m "a << b" -m "c {}"'.format(SECRET), "<commit message>:1: repo-name")

    def test_here_string_is_not_heredoc(self):
        self.assertEqual(hook.heredoc_matches('cat <<< "git"\necho x\ngit commit -m y'), [])
        self.assertDenied(self.run_hook('cat <<< "git"\necho x\ngit commit -m y')[0])

    def test_message_file(self):
        write(os.path.join(self.tmp.name, "msg.txt"), "subject\n" + SECRET)
        self.message_hit("git commit -F ../msg.txt", "<commit message>:2: repo-name")
        self.message_hit("git commit --file=../msg.txt", "<commit message>:2: repo-name")


class HookWorktreeTest(HookTestCase):
    """ステージしていない中身をコミットする形で、HEAD からの変更のすべてを検査することを確かめる。"""

    def setUp(self):
        super().setUp()
        write_words(self.home)
        write(os.path.join(self.repo, "base.txt"), "base\n" + SECRET)

    def assertWorktreeChecked(self, command):
        reason = self.assertDenied(self.run_hook(command)[0])
        self.assertIn("base.txt:2: repo-name", reason, command)
        self.assertIn(WORKTREE_NOTE, reason, command)

    def test_staging_forms(self):
        for command in (
            "git add . && git commit -m x",
            "git add -A; git commit -m x",
            "git commit -a -m x",
            "git commit -am x",
            "git commit --all -m x",
            "git commit -m x base.txt",
            "git commit -m x -- base.txt",
            "git commit -o base.txt -m x",
            "git commit --only -m x base.txt",
            "git commit -i base.txt -m x",
            "git commit --include -m x base.txt",
            "git rm --cached base.txt && git commit -m x",
        ):
            self.assertWorktreeChecked(command)

    def test_plain_commit_ignores_unstaged_changes(self):
        for command in (
            "git commit -m 'only staged'",
            "git commit -m x > /dev/null",
            "git commit -m x 2>&1",
            "git commit --author 'A <a@example.com>' -m x",
            "git commit -m x && git add .",
        ):
            self.assertEqual(self.run_hook(command), (None, ""), command)

    def test_staged_contents_fixed_only_in_worktree_are_checked(self):
        self.stage("file1.txt", SECRET)
        write(os.path.join(self.repo, "file1.txt"), "clean\n")
        write(os.path.join(self.repo, "base.txt"), "base\n")
        write(os.path.join(self.repo, "file2.txt"), "clean\n")
        for command in ("git add file2.txt && git commit -m x", "git commit -i file2.txt -m x"):
            reason = self.assertDenied(self.run_hook(command)[0])
            self.assertIn("file1.txt:1: repo-name", reason, command)


class HookSetupStateTest(HookTestCase):
    def test_missing_word_list_passes_silently(self):
        self.stage("a.txt", SECRET)
        self.assertEqual(self.run_hook("git commit -m x"), (None, ""))

    def test_data_dir_inside_repo_is_denied(self):
        home = os.path.join(self.repo, ".leak-guard")
        write_words(home)
        os.environ["LEAK_GUARD_HOME"] = home
        self.stage("a.txt", "clean")
        reason = self.assertDenied(self.run_hook("git commit -m x")[0])
        self.assertIn("inside this repository", reason)

    def test_stale_list_without_hits_adds_context_without_blocking(self):
        write_words(self.home, collected_at="2000-01-01")
        self.stage("a.txt", "clean")
        out, err = self.run_hook("git commit -m x")
        self.assertEqual(err, "")
        fields = out["hookSpecificOutput"]
        self.assertNotIn("permissionDecision", fields)
        self.assertIn("2000-01-01", fields["additionalContext"])

    def test_stale_list_with_hits_is_denied(self):
        write_words(self.home, collected_at="2000-01-01")
        self.stage("a.txt", SECRET)
        self.assertDenied(self.run_hook("git commit -m x")[0])

    def test_broken_data_files_add_context_without_blocking(self):
        self.stage("a.txt", SECRET)
        for name in ("words.json", "repos.json", "exceptions.json"):
            write_words(self.home)
            for other in ("repos.json", "exceptions.json"):
                path = os.path.join(self.home, other)
                if os.path.exists(path):
                    os.remove(path)
            write(os.path.join(self.home, name), '["{}",]'.format(SECRET))
            out, err = self.run_hook("git commit -m x")
            fields = out["hookSpecificOutput"]
            self.assertNotIn("permissionDecision", fields, name)
            self.assertIn("{} in the leak-guard data directory could not be read".format(name),
                          fields["additionalContext"])
            self.assertIn("tell the user", fields["additionalContext"])
            self.assertEqual(len(err.splitlines()), 1)
            self.assertNotIn(SECRET, err + fields["additionalContext"])

    def test_wrong_type_in_data_file_is_reported(self):
        write_words(self.home)
        write(os.path.join(self.home, "exceptions.json"), "{}")
        self.stage("a.txt", SECRET)
        out, _ = self.run_hook("git commit -m x")
        self.assertIn("exceptions.json in the leak-guard data directory could not be read (TypeError)",
                      out["hookSpecificOutput"]["additionalContext"])


class CommandParsingTest(unittest.TestCase):
    def test_git_commit_pattern(self):
        for command in (
            "git commit", "FOO=1 git commit -m x", "git -C /tmp/x commit", "(git commit -m x)",
            "git --no-pager commit", "git -c a.b=c commit", "env FOO=1 git commit", "if x; then git commit; fi",
            "git --git-dir /tmp/x/.git commit",
        ):
            self.assertTrue(hook.GIT_COMMIT.search(command), command)
        for command in ("git commit-tree", "git log", "legit commit", "git log --grep commit"):
            self.assertFalse(hook.GIT_COMMIT.search(command), command)

    def test_dash_c_values(self):
        commit = hook.GIT_COMMIT.search("git -c x.y=z -C a -C 'b c' commit")
        self.assertEqual(hook.commit_dir("/r", commit.group(1)), os.path.join("/r", "a", "b c"))

    def test_trace_directory(self):
        command = "cd /a && cd b && pushd 'c d' && git commit"
        commit = hook.GIT_COMMIT.search(command)
        self.assertEqual(hook.trace_directory(command, commit.start(), "/start"), os.path.join("/a", "b", "c d"))
        self.assertEqual(hook.trace_directory("git commit", 0, "/start"), "/start")
        for command in (
            "(cd /a) && git commit", "x=$(cd /a; pwd) && git commit", "sh -c 'cd /a && git commit'",
            "{ cd /a; } && git commit", "{ ls; cd /a && git commit; }",
        ):
            commit = hook.GIT_COMMIT.search(command)
            self.assertIsNone(hook.trace_directory(command, commit.start(), "/start"), command)
        for command in ('echo "(" && cd /a && git commit', "echo ${X} {a,b} && cd /a && git commit"):
            commit = hook.GIT_COMMIT.search(command)
            self.assertEqual(hook.trace_directory(command, commit.start(), "/start"), "/a", command)

    def test_commit_dir_with_unresolvable_values(self):
        for command in ('git -C "$R" commit', "git -C $(pwd) commit", "git -C ~other/repo commit", "git -C 'a*' commit"):
            commit = hook.GIT_COMMIT.search(command)
            self.assertIsNotNone(commit, command)
            self.assertIsNone(hook.commit_dir("/r", commit.group(1)), command)

    def test_commit_matches(self):
        for command, count in (
            ("git commit -m x", 1),
            ('git commit -m "explain git commit"', 1),
            ("echo 'git commit'", 0),
            ('echo "$(git commit -m x)"', 1),
            ("echo `git commit -m x`", 1),
            ("bash -lc 'git commit -m x'", 1),
            ('sh -c "git add . && git commit -m x"', 1),
            ("eval 'git commit -m x'", 1),
            ("bash -c \"echo 'git commit'\"", 0),
            ('grep "git commit" . && git commit -m x', 1),
        ):
            self.assertEqual(len(hook.commit_matches(command)), count, command)

    def test_runs_other_commands(self):
        def other(command):
            return hook.runs_other_commands(command, hook.GIT_COMMIT.search(command).start())

        for command in (
            "git mv a b && git commit", "cp -r x y; git commit", "cat > f && git commit", "true && git commit",
            "git log | head && git commit", "x=$(rm f) git commit", "git add `touch f` && git commit",
            "git status &> out && git commit",
        ):
            self.assertTrue(other(command), command)
        for command in (
            "git commit", "FOO=1 git commit", "(git commit)", "git -C a add . && git commit",
            "git stage x && git commit", "cd a && popd && git commit", "git status 2>&1 >/dev/null && git commit",
            "{ git add a; } && git commit",
        ):
            self.assertFalse(other(command), command)

    def test_worktree_forms(self):
        def worktree(command):
            return hook.commits_worktree(command, hook.GIT_COMMIT.search(command))

        for command in ("git commit -va", "git commit -m x path", "git stage . && git commit"):
            self.assertTrue(worktree(command), command)
        for command in (
            "git commit -m x", "git commit -ma", 'git commit -m "use -a flag"', "git commit --amend -m x",
            "git commit -C HEAD", "git commit -F msg.txt", "git commit --fixup HEAD", "git commit -Sabc -m x",
        ):
            self.assertFalse(worktree(command), command)

    def test_message_patterns(self):
        self.assertEqual(hook.extract_messages("git commit -m 'a b'", "."), ["a b"])
        self.assertEqual(hook.extract_messages('git commit -m "a \\"b\\""', "."), ['a \\"b\\"'])
        self.assertEqual(hook.extract_messages("git commit", "."), [])
        self.assertEqual(hook.extract_messages("git commit -F - <<'EOF'\nsubject\nEOF\n", "."), ["subject"])
        self.assertEqual(hook.extract_messages('git commit -am"x y"', "."), ["x y"])
        self.assertEqual(hook.extract_messages("git commit -m 'don'\\''t stop'", "."), ["don't stop"])
        self.assertEqual(hook.extract_messages("git commit -m \"a\"' b'c", "."), ["a bc"])


if __name__ == "__main__":
    unittest.main()
