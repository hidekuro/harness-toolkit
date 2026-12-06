#!/usr/bin/env python3
"""社外秘チェック (leak-guard) の語の候補とリポジトリの振り分けの案を集め、本人と決めた結果をデータの置き場所に書く。

集めた語がチャットに流れないように、標準出力には集め先ごとの状態と種類ごとの件数だけを出し、語そのものはデータの置き場所のファイルにだけ書く。
macOS に付属の python3 で動かすので、Python 3.9 の標準ライブラリだけで書く。

サブコマンド:
- collect: 語の候補を集めて candidates.json に書く
- apply: candidates.json の新しい語を words.json に足す。--drop-file で渡した語は dropped に入れる
- drop: 渡した語を words.json の dropped に入れる
- add: 引数で渡した語を words.json の words に足す。dropped にある語は、dropped から出して words に入れる
- repos: ~/.claude/projects/ からリポジトリを集め、振り分けの案を repo-candidates.json に書く
- apply-repos: repo-candidates.json の振り分けを repos.json に書く
- target: 1 つのリポジトリを repos.json の check か skip に入れる
"""

import argparse
import configparser
import datetime
import json
import os
import re
import shutil
import subprocess
import sys
from urllib.parse import urlsplit

KINDS = (
    "aws-profile",
    "aws-account-id",
    "sso-url",
    "mackerel-org",
    "repo-name",
    "gcloud-config",
    "gcloud-project",
    "email-domain",
    "org-name",
    "project-dir",
    "marketplace",
    "mcp-server",
    "domain",
    "manual",
)

# 3 文字以下の語は、関係のない箇所に当たりやすいので候補から除く
MIN_LENGTH = 4

FREE_MAIL_DOMAINS = {
    "aol.com",
    "gmail.com",
    "googlemail.com",
    "hotmail.co.jp",
    "hotmail.com",
    "icloud.com",
    "live.com",
    "mac.com",
    "me.com",
    "outlook.com",
    "outlook.jp",
    "proton.me",
    "protonmail.com",
    "yahoo.co.jp",
    "yahoo.com",
    "ymail.com",
}

COMMAND_TIMEOUT = 60
# 組織のリポジトリはページを送って全件を取るので、件数が多い組織でも終わるように長めにする
GH_LIST_TIMEOUT = 600

REPO_DECISIONS = ("check", "skip")


def data_dir():
    """データの置き場所の絶対パスを返す。環境変数 LEAK_GUARD_HOME があれば、そこを置き場所にする。

    check.py と hook が、このスクリプトが書いた場所を読めるよう、LEAK_GUARD_HOME の ~ の展開と絶対パスへの変換を check.py と同じにする。
    """
    path = os.environ.get("LEAK_GUARD_HOME") or os.path.join("~", ".claude", "leak-guard")
    return os.path.abspath(os.path.expanduser(path))


def home_dir():
    return os.path.normpath(os.path.expanduser("~"))


