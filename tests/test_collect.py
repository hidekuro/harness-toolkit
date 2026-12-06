"""skills/leak-guard/scripts/collect.py のテスト。

集め先のコマンド (gh・mkr・gcloud) は PATH の先頭に置いた偽のコマンドで、設定のファイルは一時的な HOME で試し、本物の環境には触れない。
"""

import importlib.util
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "skills", "leak-guard", "scripts", "collect.py")

spec = importlib.util.spec_from_file_location("leak_guard_collect", SCRIPT)
collect = importlib.util.module_from_spec(spec)
spec.loader.exec_module(collect)

# 偽のコマンドは、引数を <名前>.log に書き、<名前>.json の [パターン, 標準出力, 終了コード] の並びで最初に当たったものを返す
FAKE_COMMAND = """#!{python}
import fnmatch, json, os, sys
here = os.path.dirname(os.path.abspath(__file__))
name = os.path.basename(__file__)
args = " ".join(sys.argv[1:])
with open(os.path.join(here, name + ".log"), "a") as f:
    f.write(args + "\\n")
with open(os.path.join(here, name + ".json")) as f:
    rules = json.load(f)
for pattern, out, code in rules:
    if fnmatch.fnmatchcase(args, pattern):
        sys.stdout.write(out)
        sys.exit(code)
sys.stderr.write("unexpected arguments\\n")
sys.exit(1)
"""


def encode(path):
    return re.sub(r"[^A-Za-z0-9]", "-", path)


