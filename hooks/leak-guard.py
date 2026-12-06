#!/usr/bin/env python3
"""AI が Bash で git commit を実行する直前 (PreToolUse) に、コミットに会社関連の語が入っていないかを検査する。

検査には skills/leak-guard/scripts/check.py の関数を使い、語のリストなどのデータは check.py と同じ場所から読む。
出力は次のとおりで、どれも当たった語そのものは書き足さない。示すファイルのパス・リポジトリの識別子・データの置き場所のパスは、語が含まれていてもそのまま出す。
- 該当があれば、場所と種類と次の手順を理由に添えてコミットを止める
- データの置き場所がコミットするリポジトリの中にあれば、語のリストごとコミットされないようにコミットを止める
- コミットより前の cd や git -C のパスに変数などがあるか、cd が括弧・波括弧・引用符の中にあり、どのリポジトリにコミットするかを決められなければ、コミットを止めて書き方を変えてもらう
- 対象のリポジトリで、1 つのコマンドに git commit が 2 つ以上あるか、git commit より前にファイルを書き換えないと分かるコマンド (SAFE_GIT_COMMANDS・SAFE_COMMANDS・COMMAND_PREFIXES と変数の代入) 以外があれば、コミットを止めてコマンドを分けてもらう
  - 2 つ目からのコミットに入る中身と、git commit より前のコマンドが書き換える中身は、hook が動く時点の作業ツリーとステージにまだないので検査できない
  - git commit が 2 つ以上あり、cd・pushd・popd・git -C で移動するコマンドは、2 つ目からのコミットのリポジトリを決められないので、どのリポジトリでも止める
- 該当がなく、語のリストが古ければ、止めずに集め直しを勧める文面を AI の文脈に足す
- hook の中で例外が起きたときは、止めずに、検査できなかったことと読めなかったファイルを AI の文脈に足し、標準エラーにも 1 行出す
人間が自分で打つコミットには効かせず、AI のコミットだけを対象にするので、git の pre-commit hook ではなく Claude Code の hook にする。
語のリストがなければ、leak-guard を使わないと選んだ人のコミットのたびに知らせが出ないよう、何も出さずに通す。
hook の不具合ですべてのコミットが止まらないよう、例外が起きたときはコミットを止めない。
git の全体のオプションを挟んだ形や、コマンドの途中の git も拾うので、git commit でないコマンドを検査することや、git commit が 2 つあるとみなして止めることがあるが、検査の抜けを残すよりよいので広めに拾う。
ただし、grep "git commit" のように引数の文字列に書いただけの git commit でコミットしないコマンドを止めないよう、引用符の中の git commit は、sh -c・bash -c・zsh -c・eval に渡す文字列のときだけ拾う。
コミットメッセージを読み取れるのは次の形式だけで、それ以外の形式ではメッセージを検査しない。
- heredoc (<<EOF・<<'EOF'・<<"EOF"・<<-EOF)
- -m "..."・-m '...'・-m"..."・-m <値>・--message=<値>・--message <値>
  - 値は、-m 'don'\''t' のように引用符の部分をつないだ 1 つの語でもよい
- -F <file>・--file=<file>・--file <file>
"""
import json
import os
import re
import sys