def run(args, cwd=None, timeout=COMMAND_TIMEOUT):
    """コマンドを実行し、(状態, 標準出力) を返す。状態は ok・missing・failed・timeout のどれか。

    標準エラーは、組織名などの語を含むことがあるので画面に出さずに捨てる。
    """
    if shutil.which(args[0]) is None:
        return "missing", ""
    try:
        proc = subprocess.run(
            args,
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return "timeout", ""
    except OSError:
        return "failed", ""
    if proc.returncode != 0:
        return "failed", proc.stdout
    return "ok", proc.stdout


def git_toplevel(path):
    """path を含む git のリポジトリのルートを返す。リポジトリの外なら None を返す。

    path がまだないときは、作られたときに入るリポジトリを知りたいので、存在する最も近い親で調べる。
    """
    probe = path
    while not os.path.isdir(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            return None
        probe = parent
    status, out = run(["git", "-C", probe, "rev-parse", "--show-toplevel"])
    if status != "ok" or not out.strip():
        return None
    return out.strip()


def ensure_data_dir():
    """書き込む前に、置き場所が git の管理に入っていないかを確かめ、置き場所と .gitignore を用意する。"""
    directory = data_dir()
    toplevel = git_toplevel(directory)
    if toplevel:
        print(
            "leak-guard: the data directory {} is inside the git repository {}. "
            "Nothing was written. Move the data directory out of the repository first.".format(directory, toplevel),
            file=sys.stderr,
        )
        sys.exit(2)
    os.makedirs(directory, exist_ok=True)
    gitignore = os.path.join(directory, ".gitignore")
    if not os.path.exists(gitignore):
        with open(gitignore, "w", encoding="utf-8") as f:
            f.write("*\n")
    return directory


def read_json(path, default=None):
    if not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        print("leak-guard: cannot read {} as JSON.".format(path), file=sys.stderr)
        sys.exit(2)


def write_json(path, data):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")
    os.replace(tmp, path)


def email_domain(address):
    """メールアドレスのドメインを返す。フリーメールと GitHub の noreply のドメインは、会社の語ではないので None を返す。"""
    _, at, domain = address.strip().rpartition("@")
    domain = domain.strip().lower()
    if not at or not domain:
        return None
    if domain in FREE_MAIL_DOMAINS or domain.endswith("noreply.github.com"):
        return None
    return domain


def url_host(url):
    """URL か、`git@host:path` の形の git のリモートから、ホスト名を返す。"""
    url = url.strip()
    if "://" in url:
        try:
            return urlsplit(url).hostname
        except ValueError:
            return None
    match = re.match(r"^(?:[^@/]+@)?([^/:]+):", url)
    if match:
        return match.group(1).lower()
    return None


def normalize_remote(url):
    """git のリモートの URL を `<ホスト>/<所有者>/<リポジトリ>` の形にそろえる。リモートが手元のパスなら None を返す。

    `git@`・`https://`・末尾の `.git` の違いで同じリポジトリを別のものと見ないようにするため、ホストを小文字にし、認証情報・ポート・`.git` を外す。
    """
    url = url.strip()
    if "://" in url:
        try:
            parts = urlsplit(url)
            host = parts.hostname
        except ValueError:
            return None
        if parts.scheme == "file":
            return None
        path = parts.path
    else:
        match = re.match(r"^(?:[^@/]+@)?([^/:]+):(.+)$", url)
        if not match:
            return None
        host, path = match.group(1), match.group(2)
    if not host:
        return None
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    path = path.strip("/")
    if not path:
        return None
    return "{}/{}".format(host.lower(), path)


def _encode(name):
    return re.sub(r"[^A-Za-z0-9]", "-", name)


def resolve_project_dir(encoded):
    """~/.claude/projects/ のディレクトリ名から元のパスを復元し、(復元できたパス, 復元できずに残った部分) を返す。

    ディレクトリ名は元のパスの `/` や `.` を `-` に置き換えた形で、`-` が区切りか名前の一部かを名前だけでは決められないので、実在するディレクトリと照らして 1 段ずつ復元する。
    消えたディレクトリのように最後まで復元できないときは、最も深く復元できたパスと、その後ろの残りを返す。
    """
    target = _encode(encoded)
    deepest = ["/", target]

    def walk(path, rest):
        if len(rest) < len(deepest[1]):
            deepest[0], deepest[1] = path, rest
        if not rest:
            return path
        if not rest.startswith("-"):
            return None
        rest = rest[1:]
        try:
            children = os.listdir(path)
        except OSError:
            return None
        # `foo` と `foo-bar` が並んでいるとき、`foo-bar` を `foo` の下の `bar` と読み違えないように、長い名前から試す
        for child in sorted(children, key=len, reverse=True):
            key = _encode(child)
            if rest != key and not rest.startswith(key + "-"):
                continue
            child_path = os.path.join(path, child)
            if not os.path.isdir(child_path):
                continue
            found = walk(child_path, rest[len(key):])
            if found:
                return found
        return None

    found = walk("/", target)
    if found:
        return found, ""
    return deepest[0], deepest[1].lstrip("-")


def collect_project_dirs(home):
    """~/.claude/projects/ から、(名前の一覧, 復元できたディレクトリの一覧, 状態) を返す。

    名前は、ホームディレクトリより下のパスの各段と、復元できずに残った部分にする。
    ホームディレクトリの外 (一時ディレクトリなど) は、作業したリポジトリではないので扱わない。
    """
    root = os.path.join(home, ".claude", "projects")
    if not os.path.isdir(root):
        return [], [], "not found"
    names = []
    paths = []
    for entry in sorted(os.listdir(root)):
        if not os.path.isdir(os.path.join(root, entry)):
            continue
        path, rest = resolve_project_dir(entry)
        path = os.path.normpath(path)
        if path != home and not path.startswith(home + os.sep):
            continue
        relative = os.path.relpath(path, home)
        if relative != ".":
            names.extend(relative.split(os.sep))
        if rest:
            names.append(rest)
        elif path not in paths:
            paths.append(path)
    return names, paths, "ok"


class Collector:
    def __init__(self, home):
        self.home = home
        self.names = []
        self.sources = []
        self.urls = []
        self.github_login = None
        self.public_words = set()
        self.project_paths = []

    def add(self, name, kind):
        if isinstance(name, str) and name.strip():
            self.names.append((name.strip(), kind))

    def report(self, source, status, detail="", **extra):
        entry = {"source": source, "status": status, "detail": detail}
        entry.update(extra)
        self.sources.append(entry)


def skip_reason(status):
    return {
        "missing": "command not found",
        "failed": "command failed (not installed, configured or authenticated)",
        "timeout": "command timed out",
    }.get(status, status)


def collect_aws(c):
    path = os.path.join(c.home, ".aws", "config")
    if not os.path.isfile(path):
        c.report("aws-config", "skipped", "file not found")
        return
    parser = configparser.RawConfigParser(strict=False)
    try:
        parser.read(path, encoding="utf-8")
    except (configparser.Error, OSError, UnicodeDecodeError):
        c.report("aws-config", "skipped", "file could not be parsed")
        return
    for section in parser.sections():
        if section.startswith("profile "):
            name = section[len("profile "):]
        elif section.startswith("sso-session "):
            name = section[len("sso-session "):]
        elif section == "default" or section.startswith("services "):
            name = None
        else:
            name = section
        # default は AWS の決まった名前で、本人が付けた名前ではないので候補にしない
        if name and name.strip() != "default":
            c.add(name, "aws-profile")
        account = parser.get(section, "sso_account_id", fallback="").strip()
        if re.fullmatch(r"\d{12}", account):
            c.add(account, "aws-account-id")
        role_arn = parser.get(section, "role_arn", fallback="")
        match = re.search(r"arn:aws[\w-]*:iam::(\d{12}):", role_arn)
        if match:
            c.add(match.group(1), "aws-account-id")
        start_url = parser.get(section, "sso_start_url", fallback="").strip()
        if start_url:
            c.add(start_url, "sso-url")
            c.urls.append(start_url)
    c.report("aws-config", "used")


def collect_mkr(c):
    status, out = run(["mkr", "org"])
    if status != "ok":
        c.report("mkr", "skipped", skip_reason(status))
        return
    try:
        org = json.loads(out)
    except ValueError:
        c.report("mkr", "skipped", "unexpected output")
        return
    if not isinstance(org, dict) or not isinstance(org.get("name"), str):
        c.report("mkr", "skipped", "unexpected output")
        return
    c.add(org["name"], "mackerel-org")
    c.report("mkr", "used")


def collect_gh(c):
    status, out = run(["gh", "api", "user", "--jq", ".login"])
    if status != "ok" or not out.strip():
        c.report("gh", "skipped", skip_reason(status if status != "ok" else "failed"))
        return
    c.github_login = out.strip()
    status, out = run(["gh", "api", "--paginate", "user/orgs", "--jq", ".[].login"], timeout=GH_LIST_TIMEOUT)
    if status != "ok":
        c.report("gh", "used", "organization list could not be fetched", complete=False)
        return
    orgs = [line.strip() for line in out.splitlines() if line.strip()]
    failed = 0
    private_count = 0
    for org in orgs:
        c.add(org, "org-name")
        status, out = run(
            [
                "gh",
                "api",
                "--paginate",
                "orgs/{}/repos?per_page=100&type=all".format(org),
                "--jq",
                ".[] | [.name, .visibility] | @tsv",
            ],
            timeout=GH_LIST_TIMEOUT,
        )
        if status != "ok":
            failed += 1
            continue
        for line in out.splitlines():
            name, _, visibility = line.strip().partition("\t")
            if not name:
                continue
            if visibility in ("private", "internal"):
                c.add(name, "repo-name")
                private_count += 1
            elif visibility == "public":
                c.public_words.add(name.lower())
                c.public_words.update(token.lower() for token in split_tokens(name))
    if failed:
        detail = "{} organizations, {} private or internal repositories; repository list failed for {} organizations, so it is incomplete".format(
            len(orgs), private_count, failed
        )
    else:
        detail = "{} organizations, {} private or internal repositories; all pages fetched".format(len(orgs), private_count)
    c.report("gh", "used", detail, complete=failed == 0)


def collect_gcloud(c):
    status, out = run(["gcloud", "config", "configurations", "list", "--format=json"])
    if status != "ok":
        c.report("gcloud", "skipped", skip_reason(status))
        return
    try:
        configurations = json.loads(out)
    except ValueError:
        c.report("gcloud", "skipped", "unexpected output")
        return
    if not isinstance(configurations, list):
        c.report("gcloud", "skipped", "unexpected output")
        return
    for item in configurations:
        if not isinstance(item, dict):
            continue
        name = item.get("name")
        # default は gcloud が最初に作る名前で、本人が付けた名前ではないので候補にしない
        if isinstance(name, str) and name != "default":
            c.add(name, "gcloud-config")
        core = (item.get("properties") or {}).get("core") or {}
        c.add(core.get("project"), "gcloud-project")
        account = core.get("account")
        if isinstance(account, str):
            c.add(email_domain(account), "email-domain")
    c.report("gcloud", "used")


def collect_git_email(c):
    """git の user.email のドメインを集める。

    作業ディレクトリごとに includeIf で業務用のアドレスに切り替えている環境があるので、ホームディレクトリに加えて、~/.claude/projects/ から復元した各ディレクトリでも調べる。
    """
    if shutil.which("git") is None:
        c.report("git", "skipped", skip_reason("missing"))
        return
    found = 0
    for directory in [c.home] + c.project_paths:
        if not os.path.isdir(directory):
            continue
        status, out = run(["git", "config", "user.email"], cwd=directory)
        if status == "ok" and out.strip():
            found += 1
            c.add(email_domain(out), "email-domain")
    c.report("git", "used", "" if found else "user.email is not set")


def collect_projects(c):
    names, paths, status = collect_project_dirs(c.home)
    if status != "ok":
        c.report("claude-projects", "skipped", status)
        return
    for name in names:
        c.add(name, "project-dir")
    c.project_paths = paths
    c.report("claude-projects", "used")


def _marketplace_url(entry):
    source = entry.get("source") if isinstance(entry, dict) else None
    if isinstance(source, dict) and isinstance(source.get("url"), str):
        return source["url"]
    return None


def collect_claude_config(c):
    """入れているプラグインのマーケットプレイスの名前と、MCP サーバーの名前、それぞれの URL を集める。"""
    read_any = False
    known = os.path.join(c.home, ".claude", "plugins", "known_marketplaces.json")
    settings = os.path.join(c.home, ".claude", "settings.json")
    claude_json = os.path.join(c.home, ".claude.json")

    data = _read_optional_json(known)
    if isinstance(data, dict):
        read_any = True
        for name, entry in data.items():
            c.add(name, "marketplace")
            url = _marketplace_url(entry)
            if url:
                c.urls.append(url)

    data = _read_optional_json(settings)
    if isinstance(data, dict):
        read_any = True
        enabled = data.get("enabledPlugins")
        if isinstance(enabled, dict):
            for plugin in enabled:
                _, at, marketplace = plugin.rpartition("@")
                if at:
                    c.add(marketplace, "marketplace")
        extra = data.get("extraKnownMarketplaces")
        if isinstance(extra, dict):
            for name, entry in extra.items():
                c.add(name, "marketplace")
                url = _marketplace_url(entry)
                if url:
                    c.urls.append(url)

    data = _read_optional_json(claude_json)
    if isinstance(data, dict):
        read_any = True
        server_maps = [data.get("mcpServers")]
        projects = data.get("projects")
        if isinstance(projects, dict):
            server_maps.extend(p.get("mcpServers") for p in projects.values() if isinstance(p, dict))
        for servers in server_maps:
            if not isinstance(servers, dict):
                continue
            for name, server in servers.items():
                c.add(name, "mcp-server")
                if isinstance(server, dict) and isinstance(server.get("url"), str):
                    c.urls.append(server["url"])

    if read_any:
        c.report("claude-config", "used")
    else:
        c.report("claude-config", "skipped", "files not found")


def _read_optional_json(path):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def collect_domains(c):
    for url in c.urls:
        c.add(url_host(url), "domain")


def split_tokens(name):
    return [token for token in re.split(r"[-_.]+", name) if token]


def expand(name, kind):
    """名前の全体と、`-`・`_`・`.` で区切った語を返す。URL とアカウント ID は区切らない。"""
    whole = name.strip().strip(".")
    if not whole:
        return []
    if kind in ("sso-url", "aws-account-id"):
        return [whole]
    words = [whole]
    for token in split_tokens(whole):
        if token != whole:
            words.append(token)
    return words


def build_candidates(c, known):
    """集めた名前を語に分け、機械的に除く語を除いて、重ならない候補の一覧にする。"""
    login = (c.github_login or "").lower()
    seen = set()
    candidates = []
    for name, kind in c.names:
        for word in expand(name, kind):
            key = word.lower()
            if key in seen:
                continue
            if kind != "aws-account-id" and (len(word) < MIN_LENGTH or word.isdigit()):
                continue
            # 本人の GitHub のアカウント名は、公開するリポジトリの所有者として既に見えるので除く
            if login and key == login:
                continue
            # 組織名は、組織の公開のリポジトリ名に含まれていても会社を指す語なので、公開のリポジトリ名による除外を当てない
            if kind not in ("org-name", "aws-account-id") and key in c.public_words:
                continue
            seen.add(key)
            candidates.append({"word": word, "kind": kind, "known": key in known})
    return candidates


def known_words(words_doc):
    keys = set()
    if isinstance(words_doc, dict):
        for section in ("words", "dropped"):
            for entry in words_doc.get(section) or []:
                if isinstance(entry, dict) and isinstance(entry.get("word"), str):
                    keys.add(entry["word"].lower())
    return keys


def cmd_collect(_args):
    directory = ensure_data_dir()
    c = Collector(home_dir())
    collect_aws(c)
    collect_mkr(c)
    collect_gh(c)
    collect_gcloud(c)
    collect_projects(c)
    collect_git_email(c)
    collect_claude_config(c)
    collect_domains(c)

    words_doc = read_json(os.path.join(directory, "words.json"))
    candidates = build_candidates(c, known_words(words_doc))
    path = os.path.join(directory, "candidates.json")
    write_json(
        path,
        {
            "collected_at": datetime.date.today().isoformat(),
            "sources": c.sources,
            "words": candidates,
        },
    )

    print("sources:")
    for source in c.sources:
        line = "  {}: {}".format(source["source"], source["status"])
        if source["detail"]:
            line += " ({})".format(source["detail"])
        print(line)
    print("candidates by kind (new / total):")
    for kind in KINDS:
        total = [w for w in candidates if w["kind"] == kind]
        if total:
            print("  {}: {} / {}".format(kind, sum(1 for w in total if not w["known"]), len(total)))
    print("  all: {} / {}".format(sum(1 for w in candidates if not w["known"]), len(candidates)))
    print("written: {}".format(path))
    return 0


def load_drop_file(path):
    """--drop-file の JSON (`[{"word": ..., "reason": ...}]`) を読む。"""
    data = read_json(path)
    if data is None:
        print("leak-guard: {} does not exist.".format(path), file=sys.stderr)
        sys.exit(2)
    if not isinstance(data, list) or not all(
        isinstance(d, dict) and isinstance(d.get("word"), str) and isinstance(d.get("reason"), str) for d in data
    ):
        print('leak-guard: {} must be a list of {{"word": ..., "reason": ...}}.'.format(path), file=sys.stderr)
        sys.exit(2)
    return data


def apply_drops(words_doc, drops):
    """drops の語を words から外して dropped に入れ、入れた件数を返す。"""
    dropped_keys = {d["word"].lower() for d in words_doc["dropped"]}
    count = 0
    for drop in drops:
        key = drop["word"].lower()
        words_doc["words"] = [w for w in words_doc["words"] if w["word"].lower() != key]
        if key not in dropped_keys:
            words_doc["dropped"].append({"word": drop["word"], "reason": drop["reason"]})
            dropped_keys.add(key)
            count += 1
    return count


def load_words_doc(directory):
    doc = read_json(os.path.join(directory, "words.json"))
    if not isinstance(doc, dict):
        doc = {}
    doc.setdefault("collected_at", None)
    doc["words"] = [w for w in doc.get("words") or [] if isinstance(w, dict) and isinstance(w.get("word"), str)]
    doc["dropped"] = [w for w in doc.get("dropped") or [] if isinstance(w, dict) and isinstance(w.get("word"), str)]
    return doc


def cmd_apply(args):
    directory = ensure_data_dir()
    candidates_doc = read_json(os.path.join(directory, "candidates.json"))
    if not isinstance(candidates_doc, dict):
        print("leak-guard: candidates.json does not exist. Run the collect subcommand first.", file=sys.stderr)
        return 2
    drops = load_drop_file(args.drop_file) if args.drop_file else []
    words_doc = load_words_doc(directory)
    dropped = apply_drops(words_doc, drops)

    # known の印は集めた時点のものなので、apply を繰り返しても重ならないように、今の words.json と照らし直す
    existing = known_words(words_doc)
    added = 0
    for candidate in candidates_doc.get("words") or []:
        key = candidate["word"].lower()
        if key in existing:
            continue
        words_doc["words"].append({"word": candidate["word"], "kind": candidate["kind"]})
        existing.add(key)
        added += 1
    words_doc["collected_at"] = candidates_doc.get("collected_at") or datetime.date.today().isoformat()
    write_json(os.path.join(directory, "words.json"), words_doc)
    print("added to words: {}".format(added))
    print("added to dropped: {}".format(dropped))
    print("words: {}, dropped: {}".format(len(words_doc["words"]), len(words_doc["dropped"])))
    return 0


def cmd_drop(args):
    directory = ensure_data_dir()
    if not os.path.exists(os.path.join(directory, "words.json")):
        print("leak-guard: words.json does not exist. Set up leak-guard first.", file=sys.stderr)
        return 2
    drops = load_drop_file(args.file)
    words_doc = load_words_doc(directory)
    dropped = apply_drops(words_doc, drops)
    write_json(os.path.join(directory, "words.json"), words_doc)
    print("added to dropped: {}".format(dropped))
    print("words: {}, dropped: {}".format(len(words_doc["words"]), len(words_doc["dropped"])))
    return 0


def cmd_add(args):
    """引数で渡した語を、渡した種類で words.json の words に足す。

    集め先にない語 (社内のドメインなど) を、本人が手で足すときに使う。
    本人が検査すると決めて足す語なので、以前 dropped に入れた語でも、dropped から出して words に入れる。
    手で足した日は集め直した日ではないので、collected_at は変えない。
    """
    directory = ensure_data_dir()
    if not os.path.exists(os.path.join(directory, "words.json")):
        print("leak-guard: words.json does not exist. Set up leak-guard first.", file=sys.stderr)
        return 2
    words = [w.strip() for w in args.words]
    too_short = [w for w in words if len(w) < MIN_LENGTH]
    if too_short:
        print(
            "leak-guard: {} words are shorter than {} characters and cannot be checked. Nothing was written.".format(
                len(too_short), MIN_LENGTH
            ),
            file=sys.stderr,
        )
        return 2

    words_doc = load_words_doc(directory)
    existing = {w["word"].lower() for w in words_doc["words"]}
    added = 0
    already = 0
    restored = 0
    for word in words:
        key = word.lower()
        if key in existing:
            already += 1
            continue
        kept = [d for d in words_doc["dropped"] if d["word"].lower() != key]
        if len(kept) != len(words_doc["dropped"]):
            words_doc["dropped"] = kept
            restored += 1
        words_doc["words"].append({"word": word, "kind": args.kind})
        existing.add(key)
        added += 1
    write_json(os.path.join(directory, "words.json"), words_doc)
    print("added to words: {}".format(added))
    print("already in words: {}".format(already))
    print("taken out of dropped: {}".format(restored))
    print("words: {}, dropped: {}".format(len(words_doc["words"]), len(words_doc["dropped"])))
    return 0


def repo_id(path):
    """リポジトリを見分ける値と、リポジトリのルートを返す。git のリポジトリでなければ (None, None) を返す。

    origin があればその URL をそろえた形、なければルートの絶対パスで見分ける。
    """
    toplevel = git_toplevel(path) if os.path.isdir(path) else None
    if not toplevel:
        return None, None
    status, out = run(["git", "-C", toplevel, "remote", "get-url", "origin"])
    if status == "ok" and out.strip():
        normalized = normalize_remote(out)
        if normalized:
            return normalized, toplevel
    return toplevel, toplevel


def load_repos_doc(directory):
    doc = read_json(os.path.join(directory, "repos.json"))
    if not isinstance(doc, dict):
        doc = {}
    for decision in REPO_DECISIONS:
        doc[decision] = [r for r in doc.get(decision) or [] if isinstance(r, str)]
    return doc


def set_target(repos_doc, repo, decision):
    for other in REPO_DECISIONS:
        if other != decision and repo in repos_doc[other]:
            repos_doc[other].remove(repo)
    if repo not in repos_doc[decision]:
        repos_doc[decision].append(repo)


def cmd_repos(_args):
    directory = ensure_data_dir()
    _, paths, status = collect_project_dirs(home_dir())
    if status != "ok":
        print("leak-guard: ~/.claude/projects/ was not found.", file=sys.stderr)
        return 2
    repos_doc = load_repos_doc(directory)
    listed = set(repos_doc["check"]) | set(repos_doc["skip"])
    found = {}
    already = set()
    for path in paths:
        repo, toplevel = repo_id(path)
        if not repo:
            continue
        if repo in listed:
            already.add(repo)
            continue
        found.setdefault(repo, toplevel)

    gh_available = shutil.which("gh") is not None
    entries = []
    for repo, toplevel in found.items():
        visibility = None
        if gh_available and repo.startswith("github.com/"):
            status, out = run(["gh", "repo", "view", repo[len("github.com/"):], "--json", "visibility", "--jq", ".visibility"])
            if status == "ok" and out.strip():
                visibility = out.strip().lower()
        if visibility == "public":
            decision = "check"
        elif visibility in ("private", "internal"):
            decision = "skip"
        else:
            decision = None
        entries.append({"repo": repo, "path": toplevel, "visibility": visibility, "decision": decision})

    path = os.path.join(directory, "repo-candidates.json")
    write_json(path, {"created_at": datetime.date.today().isoformat(), "repos": entries})
    print("gh: {}".format("used" if gh_available else "skipped (command not found)"))
    print("new repositories: {}".format(len(entries)))
    print("  check (public): {}".format(sum(1 for e in entries if e["decision"] == "check")))
    print("  skip (private or internal): {}".format(sum(1 for e in entries if e["decision"] == "skip")))
    print("  undecided: {}".format(sum(1 for e in entries if e["decision"] is None)))
    print("already in repos.json: {}".format(len(already)))
    print("written: {}".format(path))
    return 0


def cmd_apply_repos(_args):
    directory = ensure_data_dir()
    doc = read_json(os.path.join(directory, "repo-candidates.json"))
    if not isinstance(doc, dict) or not isinstance(doc.get("repos"), list):
        print("leak-guard: repo-candidates.json does not exist. Run the repos subcommand first.", file=sys.stderr)
        return 2
    undecided = [e for e in doc["repos"] if not isinstance(e, dict) or e.get("decision") not in REPO_DECISIONS]
    if undecided:
        print(
            'leak-guard: {} repositories in repo-candidates.json have no decision. Set "decision" to "check" or "skip".'.format(
                len(undecided)
            ),
            file=sys.stderr,
        )
        return 2
    repos_doc = load_repos_doc(directory)
    for entry in doc["repos"]:
        set_target(repos_doc, entry["repo"], entry["decision"])
    write_json(os.path.join(directory, "repos.json"), repos_doc)
    print("check: {}, skip: {}".format(len(repos_doc["check"]), len(repos_doc["skip"])))
    return 0


def cmd_target(args):
    directory = ensure_data_dir()
    repo, _ = repo_id(os.path.abspath(args.repo))
    if not repo:
        print("leak-guard: {} is not in a git repository.".format(args.repo), file=sys.stderr)
        return 2
    repos_doc = load_repos_doc(directory)
    set_target(repos_doc, repo, args.decision)
    write_json(os.path.join(directory, "repos.json"), repos_doc)
    print("{}: {}".format(repo, args.decision))
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description="Collect word candidates and repository decisions for leak-guard.")
    sub = parser.add_subparsers(dest="command")
    sub.required = True

    sub.add_parser("collect", help="collect word candidates into candidates.json").set_defaults(func=cmd_collect)

    apply_parser = sub.add_parser("apply", help="add new candidates to words.json")
    apply_parser.add_argument("--drop-file", help='JSON list of {"word": ..., "reason": ...} to put in dropped')
    apply_parser.set_defaults(func=cmd_apply)

    drop_parser = sub.add_parser("drop", help="move words to dropped in words.json")
    drop_parser.add_argument("file", help='JSON list of {"word": ..., "reason": ...}')
    drop_parser.set_defaults(func=cmd_drop)

    add_parser = sub.add_parser("add", help="add words to words.json by hand")
    add_parser.add_argument("--kind", required=True, choices=KINDS, help="kind of the words")
    add_parser.add_argument("words", nargs="+", help="words to add")
    add_parser.set_defaults(func=cmd_add)

    sub.add_parser("repos", help="propose repository decisions into repo-candidates.json").set_defaults(func=cmd_repos)
    sub.add_parser("apply-repos", help="write repo-candidates.json decisions to repos.json").set_defaults(func=cmd_apply_repos)

    target_parser = sub.add_parser("target", help="set one repository to check or skip in repos.json")
    target_parser.add_argument("decision", choices=REPO_DECISIONS)
    target_parser.add_argument("--repo", default=".", help="directory in the repository (default: current directory)")
    target_parser.set_defaults(func=cmd_target)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
