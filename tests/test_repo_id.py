"""check.py と collect.py が、同じリポジトリに同じ値を返すことを確かめる。

repos.json と exceptions.json の値は collect.py が書き、check.py と hook が読んで照らすので、2 つの実装が食い違うと一覧や例外が効かなくなる。
"""
import importlib.util
import os
import tempfile
import unittest

from test_check import make_repo, run_git
from test_check import setUpModule, tearDownModule  # noqa: F401

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "skills", "leak-guard", "scripts")


def load(name):
    spec = importlib.util.spec_from_file_location("leak_guard_" + name, os.path.join(SCRIPTS, name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check = load("check")
collect = load("collect")

URLS = [
    "https://github.com/example/public-repo.git",
    "https://github.com/example/public-repo",
    "https://github.com/example/public-repo/",
    "git@github.com:example/public-repo.git",
    "git@github.com:example/public-repo",
    "github.com:example/public-repo.git",
    "ssh://git@github.com/example/public-repo.git",
    "ssh://git@github.com:22/example/public-repo.git",
    "https://GitHub.COM/example/public-repo.git",
    "git@GitHub.com:example/public-repo.git",
    "https://github.com:443/example/public-repo.git",
    "https://user:token@github.com/example/public-repo.git",
    "https://user@github.com/example/public-repo.git",
    "git://git.example.com/group/sub/repo.git",
    "file:///srv/git/repo.git",
    "/srv/git/repo.git",
    "../repo",
    "./repo.git",
    "https://github.com/",
    "https://[::1/example/repo.git",
    "  https://github.com/example/public-repo.git\n",
]


class NormalizeRemoteTest(unittest.TestCase):
    def test_same_result_as_collect(self):
        for url in URLS:
            self.assertEqual(check.normalize_remote(url), collect.normalize_remote(url), repr(url))

    def test_expected_values(self):
        self.assertEqual(check.normalize_remote(URLS[0]), "github.com/example/public-repo")
        self.assertEqual(check.normalize_remote("https://user:token@GitHub.com:443/example/public-repo.git"),
                         "github.com/example/public-repo")
        self.assertIsNone(check.normalize_remote("file:///srv/git/repo.git"))
        self.assertIsNone(check.normalize_remote("/srv/git/repo.git"))


class DataDirTest(unittest.TestCase):
    def setUp(self):
        saved = os.environ.get("LEAK_GUARD_HOME")
        if saved is None:
            self.addCleanup(os.environ.pop, "LEAK_GUARD_HOME", None)
        else:
            self.addCleanup(os.environ.__setitem__, "LEAK_GUARD_HOME", saved)

    def test_same_result_as_collect(self):
        for value in (None, "", os.path.join("~", "lg"), "~", "relative/lg", "/abs/lg/", "/abs/../lg"):
            if value is None:
                os.environ.pop("LEAK_GUARD_HOME", None)
            else:
                os.environ["LEAK_GUARD_HOME"] = value
            with self.subTest(value=value):
                self.assertEqual(check.data_dir(), collect.data_dir())


class RepoIdTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.repo = make_repo(self.tmp.name)

    def assertSameId(self):
        self.assertEqual(check.repo_id(self.repo), collect.repo_id(self.repo)[0])
        sub = os.path.join(self.repo, "sub")
        os.makedirs(sub, exist_ok=True)
        self.assertEqual(check.repo_id(sub), collect.repo_id(sub)[0])

    def test_without_origin(self):
        self.assertSameId()
        self.assertEqual(check.repo_id(self.repo), os.path.realpath(self.repo))

    def test_with_each_origin(self):
        run_git(self.repo, "remote", "add", "origin", URLS[0])
        for url in URLS:
            run_git(self.repo, "remote", "set-url", "origin", url.strip())
            with self.subTest(url=url):
                self.assertSameId()


if __name__ == "__main__":
    unittest.main()