# -C $(pwd) のようなコマンド置換も 1 つの値として読み、パスを決められない値として止められるようにする
ARG = r"(?:\"[^\"]*\"|'[^']*'|\$\([^()]*\)|[^\s;&|()\"'])+"
GIT = r"(?<![\w.-])(?:[\w.~/-]*/)?git[ \t]+"
# -C <dir> のように値を空白で区切る全体のオプションは、値を次の語と取り違えないよう先に試す
GLOBAL_OPTIONS = (
    r"((?:(?:-[Cc]|--(?:git-dir|work-tree|namespace|exec-path|config-env|super-prefix))[ \t]+{a}[ \t]+"
    r"|--?[A-Za-z][\w-]*(?:={a})?[ \t]+)*)"
).format(a=ARG)
GIT_COMMIT = re.compile(GIT + GLOBAL_OPTIONS + r"commit(?![\w-])")
# 引用符の直前がこの形なら、引用符の中の文字列はシェルがコマンドとして実行する
SHELL_STRING = re.compile(r"(?:(?<![\w.-])(?:[\w.~/-]*/)?(?:sh|bash|zsh)(?:[ \t]+-[A-Za-z]+)*?[ \t]+-[A-Za-z]*c[A-Za-z]*|(?<![\w.-])eval)[ \t]+$")
GIT_STAGING = re.compile(GIT + GLOBAL_OPTIONS + r"(?:add|stage|rm)(?![\w-])")
GIT_INVOCATION = re.compile(GIT + GLOBAL_OPTIONS)
GIT_SUBCOMMAND = re.compile(GIT + GLOBAL_OPTIONS + r"([\w-]+)")
DASH_C = re.compile(r"(?:^|\s)-C[ \t]+({})".format(ARG))
DIR_CHANGE = re.compile(r"(?:^|[;&|(\n])[ \t]*(?:(?:if|then|else|do|!)[ \t]+)*(cd|pushd|popd)(?![\w.-])")
# bash -c "cd ..." や { cd ...; } のように引用符や波括弧の直後で移動する形も、括弧や引用符の中の移動として見つけるので、区切りに引用符と波括弧を足す
NESTED_DIR_CHANGE = re.compile(r"(?:^|[;&|(\n\"'`{])[ \t]*(?:(?:if|then|else|do|!)[ \t]+)*(cd|pushd|popd)(?![\w.-])")
# here-string (<<<) は本文を持たないので、heredoc として読まない
HEREDOC = re.compile(r"(?<!<)<<(?!<)-?[ \t]*(['\"]?)(\w+)\1[^\n]*\n(.*?)\n[ \t]*\2(?=\s|\)|$)", re.S)
# 'don'\''t ...' のように引用符の部分と引用符のない部分をつないだ値も 1 つの語として読み、後ろの部分を読み落とさないようにする
MESSAGE_OPTION = re.compile(
    r"(?:^|\s)(?:-[A-Za-z]*m[ \t]*|--message(?:=|[ \t]+))((?:\"(?:[^\"\\]|\\.)*\"|'[^']*'|\\.|[^\s\"';&|()\\])+)"
)
FILE_OPTION = re.compile(r"(?:^|\s)(?:-F[ \t]*|--file(?:=|[ \t]+))(?:\"([^\"]*)\"|'([^']*)'|([^\s\"';&|]+))")
TOKEN = re.compile(
    r"[ \t]*(?:\\\n[ \t]*)*(?:(&&|\|\||[;&|\n()])|((?:\"(?:[^\"\\]|\\.)*\"|'[^']*'|\\.|[^\s;&|()\"'\\])+))"
)
QUOTE_PART = re.compile(r"\"((?:[^\"\\]|\\.)*)\"|'([^']*)'|\\(.)")
REDIRECT = re.compile(r"\d*(?:>>?|<)&?")
LONG_VALUE_OPTIONS = {
    "--author", "--date", "--message", "--file", "--template", "--reuse-message", "--reedit-message",
    "--fixup", "--squash", "--cleanup", "--trailer",
}
SHORT_VALUE_OPTIONS = "mFcCt"
# 値を同じ語にだけ付けられるので、後ろの文字はすべて値になる
SHORT_ATTACHED_OPTIONS = "Su"
# ステージしていない作業ツリーの中身をコミットに入れるオプション
WORKTREE_LONG_OPTIONS = {"--all", "--only", "--include", "--pathspec-from-file"}
WORKTREE_SHORT_OPTIONS = "aio"
# git commit より前にあっても検査の抜けにならないコマンド。git add・git rm が変える中身は、hook が作業ツリーを検査して拾う
# gitignore で除外したファイルを強制してステージする git add・git stage は、そのファイルを作業ツリーの検査で拾えないので除く
SAFE_GIT_COMMANDS = {"add", "stage", "rm", "status", "diff", "log", "show"}
FORCE_OPTION = re.compile(r"--force$|-[A-Za-z]*f[A-Za-z]*$")
SAFE_COMMANDS = {"cd", "pushd", "popd", "export"}
# コマンドの名前の前に置ける語で、それ自体はファイルを書き換えない
COMMAND_PREFIXES = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "!", "{", "}", "env"}
ASSIGNMENT = re.compile(r"[A-Za-z_]\w*=")
# ファイルに書かない向け先 (>/dev/null・2>&1 など) は、書き込みとみなさないよう先に外す
HARMLESS_REDIRECT = re.compile(r"\d*>>?[ \t]*/dev/null(?![\w/.-])|\d*>&(?:\d+|-)")

