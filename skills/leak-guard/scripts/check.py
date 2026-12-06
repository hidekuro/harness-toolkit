#!/usr/bin/env python3
"""会社関連の語とホームディレクトリを含むパスが、コミットや文面に入っていないかを検査する。

語のリストは ~/.claude/leak-guard/words.json (環境変数 LEAK_GUARD_HOME があればその下) から読む。
出力をチャットや CI のログに流せるように、当たった語そのものは出さず、場所と種類だけを出す。場所に示すファイルのパスに語が含まれるときは、パスごと出す。
hooks/leak-guard.py がこのファイルを読み込んで関数を使うので、単独のコマンドとして動かす処理は main に閉じ込める。

使い方:
- check.py staged [--repo <ディレクトリ>]
- check.py worktree [--repo <ディレクトリ>]
- check.py tree <ディレクトリ>
- check.py files [--base <ディレクトリ>] <ファイルかディレクトリ>...
- check.py text
- check.py add-exception [--repo <ディレクトリ>] <リポジトリのルートからのパス>...
"""
import argparse
import collections
import datetime
import fnmatch
import json
import os
import re
import subprocess
import sys
import tempfile
import urllib.parse

STALE_DAYS = 30
HOME_PATH_KIND = "home-path"
MESSAGE_NAME = "<commit message>"

# 当たった箇所の前後が英数字なら語の一部とみなすので、cat が category に当たらない
WORD_BOUNDARY = r"(?<![A-Za-z0-9])(?:{})(?![A-Za-z0-9])"
# <name>・$USER・{user} のような書き方の例と、共有用の /Users/Shared は個人のホームではないので当てない
# 直前が英数字か . のときは https://example.com/home/about のような URL の中のパスなので当てない
HOME_PATH = re.compile(r"(?<![A-Za-z0-9.])/(?:Users|home)/(?!Shared(?:[/\s\"'`]|$))[^/\s<${\"'`][^/\s\"'`]*")


class DataError(ValueError):
    """データのファイルを読めないことを表す。

    例外の文面には JSON の中身が入りうるので、知らせるときはファイル名と元の例外の種類だけを使う。
    """

    def __init__(self, path, cause):
        super().__init__("cannot read {} ({})".format(os.path.basename(path), type(cause).__name__))
        self.filename = os.path.basename(path)
        self.cause = type(cause).__name__


def data_dir():
    """語のリストなどを置くディレクトリの絶対パスを返す。

    collect.py が書いた場所と同じ場所を読むよう、LEAK_GUARD_HOME の ~ の展開と絶対パスへの変換を collect.py と同じにする。
    """
    path = os.environ.get("LEAK_GUARD_HOME") or os.path.join("~", ".claude", "leak-guard")
    return os.path.abspath(os.path.expanduser(path))


def read_json(path, default, kind=None):
    """JSON のファイルを読んで返す。ファイルがなければ default を返す。

    読めないときと、kind を渡して中身の型が違うときは DataError を投げる。
    """
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except FileNotFoundError:
        return default
    except (OSError, ValueError) as e:
        raise DataError(path, e)
    if kind is not None and not isinstance(data, kind):
        raise DataError(path, TypeError())
    return data


def load_words(home):
    """words.json を読んで返す。ファイルがなければ None を返す。"""
    return read_json(os.path.join(home, "words.json"), None, dict)


def load_exceptions(home):
    """exceptions.json を読んで返す。ファイルがなければ空のリストを返す。"""
    return read_json(os.path.join(home, "exceptions.json"), [], list)


def is_stale(collected_at, today=None):
    """語のリストを集めた日が STALE_DAYS 日より前なら True を返す。

    日付を読めないときは、いつ集めたか分からないので古いとみなす。
    """
    today = today or datetime.date.today()
    try:
        collected = datetime.date.fromisoformat(str(collected_at))
    except ValueError:
        return True
    return (today - collected).days > STALE_DAYS


