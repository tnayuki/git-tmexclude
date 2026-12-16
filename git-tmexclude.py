#!/usr/bin/python3
"""git tmexclude — keep files and directories that git ignores out of Time Machine backups

  git tmexclude              run in this repository
  git tmexclude -n           only print what would be excluded (mark nothing)
  git tmexclude --all [DIR]  run in every repository under DIR (default: ~/Developer)
  git tmexclude --install    register hooks in ~/.gitconfig (runs in the background on commit, checkout, merge, rewrite)
  git tmexclude --uninstall  remove those hooks

Things git does not have and you cannot recreate, like keys and .env files, are protected by
listing them in git config as tmexclude.keep. Add as many as you like, in ~/.gitconfig or per repository:
  a name     (e.g. .claude, *.key)     anything with that name, anywhere, is never excluded (nor its contents)
  with a /   (e.g. .claude/worktrees)  that path and its contents are never excluded
A directory that contains something matching keep is not excluded as a whole; only the parts without it are.
The mark is the same one tmutil addexclusion sets (the xattr is written directly).
To undo: tmutil removeexclusion <path>.
"""
# /usr/bin/python3 is the Command Line Tools Python (3.9). It ships alongside git, so nothing else is needed.

import ctypes
import ctypes.util
import errno
import os
import shlex
import shutil
import stat
import subprocess
import sys
from datetime import datetime
from fnmatch import fnmatchcase

KEY = b"com.apple.metadata:com_apple_backup_excludeItem"
# Exactly what tmutil addexclusion writes: a binary plist of the string "com.apple.backupd".
# While a backup is running, tmutil waits on backupd and takes seconds per item, so write the value directly.
VALUE = bytes.fromhex(
    "62706C6973743030"
    "5F1011636F6D2E6170706C652E6261636B7570640800000000000001010000000000000001000000000000000000000000000000"
    "1C"
)
HOOK_EVENTS = ["post-checkout", "post-merge", "post-commit", "post-rewrite"]
LOG = os.path.expanduser("~/Library/Logs/git-tmexclude.log")

# Python on macOS has no os.getxattr (it is Linux-only), so call libc directly
_libc = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
_libc.getxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
_libc.getxattr.restype = ctypes.c_ssize_t
_libc.setxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
_libc.setxattr.restype = ctypes.c_int
_libc.fgetxattr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
_libc.fgetxattr.restype = ctypes.c_ssize_t
XATTR_NOFOLLOW = 0x0001  # do not follow symlinks (so nothing outside the repository gets marked)


def marked(path):
    return _libc.getxattr(os.fsencode(path), KEY, None, 0, 0, XATTR_NOFOLLOW) >= 0


def _setxattr(path):
    if _libc.setxattr(os.fsencode(path), KEY, VALUE, len(VALUE), 0, XATTR_NOFOLLOW) == 0:
        return 0
    return ctypes.get_errno()


def mark(path):
    err = _setxattr(path)
    if err == errno.EACCES:
        # xattrs cannot be written on read-only files. If we own it, add write permission briefly and restore it
        try:
            st = os.lstat(path)
        except OSError as e:
            return os.strerror(e.errno)
        if st.st_uid == os.getuid() and not stat.S_ISLNK(st.st_mode):
            try:
                os.chmod(path, st.st_mode | stat.S_IWUSR)
                try:
                    err = _setxattr(path)
                finally:
                    os.chmod(path, stat.S_IMODE(st.st_mode))
            except OSError as e:
                err = e.errno
    return None if err == 0 else os.strerror(err)


def _find_git():
    # /usr/bin/git is an xcrun shim that adds about 10 ms per call. Find the real git once
    exec_path = os.environ.get("GIT_EXEC_PATH")
    if not exec_path:
        r = subprocess.run(["/usr/bin/git", "--exec-path"], capture_output=True, text=True)
        exec_path = r.stdout.strip() if r.returncode == 0 else ""
    candidate = os.path.join(exec_path, "git") if exec_path else ""
    return candidate if candidate and os.access(candidate, os.X_OK) else "/usr/bin/git"


GIT = _find_git()


# git environment variables that change which repository is used or how pathspecs are read.
# Cleared at startup so the repository given with -C is used as is.
# (GIT_CONFIG points only git config at another file, so keep alone would be read from different settings.)
_GIT_ENV_OVERRIDES = [
    "GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_OBJECT_DIRECTORY", "GIT_COMMON_DIR",
    "GIT_NAMESPACE", "GIT_CEILING_DIRECTORIES", "GIT_DISCOVERY_ACROSS_FILESYSTEM", "GIT_PREFIX",
    "GIT_LITERAL_PATHSPECS", "GIT_GLOB_PATHSPECS", "GIT_NOGLOB_PATHSPECS", "GIT_ICASE_PATHSPECS",
    "GIT_CONFIG",
]