UNRESOLVED_CD = (
    "leak-guard: cannot tell which repository this commit runs in, because the command changes the directory "
    "(with cd, pushd or git -C) to a path that cannot be resolved before it runs "
    "(for example a variable, a command substitution or ~user), "
    "or changes it inside parentheses, braces, a command substitution or quotes. "
    "Write the path without variables, as git -C <directory> commit ..., or run cd and git commit as separate commands."
)
MULTIPLE_COMMITS = (
    "leak-guard: this command runs git commit more than once, and only the first commit can be checked "
    "before the command runs. Run each git commit as a separate command."
)
COMMAND_BEFORE_COMMIT = (
    "leak-guard: this command runs other commands before git commit, and the files they may change cannot be "
    "checked before the command runs. Only git add (without -f or --force), git rm, git status, git diff, "
    "git log, git show, cd, pushd, "
    "popd, variable assignments, export and env can come before git commit in the same command. "
    "Run the other commands first, then run git commit as a separate command."
)


def first_group(match):
    return next(g for g in match.groups() if g is not None)


def words_until_end(text):
    """text の先頭から、次の ; や && などの区切りまでのシェルの語を、引用符を付けたまま返す。"""
    words = []
    pos = 0
    while pos < len(text):
        m = TOKEN.match(text, pos)
        if not m or m.group(2) is None:
            break
        words.append(m.group(2))
        pos = m.end()
    return words


def nested_flags(command, end):
    """command の end より前の各文字が、括弧 (サブシェル・コマンド置換)・波括弧・引用符の中にあるかを並べて返す。

    波括弧は、${VAR} や {a,b} と見分けるよう、前後が空白か区切りのときだけ数える。
    """
    flags = []
    single = double = backtick = False
    depth = 0
    escaped = False
    for i, ch in enumerate(command[:end]):
        flags.append(single or double or backtick or depth > 0)
        before = command[i - 1] if i > 0 else " "
        after = command[i + 1] if i + 1 < len(command) else " "
        if escaped:
            escaped = False
        elif ch == "\\" and not single:
            escaped = True
        elif ch == "'" and not double and not backtick:
            single = not single
        elif ch == '"' and not single:
            double = not double
        elif ch == "`" and not single:
            backtick = not backtick
        elif not (single or double or backtick):
            if ch == "(" or (ch == "{" and before in " \t\n;&|(" and after in " \t\n"):
                depth += 1
            elif ch == ")" or (ch == "}" and before in " \t\n;" and after in " \t\n;&|)"):
                depth = max(depth - 1, 0)
    return flags


def resolve_path(directory, word):
    """シェルの語 word を、directory から見たパスにして返す。

    変数・コマンド置換・グロブ・~<ユーザー名> を含む語は、実行の前にパスを決められないので None を返す。
    """
    if any(c in word for c in "$`*?["):
        return None
    path = QUOTE_PART.sub(first_group, word)
    if path.startswith("~"):
        if path != "~" and not path.startswith("~/"):
            return None
        path = os.path.expanduser(path)
    return os.path.normpath(os.path.join(directory, path))


def trace_directory(command, end, cwd):
    """command の end より前にある cd と pushd をたどって、その時点の作業ディレクトリを返す。

    たどれない移動 (変数・コマンド置換・グロブ・cd -・popd、括弧・波括弧・引用符の中の移動など) があれば None を返す。
    括弧や引用符の中の移動は、別のシェルで実行されてコミットするディレクトリに効かないことがあり、効くかを実行の前に決められないので、たどれない移動とする。
    波括弧の中の移動は今のシェルに効くが、波括弧の後に続くコマンドまでたどる作りにしていないので、同じくたどれない移動とする。
    """
    flags = nested_flags(command, end)
    if any(flags[m.start(1)] for m in NESTED_DIR_CHANGE.finditer(command, 0, end)):
        return None
    directory = cwd
    for m in DIR_CHANGE.finditer(command, 0, end):
        name = m.group(1)
        if name == "popd":
            return None
        args = [w for w in words_until_end(command[m.end():end]) if not (w.startswith("-") and len(w) > 1)]
        if not args:
            if name == "pushd":
                return None
            directory = os.path.expanduser("~")
            continue
        if len(args) > 1 or args[0] == "-" or args[0].startswith("+"):
            return None
        directory = resolve_path(directory, args[0])
        if directory is None:
            return None
    return directory