def normalize_remote(url):
    """リモートの URL を host/owner/repo の形にして返す。リモートが手元のパスなら None を返す。

    git@ と https:// と末尾の .git の違いで同じリポジトリを別のものと見ないよう、ホストを小文字にし、認証情報・ポート・.git を外す。
    repos.json と exceptions.json の値は collect.py の同名の関数が書くので、この関数は同じ結果を返す必要がある。
    """
    url = url.strip()
    if "://" in url:
        try:
            parts = urllib.parse.urlsplit(url)
            host = parts.hostname
        except ValueError:
            return None
        if parts.scheme == "file":
            return None
        path = parts.path
    else:
        scp_like = re.match(r"^(?:[^@/]+@)?([^/:]+):(.+)$", url)
        if not scp_like:
            return None
        host, path = scp_like.groups()
    if not host:
        return None
    path = path.strip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    path = path.strip("/")
    if not path:
        return None
    return "{}/{}".format(host.lower(), path)


def git(repo, *args):
    """git のコマンドを repo で実行し、標準出力をバイト列で返す。失敗したら None を返す。"""
    result = subprocess.run(
        ["git", "-C", repo, "-c", "core.quotePath=false", *args],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        return None
    return result.stdout


def toplevel(directory):
    """directory を含む git のリポジトリのルートを返す。git の管理外なら None を返す。"""
    out = git(directory, "rev-parse", "--show-toplevel")
    if out is None:
        return None
    return out.decode("utf-8", "replace").strip()


def repo_id(directory):
    """リポジトリを見分ける名前を返す。origin が手元のパス以外ならその URL を、それ以外はルートの絶対パスを使う。

    git の管理外のディレクトリは、collect.py が repos.json に書くことはないが、例外と照らす値が要るので絶対パスを返す。
    """
    top = toplevel(directory)
    if top is None:
        return os.path.abspath(directory)
    out = git(top, "remote", "get-url", "origin")
    if out:
        normalized = normalize_remote(out.decode("utf-8", "replace"))
        if normalized:
            return normalized
    return top


def decode(data):
    """ファイルの中身を文字列にして返す。バイナリなら None を返す。"""
    if b"\0" in data[:8000]:
        return None
    return data.decode("utf-8", "replace")


def text_items(name, text):
    """文面を (名前, 行番号, 行) の並びにして返す。"""
    return [(name, i, line) for i, line in enumerate(text.splitlines(), 1)]


def file_items(path, name, check_path=True):
    """ファイルの全文とパスを検査の対象にした並びを返す。バイナリの中身は飛ばす。"""
    items = [(name, None, name)] if check_path else []
    try:
        with open(path, "rb") as f:
            text = decode(f.read())
    except OSError:
        return items
    if text is not None:
        items.extend(text_items(name, text))
    return items


def added_lines(diff):
    """git diff -U0 の出力から、追加した行を (ファイル, 行番号, 行) の並びにして返す。"""
    items = []
    name = None
    lineno = 0
    # 追加した行の中身が "++ " で始まると "+++ " の行になるので、ファイルの見出しはハンクの前でだけ読む
    in_header = False
    for raw in diff.split(b"\n"):
        line = raw.decode("utf-8", "replace")
        if line.startswith("diff --git "):
            in_header = True
            name = None
        elif in_header and line.startswith("+++ "):
            # 空白を含むパスの後ろにはタブが付き、引用符が要る文字を含むパスは引用符で囲まれる
            path = line[len("+++ "):].rstrip("\t")
            if len(path) >= 2 and path[0] == path[-1] == '"':
                path = path[1:-1]
            name = path[len("b/"):] if path.startswith("b/") else None
        elif line.startswith("@@ "):
            in_header = False
            m = re.match(r"@@ -\S+ \+(\d+)", line)
            lineno = int(m.group(1)) if m else 0
        elif not in_header and line.startswith("+") and name is not None:
            items.append((name, lineno, line[1:]))
            lineno += 1
    return items


def diff_items(top, base_args):
    """git diff の追加行と、追加・改名・複製したファイルのパスを検査の対象にした並びを返す。"""
    # 利用者の git の設定で差分の形が変わると読み取れないので、接頭辞と色と変換を固定する
    common = ["diff", "--no-color", "--no-ext-diff", "--no-textconv", "--find-renames"]
    diff = git(top, *common, "-U0", "--src-prefix=a/", "--dst-prefix=b/", *base_args) or b""
    names = git(top, *common, "--name-only", "-z", "--diff-filter=ACR", *base_args) or b""
    items = [(n, None, n) for n in names.decode("utf-8", "replace").split("\0") if n]
    items.extend(added_lines(diff))
    return items


def staged_items(directory):
    """ステージした差分の追加行と、追加・改名するファイルのパスを返す。"""
    top = toplevel(directory)
    if top is None:
        raise RuntimeError("not a git repository: {}".format(directory))
    return diff_items(top, ["--cached"])


def worktree_items(directory):
    """HEAD からの変更のすべてを返す。未追跡で ignore されていないファイルは全文とパスを返す。"""
    top = toplevel(directory)
    if top is None:
        raise RuntimeError("not a git repository: {}".format(directory))
    if git(top, "rev-parse", "--verify", "--quiet", "HEAD") is not None:
        base = "HEAD"
    else:
        # 最初のコミットの前は HEAD がないので、空のツリーと比べる
        base = git(top, "hash-object", "-t", "tree", os.devnull).decode().strip()
    items = diff_items(top, [base])
    untracked = git(top, "ls-files", "--others", "--exclude-standard", "-z") or b""
    for name in untracked.decode("utf-8", "replace").split("\0"):
        if name:
            items.extend(file_items(os.path.join(top, name), name))
    return items


def tree_items(directory):
    """git が追跡しているファイルの全文とパスを返す。git の管理外なら、ディレクトリの下の全ファイルを返す。

    パスは、git の管理下ならリポジトリのルートから、管理外なら渡したディレクトリからの相対パスにする。
    サブディレクトリを渡しても、hook と同じパスで書いた例外が当たるよう、管理下ではルートを基準にする。
    """
    top = toplevel(directory)
    if top is not None:
        tracked = git(directory, "ls-files", "--full-name", "-z") or b""
        names = [n for n in tracked.decode("utf-8", "replace").split("\0") if n]
        base = top
    else:
        names = []
        for root, _dirs, files in os.walk(directory):
            for f in files:
                names.append(os.path.relpath(os.path.join(root, f), directory))
        base = directory
    items = []
    for name in sorted(names):
        items.extend(file_items(os.path.join(base, name), name))
    return items


def expand_paths(paths):
    """渡したパスのうち、ディレクトリをその下のファイルに広げて、(ファイルの並び, 読めないパスの並び) を返す。

    git の管理用のファイルは公開する中身ではないので、.git の下はたどらない。
    ~/.claude/skills の各スキルをシンボリックリンクで置く構成でも中身を検査するよう、リンクのディレクトリもたどる。
    リンクが循環していても終わるよう、たどっている途中の親と実際のパスが同じディレクトリはたどらない。
    同じ中身でも名前ごとにパスの検査が要るので、親でなければ、実際のパスが同じディレクトリを別の名前で何度でもたどる。
    """
    candidates = []
    for path in paths:
        if os.path.isdir(path):
            chains = {path: {os.path.realpath(path)}}
            for root, dirs, names in os.walk(path, followlinks=True):
                chain = chains.pop(root)
                kept = []
                for d in sorted(dirs):
                    real = os.path.realpath(os.path.join(root, d))
                    if d == ".git" or real in chain:
                        continue
                    chains[os.path.join(root, d)] = chain | {real}
                    kept.append(d)
                dirs[:] = kept
                candidates.extend(os.path.join(root, n) for n in sorted(names))
        else:
            candidates.append(path)
    files, errors = [], []
    for path in candidates:
        if os.path.isfile(path) and os.access(path, os.R_OK):
            files.append(path)
        else:
            errors.append(path)
    return files, errors


def files_items(paths, base):
    """files の対象の並びを返す。パスは base の下にあるときだけ、base からの相対パスにして検査する。

    絶対パスはファイルの置き場所のホームディレクトリに当たり、中身と関係のない該当になるので、base の外や base がないときはパスを検査しない。
    """
    items = []
    for path in paths:
        rel = os.path.relpath(os.path.abspath(path), os.path.abspath(base)) if base else None
        inside = rel is not None and rel != os.pardir and not rel.startswith(os.pardir + os.sep)
        items.extend(file_items(path, rel if inside else path, check_path=inside))
    return items


def compile_words(words):
    """words.json の words を、1 つの正規表現と、小文字にした語から (語, 種類) を引く辞書の組にして返す。

    語ごとに正規表現を当てると語の数と行の数の積に比例して遅くなり、hook の制限時間を超えうるので、共通の接頭辞をまとめた trie にして 1 つにまとめる。
    同じ位置ではいちばん長い語だけに当たるので、acme-billing の中の acme や billing は別の該当にならない。
    """
    entries = {}
    for entry in words.get("words", []):
        word = str(entry.get("word", "")).strip()
        if word and word.lower() not in entries:
            entries[word.lower()] = (word, entry.get("kind") or "word")
    if not entries:
        return None, entries
    trie = {}
    for word in entries:
        node = trie
        for ch in word:
            node = node.setdefault(ch, {})
        node[""] = {}
    return re.compile(WORD_BOUNDARY.format(trie_pattern(trie)), re.IGNORECASE), entries


def trie_pattern(node):
    """trie を正規表現にして返す。キーが空文字の子は、そこで語が終わることを表す。

    続きのある枝を省略できる形にするので、続きを優先して試し、当たらなければその手前で終わる語に戻る。
    """
    branches = [re.escape(ch) + trie_pattern(child) for ch, child in sorted(node.items()) if ch]
    if not branches:
        return ""
    group = branches[0] if len(branches) == 1 else "(?:{})".format("|".join(branches))
    return "(?:{})?".format(group) if "" in node else group


def scan(items, matcher):
    """検査の対象の並びから、当たった箇所を (ファイル, 行番号, 種類, 語) の並びにして返す。

    語は words.json の書き方にそろえ、ホームディレクトリを含むパスは当たった文字列をそのまま返す。
    """
    pattern, entries = matcher
    for name, lineno, text in items:
        if pattern is not None:
            for m in pattern.finditer(text):
                word, kind = entries.get(m.group(0).lower(), (m.group(0), "word"))
                yield name, lineno, kind, word
        for m in HOME_PATH.finditer(text):
            yield name, lineno, HOME_PATH_KIND, m.group(0)


def is_excepted(exceptions, repo, name, matched):
    """当たった箇所が exceptions.json のどれかに当たれば True を返す。"""
    for e in exceptions:
        if not isinstance(e, dict) or e.get("repo") not in ("*", repo):
            continue
        if not fnmatch.fnmatch(name, str(e.get("path", "*"))):
            continue
        if str(e.get("word", "")).lower() == matched.lower():
            return True
    return False


def find(items, matcher, exceptions=(), repo=None):
    """検査の対象の並びから、当たった箇所を (ファイル, 行番号, 種類) の並びにして返す。

    行番号が None の箇所はパスに当たったことを表す。同じ行で同じ種類に何度当たっても 1 件にまとめる。
    """
    hits = []
    seen = set()
    for name, lineno, kind, matched in scan(items, matcher):
        key = (name, lineno, kind)
        if key in seen or is_excepted(exceptions, repo, name, matched):
            continue
        seen.add(key)
        hits.append(key)
    return hits


def write_json(path, data):
    """JSON をファイルに書く。書いている途中で止まっても元のファイルが壊れないよう、一時ファイルに書いてから置き換える。"""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path), prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except BaseException:
        os.unlink(tmp)
        raise