def clean_git_env():
    for k in _GIT_ENV_OVERRIDES:
        os.environ.pop(k, None)


class GitError(Exception):
    pass


def git(*args, cwd=None, absent=()):
    """Run git and return its stdout. Return None if the exit code is in absent (an expected
    outcome such as "no value"); raise GitError on any other failure.
    --no-optional-locks: the hook runs in the background, so do not take the index lock and get in
    the way of the git command in the foreground."""
    cmd = [GIT, "--no-optional-locks"] + (["-C", cwd] if cwd else []) + list(args)
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode == 0:
        return os.fsdecode(r.stdout)
    if r.returncode in absent:
        return None
    msg = os.fsdecode(r.stderr).strip() or f"exit {r.returncode}"
    raise GitError(f"git {' '.join(args[:3])}{' ...' if len(args) > 3 else ''}: {msg}")


def lines(s):
    return [l for l in (s or "").split("\n") if l]


def toplevel(d):
    """Top of the worktree. None if bare or outside git. GitError if git fails for any other reason."""
    try:
        bare = git("rev-parse", "--is-bare-repository", cwd=d)
    except GitError as e:
        if "not a git repository" in str(e):
            return None
        raise
    if not bare.startswith("false"):
        return None
    out = git("rev-parse", "--show-toplevel", cwd=d)
    return out[:-1] if out.endswith("\n") else out or None  # strip only the final newline (paths may contain newlines)


# ---- keep matching. Patterns are matched per /-separated component (* does not cross /)

def _parts(k):
    return k.strip("/").split("/")


def covered(rel, keep):
    """rel or one of its ancestors matches keep (so rel is protected as a whole)."""
    parts = rel.split("/")
    for k in keep:
        kp = _parts(k)
        if len(kp) == 1:
            if any(fnmatchcase(p, kp[0]) for p in parts):
                return True
        elif len(parts) >= len(kp) and all(fnmatchcase(a, b) for a, b in zip(parts, kp)):
            return True
    return False


def path_keep_below(rel, keep):
    """Some keep pattern containing / points below rel (e.g. apps/api for apps/*/.env)."""
    parts = rel.split("/")
    return any(len(kp) > len(parts) and all(fnmatchcase(a, b) for a, b in zip(parts, kp))
               for kp in (_parts(k) for k in keep if "/" in k.strip("/")))


def _marked_at(dirfd, name):
    """Whether name inside dirfd is marked (checked by fd so deep paths do not hit the path length limit)."""
    try:
        fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=dirfd)
    except OSError:
        return False
    try:
        return _libc.fgetxattr(fd, KEY, None, 0, 0, 0) >= 0
    finally:
        os.close(fd)


def must_look_inside(path, names):
    """Whether directory path contains something matching a name-only keep pattern, or another worktree (.git).
    Uses fnmatchcase like the keep matching (find -name reads things like [^...] differently).
    os.fwalk follows directory fds, so it can walk deeper than PATH_MAX.
    Subtrees that are already marked are skipped.
    An unreadable place might hold something to protect, so raise OSError (do not exclude it whole)."""
    def fail(e):
        raise e
    for _, subdirs, files, dirfd in os.fwalk(path, onerror=fail):
        for n in subdirs + files:
            if n == ".git" or any(fnmatchcase(n, k) for k in names):
                return True
        subdirs[:] = [n for n in subdirs if not _marked_at(dirfd, n)]
    return False


problems = []  # processing continued, but these are reported as failures at the end
notes = []  # reasons something was not excluded (not failures)


def plan(top, rel, keep, names, out):
    """Add the plan for excluding rel to out. A directory containing a keep match or another worktree is not
    excluded whole; descend into it and exclude only the parts without one. Anything already marked is skipped
    (a directory is walked only the first time it is seen)."""
    if covered(rel, keep):
        return
    path = os.path.join(top, rel)
    if marked(path):
        return
    if os.path.islink(path):
        out.append(rel)  # mark the link itself (do not follow it)
        return
    if os.path.lexists(os.path.join(path, ".git")):
        return  # another worktree; its own .gitignore and keep decide what it excludes
    if os.path.isdir(path):
        try:
            descend = path_keep_below(rel, keep) or must_look_inside(path, names)
        except OSError:
            descend = True  # something deeper is unreadable. Descend one level at a time and leave only the unreadable parts
        try:
            children = sorted(os.listdir(path)) if descend else []
        except OSError as e:
            # if we cannot look inside, it may hold something to protect, so do not exclude it
            problems.append(f"{path}: not excluded, could not look inside: {e}")
            return
        if descend:
            for child in children:
                plan(top, rel + "/" + child, keep, names, out)
            return
    else:
        try:
            st = os.lstat(path)
        except FileNotFoundError:
            return  # gone
        except OSError as e:
            problems.append(f"{path}: not excluded: {e}")
            return
        if st.st_nlink > 1:
            # hard link. The mark goes on the inode, so its other names (maybe a .env to keep) would be excluded too
            notes.append(f"{path}: not excluded, it is a hard link ({st.st_nlink} names)")
            return
    out.append(rel)