def commit_dir(directory, git_options):
    """git -C の指定をたどって、コミットするディレクトリを返す。-C の値からパスを決められなければ None を返す。"""
    for m in DASH_C.finditer(git_options):
        directory = resolve_path(directory, m.group(1))
        if directory is None:
            return None
    return directory


def runs_other_commands(command, end):
    """command の end より前に、ファイルを書き換えないと分かるコマンド以外があれば True を返す。

    $(...) の中のコマンドも、区切りの ( と ) で分かれるので、1 つのコマンドとして調べる。
    """
    text = HARMLESS_REDIRECT.sub(" ", command[:end])
    words = []
    pos = 0
    while pos <= len(text):
        m = TOKEN.match(text, pos)
        if m and m.group(2) is not None:
            words.append(m.group(2))
            pos = m.end()
            continue
        if words and is_other_command(words):
            return True
        words = []
        if not m:
            break
        pos = m.end()
    return False


def is_other_command(words):
    """1 つのコマンドの語の並びが、ファイルを書き換えないと分かるコマンドでなければ True を返す。

    ファイルに書く向け先・`...` のコマンド置換・git の --output があれば、コマンドの名前によらず True を返す。
    """
    if any(">" in QUOTE_PART.sub("", w) or "`" in w or w.startswith("--output") for w in words):
        return True
    i = 0
    while i < len(words) and (words[i] in COMMAND_PREFIXES or ASSIGNMENT.match(words[i])):
        i += 1
    if i == len(words) or words[i] in SAFE_COMMANDS:
        return False
    text = " ".join(words[i:]) + " "
    m = GIT_SUBCOMMAND.match(text)
    if not (m and m.group(2) in SAFE_GIT_COMMANDS):
        return True
    return m.group(2) in ("add", "stage") and any(FORCE_OPTION.match(w) for w in text[m.end():].split())


def quote_starts(command):
    """command の各文字について、いちばん内側の引用符の開き位置を並べて返す。引用符の中でなければ None を並べる。

    "$(...)" やバッククォートの中は、引用符の中でもコマンドとして実行されるので、引用符の外として扱う。
    """
    starts = []
    stack = []
    escaped = False
    i = 0
    while i < len(command):
        ch = command[i]
        top = stack[-1] if stack else None
        starts.append(top[1] if top and top[0] in "'\"" else None)
        if escaped:
            escaped = False
        elif top and top[0] == "'":
            if ch == "'":
                stack.pop()
        elif ch == "\\":
            escaped = True
        elif top and top[0] == '"' and ch == '"':
            stack.pop()
        elif ch == "$" and command[i + 1:i + 2] == "(":
            starts.append(starts[-1])
            stack.append(("(", i))
            i += 1
        elif ch == "`":
            if top and top[0] == "`":
                stack.pop()
            else:
                stack.append(("`", i))
        elif top and top[0] == '"':
            pass
        elif ch in "'\"":
            stack.append((ch, i))
        elif ch == "(":
            stack.append(("(", i))
        elif ch == ")" and top and top[0] == "(":
            stack.pop()
        i += 1
    return starts


def commit_matches(command):
    """command の中で、コミットを実行する git commit の当たりを並べて返す。

    引用符の中の当たりは、その引用符が sh -c・bash -c・zsh -c・eval に渡す文字列のときだけ含める。
    """
    return [m for m in GIT_COMMIT.finditer(command) if runs_as_command(command, m.start())]


def runs_as_command(command, pos):
    """command の pos の位置の文字列を、シェルがコマンドとして実行するなら True を返す。

    sh -c に渡す文字列の中は、渡した先のシェルが引用符を読み直すので、文字列の中身でもう一度調べる。
    """
    start = quote_starts(command)[pos]
    if start is None:
        return True
    if not SHELL_STRING.search(command, 0, start):
        return False
    return runs_as_command(command[start + 1:], pos - start - 1)