def add_exceptions(home, directory, paths):
    """paths のファイルの今の中身とパスで当たった語を、exceptions.json に足す。

    種類ごとに足した件数の Counter を返す。
    ホームディレクトリのパスは、当たったパスの文字列を語にした例外を足す。
    """
    top = toplevel(directory)
    if top is None:
        raise RuntimeError("not a git repository: {}".format(directory))
    words = load_words(home)
    if words is None:
        raise FileNotFoundError("word list not found")
    exceptions = load_exceptions(home)
    repo = repo_id(top)
    items = []
    for path in paths:
        rel = os.path.relpath(os.path.join(top, path), top)
        full = os.path.join(top, rel)
        if rel == os.pardir or rel.startswith(os.pardir + os.sep) or not os.path.isfile(full):
            raise RuntimeError("not a file in the repository: {}".format(path))
        items.extend(file_items(full, rel))

    added = collections.Counter()
    known = {(e.get("repo"), e.get("path"), str(e.get("word", "")).lower()) for e in exceptions if isinstance(e, dict)}
    for name, _lineno, kind, word in scan(items, compile_words(words)):
        key = (repo, name, word.lower())
        if key in known:
            continue
        known.add(key)
        exceptions.append({"repo": repo, "path": name, "word": word})
        added[kind] += 1
    if added:
        write_json(os.path.join(home, "exceptions.json"), exceptions)
    return added