class Sandbox:
    """一時的な HOME・データの置き場所・偽のコマンドだけの PATH を用意する。"""

    def __init__(self):
        self.root = tempfile.mkdtemp()
        self.home = os.path.join(self.root, "home")
        self.data = os.path.join(self.root, "data")
        self.bin = os.path.join(self.root, "bin")
        os.makedirs(self.home)
        os.makedirs(self.bin)
        # git だけは本物を使うので、PATH に置く。gh・mkr・gcloud・aws は、偽のコマンドを置いたときだけ見つかる
        os.symlink(shutil.which("git"), os.path.join(self.bin, "git"))
        self.env = {
            "HOME": self.home,
            "LEAK_GUARD_HOME": self.data,
            "PATH": self.bin,
            "GIT_CONFIG_NOSYSTEM": "1",
            "LANG": "C.UTF-8",
        }

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)

    def fake(self, name, rules):
        path = os.path.join(self.bin, name)
        with open(path, "w") as f:
            f.write(FAKE_COMMAND.format(python=sys.executable))
        os.chmod(path, 0o755)
        with open(path + ".json", "w") as f:
            json.dump(rules, f)

    def calls(self, name):
        path = os.path.join(self.bin, name + ".log")
        if not os.path.exists(path):
            return []
        with open(path) as f:
            return f.read().splitlines()

    def write(self, relative, content):
        path = os.path.join(self.home, relative)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            f.write(content if isinstance(content, str) else json.dumps(content))
        return path

    def git(self, *args):
        subprocess.run(["git"] + list(args), env=self.env, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def repo(self, relative, origin=None):
        path = os.path.join(self.home, relative)
        os.makedirs(path)
        self.git("init", "-q", path)
        if origin:
            self.git("-C", path, "remote", "add", "origin", origin)
        return path

    def project(self, path):
        """Claude Code がその作業ディレクトリで使ったように、~/.claude/projects/ にディレクトリを作る。"""
        os.makedirs(os.path.join(self.home, ".claude", "projects", encode(path)))

    def run(self, *args):
        return subprocess.run(
            [sys.executable, SCRIPT] + list(args),
            env=self.env,
            cwd=self.home,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            universal_newlines=True,
        )

    def load(self, name):
        with open(os.path.join(self.data, name)) as f:
            return json.load(f)


AWS_CONFIG = """[default]
region = us-east-1

[profile acme-prod-admin]
sso_session = acme-sso
sso_account_id = 111122223333
sso_role_name = Admin

[profile acme-legacy]
role_arn = arn:aws:iam::444455556666:role/Deploy
source_profile = default

[sso-session acme-sso]
sso_start_url = https://acme-portal.awsapps.example/start
sso_region = us-east-1
"""

GCLOUD_CONFIGURATIONS = [
    {"name": "default", "properties": {"core": {"project": "acme-sandbox-1234", "account": "dev@acme.example"}}},
    {"name": "acme-data", "properties": {"core": {"project": "acme-analytics", "account": "someone@gmail.com"}}},
]


class CollectTest(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox()
        self.addCleanup(self.box.cleanup)

    def setup_full_environment(self):
        box = self.box
        box.write(".aws/config", AWS_CONFIG)
        box.write(".gitconfig", "[user]\n\temail = me@gmail.com\n")
        box.fake("mkr", [["org", '{"name": "acme-monitor", "displayName": "Acme"}\n', 0]])
        box.fake(
            "gh",
            [
                ["api user --jq .login", "example-user\n", 0],
                ["api --paginate user/orgs --jq *", "acme-corp\n", 0],
                [
                    "api --paginate orgs/acme-corp/repos*",
                    "acme-billing\tprivate\nwidget-store\tinternal\nwidget-sdk\tpublic\n",
                    0,
                ],
            ],
        )
        box.fake("gcloud", [["config configurations list --format=json", json.dumps(GCLOUD_CONFIGURATIONS), 0]])

        widget = box.repo("work/acme-widget", "git@github.com:acme-corp/acme-widget.git")
        box.git("-C", widget, "config", "user.email", "dev@corp-mail.example")
        box.project(widget)
        box.project(os.path.join(box.home, "work", "gone-project"))
        os.makedirs(os.path.join(box.home, "example-user"))
        box.project(os.path.join(box.home, "example-user"))
        box.project("/private/tmp/scratch-dir")

        box.write(
            ".claude/plugins/known_marketplaces.json",
            {
                "acme-tools": {"source": {"source": "git", "url": "https://git.acme-intra.example/tools/marketplace.git"}},
                "claude-plugins-official": {"source": {"source": "github", "repo": "anthropics/claude-plugins-official"}},
            },
        )
        box.write(".claude/settings.json", {"enabledPlugins": {"helper@acme-tools": True}})
        box.write(
            ".claude.json",
            {
                "mcpServers": {"acme-search": {"type": "http", "url": "https://mcp.acme-intra.example/sse"}},
                "projects": {"/somewhere": {"mcpServers": {"local-db": {"command": "db-server"}}}},
            },
        )

    def candidates(self):
        return {(w["word"], w["kind"]) for w in self.box.load("candidates.json")["words"]}

    def test_collects_from_every_source(self):
        self.setup_full_environment()
        result = self.box.run("collect")
        self.assertEqual(result.returncode, 0, result.stderr)
        found = self.candidates()
        expected = {
            ("acme-prod-admin", "aws-profile"),
            ("acme", "aws-profile"),
            ("prod", "aws-profile"),
            ("admin", "aws-profile"),
            ("acme-legacy", "aws-profile"),
            ("acme-sso", "aws-profile"),
            ("111122223333", "aws-account-id"),
            ("444455556666", "aws-account-id"),
            ("https://acme-portal.awsapps.example/start", "sso-url"),
            ("acme-monitor", "mackerel-org"),
            ("acme-corp", "org-name"),
            ("acme-billing", "repo-name"),
            ("billing", "repo-name"),
            ("widget-store", "repo-name"),
            ("store", "repo-name"),
            ("acme-data", "gcloud-config"),
            ("acme-sandbox-1234", "gcloud-project"),
            ("acme-analytics", "gcloud-project"),
            ("acme.example", "email-domain"),
            ("corp-mail.example", "email-domain"),
            ("work", "project-dir"),
            ("acme-widget", "project-dir"),
            ("gone-project", "project-dir"),
            ("acme-tools", "marketplace"),
            ("claude-plugins-official", "marketplace"),
            ("acme-search", "mcp-server"),
            ("local-db", "mcp-server"),
            ("acme-portal.awsapps.example", "domain"),
            ("git.acme-intra.example", "domain"),
            ("mcp.acme-intra.example", "domain"),
        }
        self.assertEqual(expected - found, set())

    def test_drops_words_mechanically(self):
        self.setup_full_environment()
        self.box.run("collect")
        words = {word.lower() for word, _ in self.candidates()}
        # 3 文字以下・数字だけ・本人のアカウント名・公開のリポジトリ名に出る語・default・フリーメールのドメイン
        for dropped in ("sso", "sdk", "1234", "example-user", "widget", "widget-sdk", "default", "gmail.com", "scratch-dir"):
            self.assertNotIn(dropped, words)

    def test_org_name_survives_public_repo_names(self):
        box = self.box
        box.fake(
            "gh",
            [
                ["api user --jq .login", "example-user\n", 0],
                ["api --paginate user/orgs --jq *", "acme\n", 0],
                ["api --paginate orgs/acme/repos*", "acme-sdk\tpublic\nacme-secret\tprivate\n", 0],
            ],
        )
        box.run("collect")
        found = self.candidates()
        self.assertIn(("acme", "org-name"), found)
        self.assertIn(("acme-secret", "repo-name"), found)
        self.assertIn(("secret", "repo-name"), found)
        self.assertNotIn("acme-sdk", {word for word, _ in found})

    def test_stdout_has_no_words(self):
        self.setup_full_environment()
        result = self.box.run("collect")
        output = result.stdout + result.stderr
        for word in ("acme", "111122223333", "billing", "widget", "example-user", "corp-mail", "gone-project"):
            self.assertNotIn(word, output)
        self.assertIn("gh: used (1 organizations, 2 private or internal repositories; all pages fetched)", result.stdout)
        self.assertIn("repo-name: 4 / 4", result.stdout)

    def test_gh_pages_through_all_results(self):
        self.setup_full_environment()
        self.box.run("collect")
        calls = self.box.calls("gh")
        self.assertIn("api --paginate user/orgs --jq .[].login", calls)
        self.assertTrue(any(c.startswith("api --paginate orgs/acme-corp/repos?per_page=100&type=all ") for c in calls))
        sources = {s["source"]: s for s in self.box.load("candidates.json")["sources"]}
        self.assertTrue(sources["gh"]["complete"])

    def test_gh_reports_incomplete_listing(self):
        self.box.fake(
            "gh",
            [
                ["api user --jq .login", "example-user\n", 0],
                ["api --paginate user/orgs --jq *", "acme-corp\nacme-labs\n", 0],
                ["api --paginate orgs/acme-corp/repos*", "acme-billing\tprivate\n", 0],
                ["api --paginate orgs/acme-labs/repos*", "", 1],
            ],
        )
        result = self.box.run("collect")
        self.assertIn("repository list failed for 1 organizations, so it is incomplete", result.stdout)
        sources = {s["source"]: s for s in self.box.load("candidates.json")["sources"]}
        self.assertFalse(sources["gh"]["complete"])

    def test_skips_missing_tools_and_files(self):
        result = self.box.run("collect")
        self.assertEqual(result.returncode, 0, result.stderr)
        for line in (
            "aws-config: skipped (file not found)",
            "mkr: skipped (command not found)",
            "gh: skipped (command not found)",
            "gcloud: skipped (command not found)",
            "claude-projects: skipped (not found)",
            "claude-config: skipped (files not found)",
        ):
            self.assertIn(line, result.stdout)
        self.assertEqual(self.box.load("candidates.json")["words"], [])
        with open(os.path.join(self.box.data, ".gitignore")) as f:
            self.assertEqual(f.read(), "*\n")

    def test_skips_unauthenticated_tools(self):
        self.box.fake("gh", [["api user*", "", 1]])
        self.box.fake("mkr", [["org", "", 1]])
        self.box.fake("gcloud", [["*", "", 1]])
        result = self.box.run("collect")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gh: skipped (command failed", result.stdout)
        self.assertIn("mkr: skipped (command failed", result.stdout)
        self.assertIn("gcloud: skipped (command failed", result.stdout)

    def test_never_runs_aws(self):
        self.box.fake("aws", [["*", "", 0]])
        self.box.write(".aws/config", AWS_CONFIG)
        self.box.run("collect")
        self.assertEqual(self.box.calls("aws"), [])

    def test_marks_known_words(self):
        self.setup_full_environment()
        os.makedirs(self.box.data)
        with open(os.path.join(self.box.data, "words.json"), "w") as f:
            json.dump(
                {
                    "collected_at": "2026-01-01",
                    "words": [{"word": "acme-billing", "kind": "repo-name"}],
                    "dropped": [{"word": "Billing", "reason": "general-term"}],
                },
                f,
            )
        result = self.box.run("collect")
        known = {w["word"]: w["known"] for w in self.box.load("candidates.json")["words"]}
        self.assertTrue(known["acme-billing"])
        self.assertTrue(known["billing"])
        self.assertFalse(known["widget-store"])
        self.assertIn("repo-name: 2 / 4", result.stdout)

    def test_refuses_data_dir_inside_git_repository(self):
        repo = self.box.repo("dotfiles")
        self.box.env["LEAK_GUARD_HOME"] = os.path.join(repo, "leak-guard")
        result = self.box.run("collect")
        self.assertEqual(result.returncode, 2)
        self.assertIn("inside the git repository", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(repo, "leak-guard")))


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox()
        self.addCleanup(self.box.cleanup)
        self.box.fake("mkr", [["org", '{"name": "acme-monitor"}', 0]])

    def drop_file(self, entries):
        path = os.path.join(self.box.root, "drop.json")
        with open(path, "w") as f:
            json.dump(entries, f)
        return path

    def test_apply_adds_new_words_and_drops(self):
        self.box.run("collect")
        drop = self.drop_file([{"word": "monitor", "reason": "general-term"}])
        result = self.box.run("apply", "--drop-file", drop)
        self.assertEqual(result.returncode, 0, result.stderr)
        words = self.box.load("words.json")
        self.assertEqual(
            words["words"],
            [{"word": "acme-monitor", "kind": "mackerel-org"}, {"word": "acme", "kind": "mackerel-org"}],
        )
        self.assertEqual(words["dropped"], [{"word": "monitor", "reason": "general-term"}])
        self.assertEqual(words["collected_at"], self.box.load("candidates.json")["collected_at"])

        self.box.run("apply")
        self.assertEqual(self.box.load("words.json"), words)

        self.box.run("collect")
        known = {w["word"]: w["known"] for w in self.box.load("candidates.json")["words"]}
        self.assertEqual(known, {"acme-monitor": True, "acme": True, "monitor": True})

    def test_drop_moves_words(self):
        self.box.run("collect")
        self.box.run("apply")
        result = self.box.run("drop", self.drop_file([{"word": "ACME-monitor", "reason": "public"}]))
        self.assertEqual(result.returncode, 0, result.stderr)
        words = self.box.load("words.json")
        self.assertNotIn("acme-monitor", [w["word"] for w in words["words"]])
        self.assertIn({"word": "ACME-monitor", "reason": "public"}, words["dropped"])

    def test_apply_without_candidates_fails(self):
        result = self.box.run("apply")
        self.assertEqual(result.returncode, 2)

    def test_rejects_malformed_drop_file(self):
        self.box.run("collect")
        result = self.box.run("apply", "--drop-file", self.drop_file(["monitor"]))
        self.assertEqual(result.returncode, 2)
        self.assertFalse(os.path.exists(os.path.join(self.box.data, "words.json")))


class AddTest(unittest.TestCase):
    def setUp(self):
        self.box = Sandbox()
        self.addCleanup(self.box.cleanup)
        self.box.fake("mkr", [["org", '{"name": "acme-monitor"}', 0]])

    def set_up_words(self):
        self.box.run("collect")
        drop = os.path.join(self.box.root, "drop.json")
        with open(drop, "w") as f:
            json.dump([{"word": "monitor", "reason": "general-term"}], f)
        self.box.run("apply", "--drop-file", drop)
        return self.box.load("words.json")

    def test_adds_words_without_changing_collected_at(self):
        before = self.set_up_words()
        result = self.box.run("add", "--kind", "domain", "intra.acme-corp.example", "wiki.acme-corp.example")
        self.assertEqual(result.returncode, 0, result.stderr)
        words = self.box.load("words.json")
        self.assertEqual(
            words["words"],
            before["words"]
            + [{"word": "intra.acme-corp.example", "kind": "domain"}, {"word": "wiki.acme-corp.example", "kind": "domain"}],
        )
        self.assertEqual(words["dropped"], before["dropped"])
        self.assertEqual(words["collected_at"], before["collected_at"])
        self.assertIn("added to words: 2", result.stdout)
        self.assertNotIn("acme", result.stdout + result.stderr)

    def test_skips_words_already_in_words(self):
        before = self.set_up_words()
        result = self.box.run("add", "--kind", "manual", "ACME-Monitor", "codename-x", "Codename-X")
        self.assertEqual(result.returncode, 0, result.stderr)
        words = self.box.load("words.json")
        self.assertEqual(words["words"], before["words"] + [{"word": "codename-x", "kind": "manual"}])
        self.assertIn("added to words: 1", result.stdout)
        self.assertIn("already in words: 2", result.stdout)

    def test_takes_word_out_of_dropped(self):
        self.set_up_words()
        result = self.box.run("add", "--kind", "manual", "Monitor")
        self.assertEqual(result.returncode, 0, result.stderr)
        words = self.box.load("words.json")
        self.assertIn({"word": "Monitor", "kind": "manual"}, words["words"])
        self.assertEqual(words["dropped"], [])
        self.assertIn("taken out of dropped: 1", result.stdout)

    def test_added_words_survive_collecting_again(self):
        self.set_up_words()
        self.box.run("add", "--kind", "manual", "codename-x")
        self.box.run("collect")
        known = {w["word"]: w["known"] for w in self.box.load("candidates.json")["words"]}
        self.assertNotIn("codename-x", known)
        self.box.run("apply")
        self.assertIn({"word": "codename-x", "kind": "manual"}, self.box.load("words.json")["words"])

    def test_rejects_unknown_kind(self):
        before = self.set_up_words()
        result = self.box.run("add", "--kind", "codename", "codename-x")
        self.assertEqual(result.returncode, 2)
        self.assertEqual(self.box.load("words.json"), before)

    def test_rejects_short_words_without_writing(self):
        before = self.set_up_words()
        result = self.box.run("add", "--kind", "manual", "codename-x", "abc")
        self.assertEqual(result.returncode, 2)
        self.assertIn("1 words are shorter than 4 characters", result.stderr)
        self.assertNotIn("abc", result.stderr)
        self.assertEqual(self.box.load("words.json"), before)

    def test_fails_without_words_json(self):
        result = self.box.run("add", "--kind", "manual", "codename-x")
        self.assertEqual(result.returncode, 2)
        self.assertIn("Set up leak-guard first", result.stderr)
        self.assertFalse(os.path.exists(os.path.join(self.box.data, "words.json")))


class ReposTest(unittest.TestCase):
    def setUp(self):
        box = self.box = Sandbox()
        self.addCleanup(box.cleanup)
        self.public = box.repo("work/pub", "https://github.com/acme-corp/pub-site.git")
        self.private = box.repo("work/priv", "git@github.com:acme-corp/priv-app.git")
        self.other_host = box.repo("work/other", "ssh://git@git.acme-intra.example:2222/team/other.git")
        self.local = box.repo("work/local")
        self.listed = box.repo("work/listed", "https://github.com/acme-corp/listed")
        os.makedirs(os.path.join(box.home, "work", "notgit"))
        for path in (self.public, self.private, self.other_host, self.local, self.listed, os.path.join(box.home, "work", "notgit")):
            box.project(path)
        box.project(os.path.join(self.public, "subdir-gone"))
        os.makedirs(box.data)
        with open(os.path.join(box.data, "repos.json"), "w") as f:
            json.dump({"check": [], "skip": ["github.com/acme-corp/listed"]}, f)
        box.fake(
            "gh",
            [
                ["repo view acme-corp/pub-site *", "PUBLIC\n", 0],
                ["repo view acme-corp/priv-app *", "PRIVATE\n", 0],
            ],
        )

    def test_proposes_decisions_from_visibility(self):
        result = self.box.run("repos")
        self.assertEqual(result.returncode, 0, result.stderr)
        entries = {e["repo"]: e for e in self.box.load("repo-candidates.json")["repos"]}
        local_id = subprocess.run(
            ["git", "-C", self.local, "rev-parse", "--show-toplevel"],
            env=self.box.env,
            stdout=subprocess.PIPE,
            universal_newlines=True,
        ).stdout.strip()
        self.assertEqual(
            {repo: e["decision"] for repo, e in entries.items()},
            {
                "github.com/acme-corp/pub-site": "check",
                "github.com/acme-corp/priv-app": "skip",
                "git.acme-intra.example/team/other": None,
                local_id: None,
            },
        )
        self.assertIn("already in repos.json: 1", result.stdout)
        self.assertNotIn("acme", result.stdout)

    def test_apply_repos_requires_every_decision(self):
        self.box.run("repos")
        result = self.box.run("apply-repos")
        self.assertEqual(result.returncode, 2)
        self.assertIn("2 repositories", result.stderr)

        path = os.path.join(self.box.data, "repo-candidates.json")
        doc = self.box.load("repo-candidates.json")
        for entry in doc["repos"]:
            if entry["decision"] is None:
                entry["decision"] = "check"
        with open(path, "w") as f:
            json.dump(doc, f)
        result = self.box.run("apply-repos")
        self.assertEqual(result.returncode, 0, result.stderr)
        repos = self.box.load("repos.json")
        self.assertIn("github.com/acme-corp/pub-site", repos["check"])
        self.assertIn("git.acme-intra.example/team/other", repos["check"])
        self.assertEqual(repos["skip"], ["github.com/acme-corp/listed", "github.com/acme-corp/priv-app"])

    def test_target_moves_repository(self):
        result = self.box.run("target", "check", "--repo", os.path.join(self.listed))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.box.load("repos.json"), {"check": ["github.com/acme-corp/listed"], "skip": []})
        result = self.box.run("target", "skip", "--repo", os.path.join(self.box.home, "work", "notgit"))
        self.assertEqual(result.returncode, 2)


class HelperTest(unittest.TestCase):
    def test_normalize_remote(self):
        for url in (
            "git@github.com:Example/Repo.git",
            "https://github.com/Example/Repo.git",
            "https://user:token@GitHub.com/Example/Repo/",
            "ssh://git@github.com:22/Example/Repo.git",
            "git://github.com/Example/Repo",
        ):
            self.assertEqual(collect.normalize_remote(url), "github.com/Example/Repo", url)
        self.assertIsNone(collect.normalize_remote("/srv/git/repo.git"))
        self.assertIsNone(collect.normalize_remote("file:///srv/git/repo.git"))

    def test_email_domain(self):
        self.assertEqual(collect.email_domain("dev@Acme.Example\n"), "acme.example")
        self.assertIsNone(collect.email_domain("someone@gmail.com"))
        self.assertIsNone(collect.email_domain("1+example-user@users.noreply.github.com"))
        self.assertIsNone(collect.email_domain("not-an-address"))

    def test_expand(self):
        self.assertEqual(collect.expand("acme_data-lake.v2", "project-dir"), ["acme_data-lake.v2", "acme", "data", "lake", "v2"])
        self.assertEqual(collect.expand(".dotfiles", "project-dir"), ["dotfiles"])
        self.assertEqual(collect.expand("https://acme.example/start", "sso-url"), ["https://acme.example/start"])

    def test_resolve_project_dir_prefers_existing_directories(self):
        root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, root, True)
        os.makedirs(os.path.join(root, "foo", "bar-baz"))
        os.makedirs(os.path.join(root, "foo-bar", "qux"))
        os.makedirs(os.path.join(root, ".hidden.dir", "repo"))
        cases = {
            os.path.join(root, "foo", "bar-baz"): (os.path.join(root, "foo", "bar-baz"), ""),
            os.path.join(root, "foo-bar", "qux"): (os.path.join(root, "foo-bar", "qux"), ""),
            os.path.join(root, ".hidden.dir", "repo"): (os.path.join(root, ".hidden.dir", "repo"), ""),
            os.path.join(root, "foo", "gone-dir"): (os.path.join(root, "foo"), "gone-dir"),
        }
        for path, expected in cases.items():
            self.assertEqual(collect.resolve_project_dir(encode(path)), expected, path)


if __name__ == "__main__":
    unittest.main()