def heredoc_matches(command):
    """command の中の heredoc の当たりを並べて返す。

    -m 'fix << operator' のように引用符の中に書いた << は heredoc ではないので含めない。
    """
    starts = quote_starts(command)
    return [m for m in HEREDOC.finditer(command) if starts[m.start()] is None]


def extract_messages(command, directory):
    """コマンドからコミットメッセージを取り出して返す。取り出せなければ空のリストを返す。"""
    heredocs = heredoc_matches(command)
    messages = [m.group(3) for m in heredocs]
    for m in MESSAGE_OPTION.finditer(command):
        # -m "$(cat <<'EOF' ... EOF)" の本文は heredoc として取り出し済みなので、二重に読まない
        if not any(m.start() <= h.start() < m.end() for h in heredocs):
            messages.append(QUOTE_PART.sub(first_group, m.group(1)))
    for m in FILE_OPTION.finditer(command):
        path = os.path.expanduser(first_group(m))
        try:
            with open(os.path.join(directory, path), encoding="utf-8") as f:
                messages.append(f.read())
        except OSError:
            pass
    return messages


def commits_worktree(command, commit):
    """ステージしていない作業ツリーの中身をコミットに入れる形なら True を返す。

    git add . && git commit・git commit -a・git commit <パス> などでは、hook が動く時点のインデックスはコミットする中身と違う。
    """
    if GIT_STAGING.search(command, 0, commit.start()):
        return True
    args = words_until_end(command[commit.end():])
    i = 0
    while i < len(args):
        arg = args[i]
        i += 1
        if REDIRECT.match(arg):
            # > file のように向け先が次の語にあるときは、向け先をパスと取り違えないよう読み飛ばす
            if REDIRECT.fullmatch(arg):
                i += 1
            continue
        if arg == "--":
            return True
        if arg.startswith("--"):
            name = arg.split("=", 1)[0]
            if name in WORKTREE_LONG_OPTIONS:
                return True
            if "=" not in arg and name in LONG_VALUE_OPTIONS:
                i += 1
            continue
        if arg.startswith("-") and len(arg) > 1:
            for j, c in enumerate(arg[1:], 1):
                if c in WORKTREE_SHORT_OPTIONS:
                    return True
                if c in SHORT_VALUE_OPTIONS:
                    if j == len(arg) - 1:
                        i += 1
                    break
                if c in SHORT_ATTACHED_OPTIONS:
                    break
            continue
        return True
    return False


def is_inside(path, directory):
    """path が directory かその下にあれば True を返す。"""
    path, directory = os.path.realpath(path), os.path.realpath(directory)
    return os.path.commonpath([path, directory]) == directory


def output(fields):
    print(json.dumps({"hookSpecificOutput": dict(hookEventName="PreToolUse", **fields)}, ensure_ascii=False))


def deny(reason):
    output({"permissionDecision": "deny", "permissionDecisionReason": reason})


