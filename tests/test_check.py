import datetime
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHECK = os.path.join(ROOT, "skills", "leak-guard", "scripts", "check.py")
sys.path.insert(0, os.path.dirname(CHECK))
import check  # noqa: E402

# このリポジトリ自体を leak-guard で検査したときに当たらないよう、ホームディレクトリを含むパスは組み立てる
HOME_SAMPLE = "/".join(["", "Users", "alice", "src"])
LINUX_HOME_SAMPLE = "/".join(["", "home", "alice", "src"])
SECRET = "acme-internal"
ACCOUNT_ID = "123456789012"

_saved_env = {}


def setUpModule():
    # 本物の git の設定と ~/.claude/leak-guard を読み書きしないよう、HOME と git の設定を一時的なものにする
    home = tempfile.mkdtemp()
    env = {
        "HOME": home,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "Test",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    for key, value in env.items():
        _saved_env[key] = os.environ.get(key)
        os.environ[key] = value


def tearDownModule():
    for key, value in _saved_env.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


def run_git(repo, *args):
    subprocess.run(["git", "-C", repo, *args], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def write(path, content):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    mode = "wb" if isinstance(content, bytes) else "w"
    with open(path, mode) as f:
        f.write(content)


def make_repo(parent, name="repo"):
    repo = os.path.join(parent, name)
    os.makedirs(repo)
    run_git(repo, "init", "-q", "-b", "main")
    return repo


def write_words(home, collected_at=None, words=None):
    collected_at = collected_at or datetime.date.today().isoformat()
    if words is None:
        words = [
            {"word": SECRET, "kind": "repo-name"},
            {"word": "cat", "kind": "org-name"},
            {"word": ACCOUNT_ID, "kind": "aws-account-id"},
        ]
    write(os.path.join(home, "words.json"), json.dumps({"collected_at": collected_at, "words": words, "dropped": []}))


class TempTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.join(self.tmp.name, "leak-guard")
        os.makedirs(self.home)
        os.environ["LEAK_GUARD_HOME"] = self.home
        self.addCleanup(os.environ.pop, "LEAK_GUARD_HOME", None)

    def run_check(self, *args, stdin=""):
        """check.py をコマンドとして実行し、(終了コード, 標準出力, 標準エラー) を返す。"""
        result = subprocess.run(
            [sys.executable, CHECK, *args], input=stdin, capture_output=True, text=True, cwd=self.tmp.name,
        )
        return result.returncode, result.stdout, result.stderr


class FindTest(unittest.TestCase):
    def setUp(self):
        self.matchers = check.compile_words({"words": [
            {"word": SECRET, "kind": "repo-name"},
            {"word": "cat", "kind": "org-name"},
            {"word": ACCOUNT_ID, "kind": "aws-account-id"},
        ]})

    def find(self, text):
        return check.find(check.text_items("f", text), self.matchers)

    def test_word_is_case_insensitive(self):
        self.assertEqual(self.find("see ACME-Internal here"), [("f", 1, "repo-name")])

    def test_word_inside_alphanumerics_is_ignored(self):
        self.assertEqual(self.find("category concat cats"), [])

    def test_word_next_to_symbols_is_found(self):
        self.assertEqual(self.find("x/cat.y"), [("f", 1, "org-name")])

    def test_account_id_is_found_only_by_value(self):
        self.assertEqual(self.find("id: {}".format(ACCOUNT_ID)), [("f", 1, "aws-account-id")])
        self.assertEqual(self.find("id: 210987654321"), [])

    def test_home_paths(self):
        self.assertEqual(self.find(HOME_SAMPLE), [("f", 1, "home-path")])
        self.assertEqual(self.find(LINUX_HOME_SAMPLE), [("f", 1, "home-path")])

    def test_home_path_placeholders_and_shared_are_ignored(self):
        text = "\n".join("/".join(["", "Users", name, "x"]) for name in ("<name>", "$USER", "{user}", "Shared"))
        self.assertEqual(self.find(text), [])

    def test_home_paths_ending_at_the_name(self):
        home = "/".join(["", "Users", "alice"])
        linux_home = "/".join(["", "home", "alice"])
        for text in (home, "cd " + home, '"HOME": "{}"'.format(linux_home), "'{}'".format(home), home + " x"):
            self.assertEqual(self.find(text), [("f", 1, "home-path")], text)
        shared = "/".join(["", "Users", "Shared"])
        for text in (
            shared, shared + "/x", '"{}"'.format(shared), "/".join(["", "Users", "<name>"]),
            "https://example.com/home/about", "https://example.com" + linux_home, "./home/alice", "x/home/alice",
        ):
            self.assertEqual(self.find(text), [], text)
        for text in ("file://" + home, "a:" + linux_home, "(" + home + ")", "~" + linux_home, "=" + home):
            self.assertEqual(self.find(text), [("f", 1, "home-path")], text)

    def test_home_path_exceptions_are_case_insensitive(self):
        container_home = "/".join(["", "home", "node"])
        items = check.text_items("Dockerfile", "WORKDIR {}/app".format(container_home))
        exceptions = [{"repo": "*", "path": "Dockerfile", "word": container_home.upper()}]
        self.assertEqual(check.find(items, self.matchers, exceptions, "r"), [])
        self.assertEqual(len(check.find(items, self.matchers, [], "r")), 1)

    def test_longest_word_wins_at_the_same_position(self):
        matcher = check.compile_words({"words": [
            {"word": "acme", "kind": "org-name"},
            {"word": "billing", "kind": "repo-name"},
            {"word": "acme-billing", "kind": "repo-name"},
        ]})
        found = list(check.scan(check.text_items("f", "see ACME-Billing and acme"), matcher))
        self.assertEqual(found, [("f", 1, "repo-name", "acme-billing"), ("f", 1, "org-name", "acme")])
        exceptions = [{"repo": "*", "path": "f", "word": "acme-billing"}]
        self.assertEqual(check.find(check.text_items("f", "see acme-billing"), matcher, exceptions, "r"), [])

    def test_longer_word_that_fails_the_boundary_falls_back_to_shorter(self):
        matcher = check.compile_words({"words": [
            {"word": "acme", "kind": "org-name"},
            {"word": "acme-b", "kind": "repo-name"},
        ]})
        self.assertEqual(check.find(check.text_items("f", "acme-billing"), matcher), [("f", 1, "org-name")])

    def test_words_sharing_prefixes(self):
        matcher = check.compile_words({"words": [
            {"word": w, "kind": "k-" + w} for w in ("ab", "abc", "abcd", "abx", "b", "a.b")
        ]})
        found = [word for _n, _l, _k, word in check.scan(check.text_items("f", "ABCD abce abx abz ab. b a.b"), matcher)]
        self.assertEqual(found, ["abcd", "abx", "ab", "b", "a.b"])

    def test_no_words_still_checks_home_paths(self):
        matcher = check.compile_words({"words": []})
        self.assertEqual(check.find(check.text_items("f", HOME_SAMPLE), matcher), [("f", 1, "home-path")])

    def test_same_kind_on_one_line_is_reported_once(self):
        self.assertEqual(self.find("{0} {0}".format(SECRET)), [("f", 1, "repo-name")])

    def test_exception_matches_repo_path_and_word(self):
        items = check.text_items("docs/a.md", SECRET)
        exceptions = [{"repo": "github.com/example/public", "path": "docs/*.md", "word": SECRET.upper()}]
        self.assertEqual(check.find(items, self.matchers, exceptions, "github.com/example/public"), [])
        self.assertEqual(len(check.find(items, self.matchers, exceptions, "github.com/example/other")), 1)
        self.assertEqual(len(check.find(check.text_items("src/a.md", SECRET), self.matchers, exceptions,
                                        "github.com/example/public")), 1)

    def test_exception_for_all_repos(self):
        items = check.text_items("docs/a.md", SECRET)
        exceptions = [{"repo": "*", "path": "docs/*", "word": SECRET}]
        self.assertEqual(check.find(items, self.matchers, exceptions, "anything"), [])

    def test_format_hit(self):
        self.assertEqual(check.format_hit(("a.txt", 3, "repo-name")), "a.txt:3: repo-name")
        self.assertEqual(check.format_hit(("a.txt", None, "repo-name")), "a.txt: repo-name (path)")


class HelperTest(unittest.TestCase):
    def test_normalize_remote(self):
        expected = "github.com/example/public-repo"
        for url in (
            "git@github.com:example/public-repo.git",
            "https://github.com/example/public-repo.git",
            "https://github.com/example/public-repo",
            "ssh://git@github.com/example/public-repo.git",
            "https://user@GitHub.com/example/public-repo/",
        ):
            self.assertEqual(check.normalize_remote(url), expected, url)

    def test_data_dir_expands_home_and_makes_absolute(self):
        saved = os.environ.get("LEAK_GUARD_HOME")
        self.addCleanup(lambda: os.environ.__setitem__("LEAK_GUARD_HOME", saved) if saved is not None
                        else os.environ.pop("LEAK_GUARD_HOME", None))
        os.environ["LEAK_GUARD_HOME"] = os.path.join("~", "lg")
        self.assertEqual(check.data_dir(), os.path.join(os.path.expanduser("~"), "lg"))
        os.environ["LEAK_GUARD_HOME"] = "relative"
        self.assertEqual(check.data_dir(), os.path.abspath("relative"))
        del os.environ["LEAK_GUARD_HOME"]
        self.assertEqual(check.data_dir(), os.path.join(os.path.expanduser("~"), ".claude", "leak-guard"))

    def test_is_stale(self):
        today = datetime.date(2026, 12, 2)
        self.assertFalse(check.is_stale("2026-11-02", today))
        self.assertTrue(check.is_stale("2026-11-01", today))
        self.assertTrue(check.is_stale(None, today))


class GitModesTest(TempTestCase):
    def setUp(self):
        super().setUp()
        write_words(self.home)
        self.repo = make_repo(self.tmp.name)
        write(os.path.join(self.repo, "base.txt"), "line1\n{}\nline3\n".format(SECRET))
        write(os.path.join(self.repo, ".gitignore"), "ignored.txt\n")
        run_git(self.repo, "add", ".")
        run_git(self.repo, "commit", "-q", "-m", "init")

    def test_staged_reports_added_lines_and_paths_without_the_word(self):
        write(os.path.join(self.repo, "notes.txt"), "a\nb\nuses {} here\n".format(SECRET))
        write(os.path.join(self.repo, "dir", SECRET + ".txt"), "clean\n")
        write(os.path.join(self.repo, "with space.txt"), HOME_SAMPLE + "\n")
        run_git(self.repo, "add", ".")
        code, out, err = self.run_check("staged", "--repo", self.repo)
        self.assertEqual(code, 1)
        self.assertEqual(sorted(out.splitlines()), sorted([
            "notes.txt:3: repo-name",
            "dir/{}.txt: repo-name (path)".format(SECRET),
            "with space.txt:1: home-path",
        ]))
        self.assertNotIn(SECRET, out.replace("dir/{}.txt".format(SECRET), ""))
        self.assertNotIn(SECRET, err)
        self.assertNotIn("alice", out + err)

    def test_staged_ignores_removed_lines_and_unstaged_changes(self):
        write(os.path.join(self.repo, "base.txt"), "line1\nline3\n")
        run_git(self.repo, "add", ".")
        write(os.path.join(self.repo, "unstaged.txt"), SECRET)
        code, out, _ = self.run_check("staged", "--repo", self.repo)
        self.assertEqual((code, out), (0, ""))

    def test_staged_reports_line_numbers_in_modified_file(self):
        write(os.path.join(self.repo, "base.txt"), "line1\n{}\nline3\nnew {}\n".format(SECRET, ACCOUNT_ID))
        run_git(self.repo, "add", ".")
        _, out, _ = self.run_check("staged", "--repo", self.repo)
        self.assertEqual(out.splitlines(), ["base.txt:4: aws-account-id"])

    def test_staged_reports_renamed_path(self):
        run_git(self.repo, "mv", "base.txt", SECRET + ".txt")
        _, out, _ = self.run_check("staged", "--repo", self.repo)
        self.assertEqual(out.splitlines(), ["{}.txt: repo-name (path)".format(SECRET)])

    def test_staged_skips_binary_files(self):
        write(os.path.join(self.repo, "bin.dat"), b"\0\1" + SECRET.encode())
        run_git(self.repo, "add", ".")
        code, out, _ = self.run_check("staged", "--repo", self.repo)
        self.assertEqual((code, out), (0, ""))

    def test_staged_line_starting_with_plus_signs(self):
        write(os.path.join(self.repo, "plus.txt"), "++ {}\n".format(SECRET))
        run_git(self.repo, "add", ".")
        _, out, _ = self.run_check("staged", "--repo", self.repo)
        self.assertEqual(out.splitlines(), ["plus.txt:1: repo-name"])

    def test_worktree_includes_unstaged_and_untracked_but_not_ignored(self):
        write(os.path.join(self.repo, "staged.txt"), SECRET)
        run_git(self.repo, "add", "staged.txt")
        write(os.path.join(self.repo, "base.txt"), "line1\n{}\nline3\n{}\n".format(SECRET, HOME_SAMPLE))
        write(os.path.join(self.repo, "untracked.txt"), "x\n" + SECRET)
        write(os.path.join(self.repo, "ignored.txt"), SECRET)
        code, out, _ = self.run_check("worktree", "--repo", self.repo)
        self.assertEqual(code, 1)
        self.assertEqual(sorted(out.splitlines()), sorted([
            "staged.txt:1: repo-name",
            "base.txt:4: home-path",
            "untracked.txt:2: repo-name",
        ]))

    def test_tree_checks_tracked_files(self):
        write(os.path.join(self.repo, "untracked.txt"), SECRET)
        code, out, _ = self.run_check("tree", self.repo)
        self.assertEqual((code, out.splitlines()), (1, ["base.txt:2: repo-name"]))

    def test_tree_of_subdirectory_uses_paths_from_repo_root(self):
        write(os.path.join(self.repo, "docs", "sub", "a.md"), "ok\n" + SECRET)
        write(os.path.join(self.repo, "other", "b.md"), SECRET)
        run_git(self.repo, "add", ".")
        code, out, _ = self.run_check("tree", os.path.join(self.repo, "docs"))
        self.assertEqual((code, out.splitlines()), (1, ["docs/sub/a.md:2: repo-name"]))

    def test_tree_of_subdirectory_applies_exceptions_written_from_repo_root(self):
        write(os.path.join(self.repo, "docs", "a.md"), SECRET)
        run_git(self.repo, "add", ".")
        write(os.path.join(self.home, "exceptions.json"), json.dumps(
            [{"repo": "*", "path": "docs/*.md", "word": SECRET}]))
        code, out, _ = self.run_check("tree", os.path.join(self.repo, "docs"))
        self.assertEqual((code, out), (0, ""))

    def test_tree_of_subdirectory_checks_paths_from_repo_root(self):
        write(os.path.join(self.repo, SECRET, "a.txt"), "clean\n")
        run_git(self.repo, "add", ".")
        code, out, _ = self.run_check("tree", os.path.join(self.repo, SECRET))
        self.assertEqual((code, out.splitlines()), (1, ["{}/a.txt: repo-name (path)".format(SECRET)]))

    def test_exceptions_use_origin_url(self):
        run_git(self.repo, "remote", "add", "origin", "git@github.com:example/public-repo.git")
        write(os.path.join(self.home, "exceptions.json"), json.dumps(
            [{"repo": "github.com/example/public-repo", "path": "*.txt", "word": SECRET}]))
        code, out, _ = self.run_check("tree", self.repo)
        self.assertEqual((code, out), (0, ""))

    def test_repo_id(self):
        self.assertEqual(check.repo_id(self.repo), os.path.realpath(self.repo))
        run_git(self.repo, "remote", "add", "origin", "https://github.com/example/public-repo.git")
        self.assertEqual(check.repo_id(self.repo), "github.com/example/public-repo")


class InitialCommitTest(TempTestCase):
    def test_staged_and_worktree_before_first_commit(self):
        write_words(self.home)
        repo = make_repo(self.tmp.name)
        write(os.path.join(repo, "a.txt"), SECRET)
        run_git(repo, "add", "a.txt")
        write(os.path.join(repo, "b.txt"), SECRET)
        self.assertEqual(self.run_check("staged", "--repo", repo)[1].splitlines(), ["a.txt:1: repo-name"])
        self.assertEqual(sorted(self.run_check("worktree", "--repo", repo)[1].splitlines()),
                         ["a.txt:1: repo-name", "b.txt:1: repo-name"])


class AddExceptionTest(TempTestCase):
    def setUp(self):
        super().setUp()
        write_words(self.home, words=[
            {"word": "acme", "kind": "org-name"},
            {"word": "acme-billing", "kind": "repo-name"},
            {"word": ACCOUNT_ID, "kind": "aws-account-id"},
        ])
        self.repo = make_repo(self.tmp.name)
        run_git(self.repo, "remote", "add", "origin", "https://github.com/example/public-repo.git")
        write(os.path.join(self.repo, "docs", "acme.md"), "see ACME-Billing\nand acme\nid {}\n{}\n".format(
            ACCOUNT_ID, HOME_SAMPLE))
        self.exceptions_path = os.path.join(self.home, "exceptions.json")

    def read_exceptions(self):
        with open(self.exceptions_path, encoding="utf-8") as f:
            return json.load(f)

    def test_adds_each_word_found_in_contents_and_path(self):
        code, out, err = self.run_check("add-exception", "--repo", self.repo, "docs/acme.md")
        self.assertEqual(code, 0, err)
        self.assertEqual(out.splitlines(), [
            "added aws-account-id: 1",
            "added home-path: 1",
            "added org-name: 1",
            "added repo-name: 1",
            "added: 4",
        ])
        self.assertNotIn("acme", (out + err).lower())
        self.assertNotIn("alice", out + err)
        repo = "github.com/example/public-repo"
        self.assertEqual(self.read_exceptions(), [
            {"repo": repo, "path": "docs/acme.md", "word": "acme"},
            {"repo": repo, "path": "docs/acme.md", "word": "acme-billing"},
            {"repo": repo, "path": "docs/acme.md", "word": ACCOUNT_ID},
            {"repo": repo, "path": "docs/acme.md", "word": "/".join(["", "Users", "alice"])},
        ])
        run_git(self.repo, "add", ".")
        code, out, _ = self.run_check("staged", "--repo", self.repo)
        self.assertEqual((code, out), (0, ""))

    def test_does_not_add_duplicates_and_keeps_existing_entries(self):
        existing = [{"repo": "*", "path": "other/*", "word": "x"}]
        write(self.exceptions_path, json.dumps(existing))
        self.run_check("add-exception", "--repo", self.repo, "docs/acme.md")
        code, out, _ = self.run_check("add-exception", "--repo", self.repo, "./docs/acme.md")
        self.assertEqual((code, out.splitlines()), (0, ["added: 0"]))
        self.assertEqual(len(self.read_exceptions()), 5)
        self.assertEqual(self.read_exceptions()[0], existing[0])

    def test_path_relative_to_repository_root_from_another_directory(self):
        sub = os.path.join(self.repo, "docs")
        code, out, _ = self.run_check("add-exception", "--repo", sub, "docs/acme.md")
        self.assertEqual(code, 0)
        self.assertIn("added: 4", out.splitlines())

    def test_broken_exceptions_file_is_not_overwritten(self):
        write(self.exceptions_path, "[broken")
        code, out, err = self.run_check("add-exception", "--repo", self.repo, "docs/acme.md")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("cannot read exceptions.json", err)
        with open(self.exceptions_path, encoding="utf-8") as f:
            self.assertEqual(f.read(), "[broken")

    def test_missing_file_changes_nothing(self):
        code, _, err = self.run_check("add-exception", "--repo", self.repo, "docs/acme.md", "nope.md")
        self.assertEqual(code, 2)
        self.assertIn("nope.md", err)
        self.assertFalse(os.path.exists(self.exceptions_path))

    def test_missing_word_list(self):
        os.remove(os.path.join(self.home, "words.json"))
        code, _, err = self.run_check("add-exception", "--repo", self.repo, "docs/acme.md")
        self.assertEqual(code, 2)
        self.assertIn("word list not found", err)


class OtherModesTest(TempTestCase):
    def test_tree_outside_git(self):
        write_words(self.home)
        directory = os.path.join(self.tmp.name, "plain")
        write(os.path.join(directory, "sub", "a.txt"), "ok\n" + SECRET)
        code, out, _ = self.run_check("tree", directory)
        self.assertEqual((code, out.splitlines()), (1, ["sub/a.txt:2: repo-name"]))

    def test_files(self):
        write_words(self.home)
        path = os.path.join(self.tmp.name, "a.txt")
        write(path, SECRET)
        code, out, _ = self.run_check("files", path)
        self.assertEqual((code, out.splitlines()), (1, ["{}:1: repo-name".format(path)]))

    def test_files_without_base_checks_only_contents(self):
        write_words(self.home)
        path = os.path.join(self.tmp.name, SECRET, "a.txt")
        write(path, "clean\n")
        self.assertEqual(self.run_check("files", path), (0, "", ""))

    def test_files_with_base_checks_relative_paths(self):
        write_words(self.home)
        base = os.path.join(self.tmp.name, SECRET)
        path = os.path.join(base, "sub", SECRET + ".txt")
        write(path, "ok\n" + SECRET)
        code, out, _ = self.run_check("files", "--base", base, path)
        self.assertEqual((code, out.splitlines()), (1, [
            "sub/{}.txt: repo-name (path)".format(SECRET),
            "sub/{}.txt:2: repo-name".format(SECRET),
        ]))

    def test_files_with_relative_arguments(self):
        write_words(self.home)
        write(os.path.join(self.tmp.name, "base", SECRET + ".txt"), "clean\n")
        code, out, _ = self.run_check("files", "--base", "base", os.path.join("base", SECRET + ".txt"))
        self.assertEqual((code, out.splitlines()), (1, ["{}.txt: repo-name (path)".format(SECRET)]))

    def test_files_outside_base_check_only_contents(self):
        write_words(self.home)
        base = os.path.join(self.tmp.name, "base")
        os.makedirs(base)
        path = os.path.join(self.tmp.name, SECRET + ".txt")
        write(path, "ok\n" + SECRET)
        code, out, _ = self.run_check("files", "--base", base, path)
        self.assertEqual((code, out.splitlines()), (1, ["{}:2: repo-name".format(path)]))

    def test_files_walks_directories_except_git(self):
        write_words(self.home)
        base = os.path.join(self.tmp.name, "skill")
        write(os.path.join(base, "SKILL.md"), "clean\n")
        write(os.path.join(base, "scripts", "run.py"), "x = '{}'\n".format(SECRET))
        write(os.path.join(base, ".git", "config"), SECRET)
        code, out, err = self.run_check("files", "--base", self.tmp.name, base)
        self.assertEqual((code, out.splitlines(), err), (1, ["skill/scripts/run.py:1: repo-name"], ""))

    def test_files_follows_linked_directories(self):
        write_words(self.home)
        base = os.path.join(self.tmp.name, "dotclaude")
        os.makedirs(os.path.join(base, "skills"))
        real = os.path.join(self.tmp.name, "real-skill")
        write(os.path.join(real, "scripts", "run.sh"), "echo {}\n".format(SECRET))
        os.symlink(real, os.path.join(base, "skills", "myskill"))
        code, out, err = self.run_check("files", "--base", base, os.path.join(base, "skills"))
        self.assertEqual((code, out.splitlines(), err), (1, ["skills/myskill/scripts/run.sh:1: repo-name"], ""))

    def test_files_stops_on_link_cycles(self):
        write_words(self.home)
        base = os.path.join(self.tmp.name, "cycle")
        write(os.path.join(base, "sub", "a.txt"), SECRET)
        os.symlink(base, os.path.join(base, "sub", "loop"))
        code, out, err = self.run_check("files", "--base", self.tmp.name, base)
        self.assertEqual((code, out.splitlines(), err), (1, ["cycle/sub/a.txt:1: repo-name"], ""))

    def test_files_checks_each_name_of_the_same_directory(self):
        write_words(self.home)
        base = os.path.join(self.tmp.name, "base")
        write(os.path.join(base, "real", "a.txt"), SECRET)
        os.symlink(os.path.join(base, "real"), os.path.join(base, "link"))
        code, out, err = self.run_check("files", "--base", base, base)
        self.assertEqual((code, out.splitlines(), err), (1, ["link/a.txt:1: repo-name", "real/a.txt:1: repo-name"], ""))

    def test_files_reports_missing_paths(self):
        write_words(self.home)
        path = os.path.join(self.tmp.name, "a.txt")
        write(path, SECRET)
        missing = os.path.join(self.tmp.name, "missing.txt")
        code, out, err = self.run_check("files", path, missing)
        self.assertEqual(code, 2)
        self.assertEqual(out.splitlines(), ["{}:1: repo-name".format(path)])
        self.assertEqual(err.splitlines(), ["leak-guard: cannot read {}".format(missing)])

    def test_broken_data_file_is_reported_without_contents(self):
        write_words(self.home)
        write(os.path.join(self.home, "exceptions.json"), '["{}",]'.format(SECRET))
        code, out, err = self.run_check("text", stdin="x")
        self.assertEqual((code, out), (2, ""))
        self.assertIn("cannot read exceptions.json (JSONDecodeError)", err)
        self.assertNotIn(SECRET, err)

    def test_text_from_stdin(self):
        write_words(self.home)
        code, out, err = self.run_check("text", stdin="ok\nmention {}\n".format(SECRET))
        self.assertEqual((code, out.splitlines()), (1, ["-:2: repo-name"]))
        self.assertNotIn(SECRET, out + err)

    def test_clean_text_exits_successfully(self):
        write_words(self.home)
        self.assertEqual(self.run_check("text", stdin="nothing here\n"), (0, "", ""))

    def test_missing_word_list(self):
        code, out, err = self.run_check("text", stdin=SECRET)
        self.assertEqual((code, out), (2, ""))
        self.assertIn("word list not found", err)

    def test_stale_word_list_warns_but_still_checks(self):
        write_words(self.home, collected_at="2000-01-01")
        code, out, err = self.run_check("text", stdin=SECRET)
        self.assertEqual((code, out.splitlines()), (1, ["-:1: repo-name"]))
        self.assertEqual(len(err.splitlines()), 1)
        self.assertIn("more than 30 days old", err)

    def test_staged_outside_git_fails_without_traceback(self):
        write_words(self.home)
        code, _, err = self.run_check("staged", "--repo", self.tmp.name)
        self.assertEqual(code, 2)
        self.assertNotIn("Traceback", err)

    def test_main_can_be_called_in_process(self):
        write_words(self.home)
        out, err = io.StringIO(), io.StringIO()
        directory = os.path.join(self.tmp.name, "plain")
        write(os.path.join(directory, "a.txt"), "clean")
        with redirect_stdout(out), redirect_stderr(err):
            self.assertEqual(check.main(["tree", directory]), 0)


if __name__ == "__main__":
    unittest.main()