def _batches(items, limit=128 * 1024):
    """Split items so the arguments stay under ARG_MAX."""
    batch, size = [], 0
    for it in items:
        n = len(os.fsencode(it)) + 1
        if batch and size + n > limit:
            yield batch
            batch, size = [], 0
        batch.append(it)
        size += n
    if batch:
        yield batch


def candidates(top, keep):
    """What to mark (paths relative to the worktree).

    ls-files --directory collapses a directory whose contents are all ignored into one line. Fast, but too eager:
      - a pattern that matches only the contents, like `node_modules/*`, still collapses to node_modules/
      - config/ holding nothing but an ignored `master.key` collapses too
    Excluding such a directory whole, when no pattern matched it directly, would also drop ordinary files added
    there later. So use status --ignored=matching to list the contents that matched a pattern directly, and
    exclude those one by one.
    """
    ls = git("ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z", cwd=top)
    # ls-files may list both config/ and config/master.key. Drop entries whose ancestor is listed
    collapsed = []
    for e in sorted(e for e in ls.split("\0") if e):
        if collapsed and collapsed[-1].endswith("/") and e.startswith(collapsed[-1]):
            continue
        collapsed.append(e)
    dirs = [e for e in collapsed if e.endswith("/")]

    matching = []
    for batch in _batches([":(literal)" + d for d in dirs]):
        st = git("status", "--porcelain=v1", "-z", "--ignored=matching", "--untracked-files=all", "--", *batch, cwd=top)
        matching += [e[3:] for e in st.split("\0") if e.startswith("!! ")]
    direct = set(matching)
    # group matches by collapsed directory (so we do not scan all of them each time)
    inside = {d: [] for d in dirs}
    for m in matching:
        p = m.rstrip("/")
        while "/" in p:
            p = p.rsplit("/", 1)[0]
            if p + "/" in inside:
                inside[p + "/"].append(m)
                break

    names = [k.strip("/") for k in keep if "/" not in k.strip("/")]
    out = []
    for e in collapsed:
        if not e.endswith("/") or e in direct:
            plan(top, e.rstrip("/"), keep, names, out)
        else:
            for m in inside[e]:
                plan(top, m.rstrip("/"), keep, names, out)
    return out


def run(top, dry_run, quiet):
    """Run in one worktree. False if anything could not be marked."""
    try:
        keep = lines(git("config", "--get-all", "tmexclude.keep", cwd=top, absent=(1,)))
        todo = candidates(top, keep)
    except (GitError, OSError) as e:
        print(f"{datetime.now():%F %T} {top}: {e}", file=sys.stderr)
        return False
    ok = not problems
    for p in problems:
        print(f"{datetime.now():%F %T} {p}", file=sys.stderr)
    if not quiet:
        for n in notes:
            print(n, file=sys.stderr)
    problems.clear()
    notes.clear()
    for rel in todo:
        path = os.path.join(top, rel)
        if dry_run:
            print(path)
            continue
        try:
            err = mark(path)
        except OSError as e:
            err = os.strerror(e.errno) if e.errno else str(e)
        if err is None:
            if not quiet:
                print("excluded: " + path)
        else:
            ok = False
            print(f"{datetime.now():%F %T} failed: {path}: {err}", file=sys.stderr)
    return ok