def main():
    try:
        data = json.load(sys.stdin)
    except ValueError:
        return 0
    if data.get("tool_name") != "Bash":
        return 0
    original = (data.get("tool_input") or {}).get("command", "")
    # heredoc の本文に cd や git の語があっても、コマンドとして読まないよう外す
    command = original
    for m in reversed(heredoc_matches(original)):
        command = command[:m.start()] + command[m.end():]
    commits = commit_matches(command)
    if not commits:
        return 0
    commit = commits[0]

    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "skills", "leak-guard", "scripts"))
    import check

    home = check.data_dir()
    words = check.load_words(home)
    if words is None:
        return 0

    multiple = len(commits) > 1
    # -m "fix; cd x" のようにメッセージに書いた cd を、移動と数えないよう外してから探す
    unquoted = MESSAGE_OPTION.sub(" ", command)
    moves = NESTED_DIR_CHANGE.search(unquoted) or any(DASH_C.search(m.group(1)) for m in GIT_INVOCATION.finditer(unquoted))
    # 移動があると 2 つ目からのコミットのリポジトリを決められず、対象のリポジトリかを確かめられないので、リポジトリを決める前に止める
    if multiple and moves:
        deny(MULTIPLE_COMMITS)
        return 0
    directory = trace_directory(command, commit.start(), data.get("cwd") or os.getcwd())
    if directory is None:
        deny(UNRESOLVED_CD)
        return 0
    directory = commit_dir(directory, commit.group(1))
    if directory is None:
        deny(UNRESOLVED_CD)
        return 0
    top = check.toplevel(directory)
    if top is None:
        return 0
    if is_inside(home, top):
        deny(
            "leak-guard: the leak-guard data directory ({}) is inside this repository ({}), "
            "so the word list could be committed. Move the data directory out of the repository, "
            "or ask the user how to proceed.".format(home, top)
        )
        return 0

    repos = check.read_json(os.path.join(home, "repos.json"), {}, dict)
    repo = check.repo_id(top)
    if repo in repos.get("skip", []):
        return 0
    if multiple:
        deny(MULTIPLE_COMMITS)
        return 0
    if runs_other_commands(command, commit.start()):
        deny(COMMAND_BEFORE_COMMIT)
        return 0

    whole = commits_worktree(command, commit)
    items = check.staged_items(top)
    # git add <別のファイル> && git commit は、ステージした後に作業ツリーで直したファイルもステージの中身のままコミットするので、作業ツリーに加えてステージも検査する
    if whole:
        items.extend(check.worktree_items(top))
    for message in extract_messages(original, directory):
        items.extend(check.text_items(check.MESSAGE_NAME, message))
    exceptions = check.load_exceptions(home)
    hits = check.find(items, check.compile_words(words), exceptions, repo)

    if hits:
        lines = [
            "leak-guard: this commit contains company-related words. "
            "Locations and kinds (the words themselves are not shown):",
        ]
        lines.extend("  " + check.format_hit(h) for h in hits)
        lines.extend([
            "",
            "Next steps:",
            "- Fix the locations above.",
            "- If a word is fine to publish or a location is unrelated, confirm with the user "
            "following the leak-guard skill, then either drop the word with collect.py drop "
            "(fine to publish anywhere) or add exceptions with check.py add-exception (unrelated at this location).",
        ])
        if repo not in repos.get("check", []):
            lines.append(
                "- This repository ({}) is not listed in repos.json. Ask the user whether to check it, "
                "then record the answer with collect.py target check or collect.py target skip "
                "following the leak-guard skill.".format(repo)
            )
        if whole:
            lines.append(
                "- This command commits changes that are not staged yet (git add or git rm before "
                "git commit, or git commit with -a, -o, -i or paths), so all changes since HEAD were checked, "
                "including files that may not be committed. Run git add and git commit separately "
                "to check only what is committed. The staged contents were also checked, so a location "
                "where the word is not found in the working tree is in the staged version of the file; "
                "it goes away when the file is staged again."
            )
        deny("\n".join(lines))
    elif check.is_stale(words.get("collected_at")):
        output({"additionalContext": (
            "leak-guard found no company-related words in this commit. "
            "Its word list was collected on {}, more than {} days ago, so words added since then are not checked. "
            "Tell the user that the list can be recollected with the leak-guard skill.".format(
                words.get("collected_at"), check.STALE_DAYS)
        )})
    return 0


def report_failure(error):
    """例外で検査できなかったことを、標準エラーと AI の文脈に知らせる。

    例外の文面には語が入りうるので、データのファイルを読めないときはファイル名と例外の種類だけを、それ以外は例外の種類だけを出す。
    """
    data_error = getattr(sys.modules.get("check"), "DataError", ())
    if isinstance(error, data_error):
        what = "{} in the leak-guard data directory could not be read ({})".format(error.filename, error.cause)
    else:
        what = "the leak-guard hook failed ({})".format(type(error).__name__)
    print("leak-guard: {}; the commit was not checked.".format(what), file=sys.stderr)
    output({"additionalContext": (
        "leak-guard did not check this commit because {}. The commit was not blocked. "
        "Until this is fixed, leak-guard does not check any commit, so tell the user about it.".format(what)
    )})


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        report_failure(e)
        sys.exit(0)