def format_hit(hit):
    """当たった箇所を 1 行の文字列にして返す。

    当たった語は書き足さないが、パスはそのまま返すので、パスに語が含まれていれば返す文字列にも含まれる。
    """
    name, lineno, kind = hit
    if lineno is None:
        return "{}: {} (path)".format(name, kind)
    return "{}:{}: {}".format(name, lineno, kind)


def main(argv=None):
    parser = argparse.ArgumentParser(description="Check commits and text for company-related words.")
    sub = parser.add_subparsers(dest="mode", required=True)
    for mode in ("staged", "worktree"):
        p = sub.add_parser(mode)
        p.add_argument("--repo", default=".")
    sub.add_parser("tree").add_argument("directory")
    files = sub.add_parser("files")
    files.add_argument("--base")
    files.add_argument("paths", nargs="+")
    sub.add_parser("text")
    add = sub.add_parser("add-exception")
    add.add_argument("--repo", default=".")
    add.add_argument("paths", nargs="+")
    args = parser.parse_args(argv)

    home = data_dir()
    if args.mode == "add-exception":
        return main_add_exception(home, args)
    try:
        words = load_words(home)
        exceptions = load_exceptions(home)
    except DataError as e:
        print("leak-guard: {}".format(e), file=sys.stderr)
        return 2
    if words is None:
        print("leak-guard: word list not found in {}. Set it up with the leak-guard skill.".format(home), file=sys.stderr)
        return 2
    if is_stale(words.get("collected_at")):
        print("leak-guard: the word list is more than {} days old. Recollect it with the leak-guard skill.".format(STALE_DAYS), file=sys.stderr)

    errors = []
    try:
        if args.mode == "staged":
            repo, items = repo_id(args.repo), staged_items(args.repo)
        elif args.mode == "worktree":
            repo, items = repo_id(args.repo), worktree_items(args.repo)
        elif args.mode == "tree":
            repo, items = repo_id(args.directory), tree_items(args.directory)
        elif args.mode == "files":
            paths, errors = expand_paths(args.paths)
            repo, items = repo_id(args.base or "."), files_items(paths, args.base)
        else:
            repo, items = repo_id("."), text_items("-", sys.stdin.read())
    except RuntimeError as e:
        print("leak-guard: {}".format(e), file=sys.stderr)
        return 2

    hits = find(items, compile_words(words), exceptions, repo)
    for hit in hits:
        print(format_hit(hit))
    for path in errors:
        print("leak-guard: cannot read {}".format(path), file=sys.stderr)
    if errors:
        return 2
    return 1 if hits else 0


def main_add_exception(home, args):
    try:
        added = add_exceptions(home, args.repo, args.paths)
    except DataError as e:
        print("leak-guard: {}. exceptions.json was not changed.".format(e), file=sys.stderr)
        return 2
    except FileNotFoundError:
        print("leak-guard: word list not found in {}. Set it up with the leak-guard skill.".format(home), file=sys.stderr)
        return 2
    except RuntimeError as e:
        print("leak-guard: {}. exceptions.json was not changed.".format(e), file=sys.stderr)
        return 2
    for kind in sorted(added):
        print("added {}: {}".format(kind, added[kind]))
    print("added: {}".format(sum(added.values())))
    return 0


if __name__ == "__main__":
    sys.exit(main())