def repos(under):
    """Worktrees under DIR (.git as a directory or a file), and whether every place could be searched."""
    if not os.path.isdir(under):
        print(f"not a directory: {under}", file=sys.stderr)
        return [], False
    # do not descend into .git; it holds no worktrees (submodule worktrees live elsewhere, with a .git file)
    r = subprocess.run(["/usr/bin/find", under, "-name", ".git", "-print0", "-prune"],
                       stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if r.returncode != 0:  # use what was found even if some directories could not be read
        sys.stderr.write(os.fsdecode(r.stderr))
    ok = r.returncode == 0
    tops = []
    for g in r.stdout.split(b"\0"):
        if not g:
            continue
        try:
            t = toplevel(os.path.dirname(os.fsdecode(g)))
        except GitError as e:
            print(f"{os.fsdecode(g)}: {e}", file=sys.stderr)
            ok = False
            continue
        if t:
            tops.append(t)
    return tops, ok


def supports_config_hooks():
    """Whether this git runs hooks defined in config. Older git accepts any git config key anyway,
    so ask git hook list in a throwaway repository."""
    import tempfile
    with tempfile.TemporaryDirectory() as d:
        try:
            git("init", "-q", cwd=d)
            out = git("-c", "hook.tmexclude-probe.event=pre-commit", "-c", "hook.tmexclude-probe.command=true",
                      "hook", "list", "pre-commit", cwd=d, absent=(1, 129))
        except GitError:
            return False
    return "tmexclude-probe" in (out or "")


def install():
    exe = shutil.which("git-tmexclude")
    if exe is not None:
        exe = os.path.abspath(exe)  # which returns a relative path if PATH has a relative entry
    if exe is None:
        print("git-tmexclude is not on PATH, so git cannot run `git tmexclude --hook`. "
              "Install it (brew install tnayuki/git-tmexclude/git-tmexclude) or link it into PATH first.",
              file=sys.stderr)
        return 1
    if not supports_config_hooks():
        print(f"{GIT} does not run hooks written in git config (hook.<name>.event); a newer git is needed.",
              file=sys.stderr)
        return 1
    git("config", "--global", "--unset-all", "hook.tmexclude.event", absent=(5,))  # 5: not set yet
    for e in HOOK_EVENTS:
        git("config", "--global", "--add", "hook.tmexclude.event", e)
    # Write an absolute path, not relying on PATH (git may run from places without Homebrew on PATH, like GUI clients).
    # || true so that if it cannot start, the post-checkout failure does not fail the checkout
    git("config", "--global", "hook.tmexclude.command", f"{shlex.quote(exe)} --hook || true")
    keep = lines(git("config", "--global", "--get-all", "tmexclude.keep", absent=(1,)))
    print("installed. tmexclude.keep: " + (", ".join(keep) if keep else "(none — nothing is protected)"))
    return 0


def hook():
    """Called from a git hook: drop git's environment, move to the background, and return at once.
    Keep GIT_CONFIG* (which carries config such as -c values) and GIT_EXEC_PATH (where git lives).
    The post-checkout exit code becomes git checkout's exit code, so never fail, whatever happens."""
    try:
        for k in list(os.environ):
            if k.startswith("GIT_") and not k.startswith("GIT_CONFIG") and k != "GIT_EXEC_PATH":
                del os.environ[k]
        clean_git_env()
        top = toplevel(os.getcwd())
        if top is None:
            return
        try:
            os.makedirs(os.path.dirname(LOG), exist_ok=True)
            log = open(LOG, "ab")
        except OSError:
            log = subprocess.DEVNULL
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "-q", "-C", top],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=log,
                         start_new_session=True)  # do not wait; the child keeps running after the parent exits
    except Exception:
        pass


def main(argv):
    clean_git_env()
    if argv[:1] in (["--install"], ["--uninstall"]) and len(argv) > 1:
        print(f"{argv[0]} takes no other options", file=sys.stderr)
        return 2
    if argv[:1] == ["--hook"] and any(a.startswith("-") for a in argv[1:]):
        # git passes only positional arguments; an option here (like -n) is a mistake, not something to ignore
        print("--hook takes no other options", file=sys.stderr)
        return 2
    try:
        if argv[:1] == ["--install"]:
            return install()
        if argv[:1] == ["--uninstall"]:
            # 128 is also returned for failures other than "missing", so check whether it exists first (1: missing)
            if git("config", "--global", "--get-regexp", r"^hook\.tmexclude\.", absent=(1,)) is not None:
                git("config", "--global", "--remove-section", "hook.tmexclude")
            print("uninstalled")
            return 0
    except GitError as e:
        print(e, file=sys.stderr)
        return 1
    if argv[:1] == ["--hook"]:
        hook()  # git passes hook arguments (post-checkout: refs and flag, post-rewrite: amend|rebase); ignore them
        return 0

    dry_run = quiet = all_ = False
    d = "."
    args = list(argv)
    while args:
        a = args.pop(0)
        if a in ("-n", "--dry-run"):
            dry_run = True
        elif a in ("-q", "--quiet"):
            quiet = True
        elif a == "-C":
            if not args:
                sys.exit("-C needs a directory")
            d = args.pop(0)
        elif a == "--all":
            all_ = True
            d = args.pop(0) if args and not args[0].startswith("-") else os.path.expanduser("~/Developer")
        elif a in ("-h", "--help"):
            print(__doc__.strip())
            return 0
        else:
            print(f"unknown option: {a}", file=sys.stderr)
            return 2

    if all_:
        tops, found_all = repos(d)
        results = [run(t, dry_run, quiet) for t in tops]
        return 0 if found_all and all(results) else 1
    try:
        top = toplevel(d)
    except GitError as e:
        sys.exit(str(e))
    if top is None:
        sys.exit("not in a git worktree")
    return 0 if run(top, dry_run, quiet) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
