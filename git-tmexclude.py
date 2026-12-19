#!/usr/bin/python3
"""git tmexclude — keep files and directories that git ignores out of Time Machine backups

  git tmexclude              bring this repository's exclusions in line with .gitignore and keep
  git tmexclude -n           only print what would change ("exclude PATH" / "include PATH"), change nothing
  git tmexclude --all [DIR]  do it in every repository under DIR (default: ~/Developer)
  git tmexclude --install    register hooks in ~/.gitconfig (runs in the background on commit, checkout, merge, rewrite)
  git tmexclude --uninstall  remove those hooks

Things git does not have and you cannot recreate, like keys and .env files, are protected by
listing them in git config as tmexclude.keep. Add as many as you like, in ~/.gitconfig or per repository.
A keep is read like a negated .gitignore line (!pattern): .env* matches at any depth, /.claude and
apps/*/.env from the top of the repository. And as in git, it cannot bring back something inside a
directory that is ignored as a whole: it applies to what .gitignore matches (a node_modules, a build/,
an ignored .env), not to what is inside it, another repository in it included.
The mark is the same one tmutil addexclusion sets (the xattr is written directly).
The hook only adds exclusions (it is quick). After editing keep, run git tmexclude (or --all) to take
off the ones the rules no longer want; only paths git ignores are touched.
To undo one by hand: tmutil removeexclusion <path>.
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
import fnmatch
import functools
import re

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
_libc.removexattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
_libc.removexattr.restype = ctypes.c_int
_libc.fsetxattr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
_libc.fsetxattr.restype = ctypes.c_int
_libc.fremovexattr.argtypes = [ctypes.c_int, ctypes.c_char_p, ctypes.c_int]
_libc.fremovexattr.restype = ctypes.c_int
O_SYMLINK = 0x200000  # macOS: open a symbolic link itself, so its own attributes can be read and changed
XATTR_NOFOLLOW = 0x0001  # do not follow symlinks (so nothing outside the repository gets marked)


def marked(path):
    return _libc.getxattr(os.fsencode(path), KEY, None, 0, 0, XATTR_NOFOLLOW) >= 0


def _at(path, by_path, by_fd):
    """Return by_path(path), or for a path past the 1024-byte limit, by_fd(fd) on it opened one directory at a
    time. Both return 0 or an errno."""
    if len(os.fsencode(path)) < 1000:
        return by_path(path)
    fd = None
    try:
        fd = os.open("/", os.O_RDONLY | os.O_DIRECTORY)
        parent, name = os.path.split(path)
        for part in parent.split("/"):
            if part:
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY, dir_fd=fd)
                os.close(fd)
                fd = nfd
        f = os.open(name, os.O_RDONLY | O_SYMLINK | os.O_NONBLOCK, dir_fd=fd)
    except OSError as e:
        return e.errno
    finally:
        if fd is not None:
            os.close(fd)
    try:
        return by_fd(f)
    finally:
        os.close(f)


def _ok(r):
    return 0 if r >= 0 else ctypes.get_errno()


def marked_checked(path):
    """True or False, or None if the path is gone. OSError if the attribute cannot be read."""
    err = _at(path, lambda p: _ok(_libc.getxattr(os.fsencode(p), KEY, None, 0, 0, XATTR_NOFOLLOW)),
              lambda f: _ok(_libc.fgetxattr(f, KEY, None, 0, 0, 0)))
    if err == 0:
        return True
    if err == errno.ENOATTR:
        return False
    if err == errno.ENOENT:
        return None
    raise OSError(err, os.strerror(err))


def _setxattr(path):
    return _at(path, lambda p: _ok(_libc.setxattr(os.fsencode(p), KEY, VALUE, len(VALUE), 0, XATTR_NOFOLLOW)),
               lambda f: _ok(_libc.fsetxattr(f, KEY, VALUE, len(VALUE), 0, 0)))


def _removexattr(path):
    err = _at(path, lambda p: _ok(_libc.removexattr(os.fsencode(p), KEY, XATTR_NOFOLLOW)),
              lambda f: _ok(_libc.fremovexattr(f, KEY, 0)))
    return 0 if err == errno.ENOATTR else err  # already gone is what we wanted


def mark(path):
    return _write(path, _setxattr)


def unmark(path):
    return _write(path, _removexattr)


def _write(path, op):
    err = op(path)
    if err == errno.EACCES:
        # xattrs cannot be changed on read-only files. If we own it, add write permission briefly and restore it
        try:
            st = os.lstat(path)
        except OSError as e:
            return os.strerror(e.errno)
        if st.st_uid == os.getuid() and not stat.S_ISLNK(st.st_mode):
            try:
                os.chmod(path, st.st_mode | stat.S_IWUSR)
                try:
                    err = op(path)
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


def git(*args, cwd=None, absent=(), input=None):
    """Run git and return its stdout. Return None if the exit code is in absent (an expected
    outcome such as "no value"); raise GitError on any other failure.
    --no-optional-locks: the hook runs in the background, so do not take the index lock and get in
    the way of the git command in the foreground."""
    cmd = [GIT, "--no-optional-locks"] + (["-C", cwd] if cwd else []) + list(args)
    r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       input=os.fsencode(input) if input is not None else None)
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


# ---- keep matching, as .gitignore reads a pattern: per /-separated component (* does not cross /);
# without a / (other than a trailing one) at any depth, with one from the top; ** for any number of
# components; a trailing / for directories only.

def _parse(k):
    """(components, directories only)."""
    dir_only = k.endswith("/")
    k = k.rstrip("/")
    anchored = "/" in k
    kp = [p for p in k.lstrip("/").split("/")]
    return (kp if anchored else ["**"] + kp), dir_only


@functools.lru_cache(maxsize=1024)
def _glob(pat, fold):
    # case-insensitive by the regex, not by lowercasing the pattern, so a range like [A-z] keeps its meaning
    return re.compile(fnmatch.translate(pat), re.IGNORECASE if fold else 0).match


def _fn(name, pat, fold):
    return _glob(pat, fold)(name) is not None


def _match(parts, kp, fold):
    """Whether the components match the pattern's, ** standing for any number of them."""
    @functools.lru_cache(maxsize=None)
    def m(i, j):  # parts[i:] against kp[j:]; memoized, so several ** do not backtrack over the same states
        if j == len(kp):
            return i == len(parts)
        if kp[j] == "**":
            if j == len(kp) - 1:
                return i < len(parts)  # a trailing /** matches what is inside, not the directory itself
            return any(m(k, j + 1) for k in range(i, len(parts) + 1))
        return i < len(parts) and _fn(parts[i], kp[j], fold) and m(i + 1, j + 1)
    return m(0, 0)


def read_keep(top):
    """The keep patterns of a worktree, parsed. Matched without regard to case where git does so too
    (core.ignoreCase, set on the usual case-insensitive macOS volume)."""
    keep = lines(git("config", "--get-all", "tmexclude.keep", cwd=top, absent=(1,)))
    fold = (git("config", "--type=bool", "core.ignoreCase", cwd=top, absent=(1,)) or "").strip() == "true"
    return [_parse(k) for k in keep], fold


def covered(rel, keep, is_dir):
    """rel or one of its ancestors matches keep (so rel is protected as a whole)."""
    pats, fold = keep
    parts = rel.split("/")
    for kp, dir_only in pats:
        if len(kp) == 2 and kp[0] == "**" and kp[1] != "**":
            # a pattern without a /: some component matches it (the last one only if it is a directory, for name/)
            if any(_fn(p, kp[1], fold) for p in (parts[:-1] if dir_only and not is_dir else parts)):
                return True
            continue
        for n in range(1, len(parts) + 1):
            if dir_only and n == len(parts) and not is_dir:
                continue  # ancestors are directories; rel itself must be one
            if _match(parts[:n], kp, fold):
                return True
    return False


problems = []  # processing continued, but these are reported as failures at the end
notes = []  # reasons something was not excluded (not failures)
unplanned = []  # places plan could not see into: their exclusions are left as they are
held = []  # (path, inode) of hard links whose exclusion reconcile left on


def _under(rel, places):
    return any(rel == p or rel.startswith(p + "/") for p in places)


def plan(top, rel, keep, out, resync=False):
    """Add rel (something .gitignore matches) to the plan, unless keep protects it. As in git, what is inside
    an ignored directory goes with it, another repository in it included: keep is the only exception.
    Anything already marked is skipped, unless resync: then the plan is made from the rules alone, as if
    nothing were marked."""
    path = os.path.join(top, rel)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return  # gone
    except OSError as e:
        problems.append(f"{path}: not excluded: {e}")
        unplanned.append(rel)
        return
    if covered(rel, keep, stat.S_ISDIR(st.st_mode)):
        return
    if not resync and marked(path):
        return
    if not stat.S_ISDIR(st.st_mode) and st.st_nlink > 1:
        # hard link (a symbolic link can be one too, ln -P). The mark goes on the inode, so its other names
        # (maybe a .env to keep) would be excluded too
        notes.append(f"{path}: not excluded, it is a hard link ({st.st_nlink} names)")
        return
    out.append(rel)  # a symbolic link is marked itself, not followed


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


def candidates(top, keep, resync=False):
    """What git ignores, as ls-files collapses it, and what to mark in it (paths relative to the worktree).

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

    # what the ignore patterns match themselves: a collapsed directory only when a pattern names it
    roots = []
    for e in collapsed:
        roots += [e] if not e.endswith("/") or e in direct else inside[e]
    roots = [r.rstrip("/") for r in roots]
    out = []
    for r in roots:
        plan(top, r, keep, out, resync)
    return roots, out


def reconcile(top, rel, keep, want, actions):
    """Inside what git ignores, compare the marks with the plan (want): mark what the plan names, and take the
    mark off anything else. Looks inside everything, also what the plan excludes whole, so that a mark left on a
    file inside it from an earlier plan does not stay with the file when it is moved out.
    Nothing git does not ignore is touched, so an exclusion set by hand with tmutil on a tracked path stays.
    Another worktree inside is left to its own run. Walks with directory fds, so it goes past the path limit."""
    parent, name = os.path.split(os.path.join(top, rel))
    try:
        pfd = os.open(parent, os.O_RDONLY | os.O_DIRECTORY)
    except OSError as e:
        problems.append(f"{parent}: could not look inside to bring its exclusions in line: {e}")
        return
    try:
        _reconcile(top, pfd, name, rel, keep, want, actions)
    finally:
        os.close(pfd)


def _reconcile(top, pfd, name, rel, keep, want, actions, inside=False):
    """inside: under a directory the plan excludes whole. Only stale marks are cleaned up there, which changes
    nothing while that directory stays excluded, so what cannot be read there is skipped without a word."""
    path = os.path.join(top, rel)

    def problem(msg):
        if not inside:
            problems.append(msg)
    try:
        st = os.stat(name, dir_fd=pfd, follow_symlinks=False)
        is_marked = marked_checked(path)
    except FileNotFoundError:
        return  # gone
    except OSError as e:
        problem(f"{path}: could not tell whether it is excluded: {e}")
        return
    if is_marked is None:
        return  # gone
    if rel in want:
        if not is_marked:
            actions.append(("exclude", rel, None))
    elif is_marked and not _under(rel, unplanned):  # what plan could not see, it could not judge
        if not stat.S_ISDIR(st.st_mode) and st.st_nlink > 1 and (inside or not covered(rel, keep, False)):
            # the mark is on the inode; another name of it, outside what git ignores, may have been excluded on purpose.
            # (One that keep protects has its mark taken off anyway: what keep names must be backed up. Inside an
            # ignored directory keep protects nothing, so there it is only a stale mark and stays.)
            held.append((path, (st.st_dev, st.st_ino), st.st_nlink))
        else:
            actions.append(("include", rel, (st.st_dev, st.st_ino)))
    if not stat.S_ISDIR(st.st_mode):
        return
    try:
        fd = os.open(name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=pfd)
    except OSError as e:
        if not any(p.startswith(path + ":") for p in problems):  # plan may have reported it already
            problem(f"{path}: could not look inside to bring its exclusions in line: {e}")
        return
    try:
        children = sorted(os.listdir(fd))
        if ".git" in children:
            return
        for child in children:
            _reconcile(top, fd, child, rel + "/" + child, keep, want, actions, inside or rel in want)
    except OSError as e:
        problem(f"{path}: could not look inside to bring its exclusions in line: {e}")
    finally:
        os.close(fd)


def ignored_by_another(top, tops, skipped):
    """top is inside a place that another of tops ignores and does not keep: it is excluded with that place,
    so --all leaves it alone. (In a kept place, such as a worktree under .claude/worktrees, it still excludes
    what it ignores itself.) Only among tops: a repository at ~ that ignores * (dotfiles) must not silence
    every repository under it. skipped: tops already left alone; what is inside them is left alone too."""
    d = os.path.dirname(top)
    while d not in tops:
        if os.path.dirname(d) == d:
            return False
        d = os.path.dirname(d)
    if d in skipped:
        return True
    parts = os.path.relpath(top, d).split("/")
    prefixes = ["/".join(parts[:n]) for n in range(1, len(parts) + 1)]
    try:
        # ./ in front so that a name like :repo is not read as pathspec magic (check-ignore has no :(literal))
        out = git("check-ignore", "-z", "--stdin", cwd=d, absent=(1,),
                  input="".join("./" + p + "\0" for p in prefixes))
        keep = read_keep(d)
    except GitError:
        return False
    ignored = set(e[2:] if e.startswith("./") else e for e in (out or "").split("\0") if e)
    unit = next((p for p in prefixes if p in ignored), None)  # what the parent excludes as a whole
    return unit is not None and not covered(unit, keep, True)


def run(top, dry_run, quiet, sync=True):
    """Run in one worktree. False if anything could not be marked.
    sync: also take the mark off ignored paths the rules no longer exclude (after keep or .gitignore changed).
    Without it (from the hook) only what is not marked yet is looked at, which is quick."""
    try:
        keep = read_keep(top)
        ignored, todo = candidates(top, keep, resync=sync)
        if sync:
            want, actions = set(todo), []
            for rel in ignored:
                reconcile(top, rel, keep, want, actions)
            freed = {ino for op, _, ino in actions if op == "include"}
            left = [(path, n) for path, ino, n in held if ino not in freed]
            # plan's "not excluded" would contradict these: they stay excluded through their other name
            hard = {f"{path}: not excluded, it is a hard link ({n} names)" for path, n in left}
            notes[:] = [m for m in notes if m not in hard]
            notes.extend(f"{path}: left excluded, it is a hard link ({n} names)" for path, n in left)
        else:
            actions = [("exclude", rel, None) for rel in todo]
    except (GitError, OSError) as e:
        print(f"{datetime.now():%F %T} {top}: {e}", file=sys.stderr)
        return False
    ok = not problems
    for p in problems:
        print(f"{datetime.now():%F %T} {p}", file=sys.stderr)
    if not quiet:
        for n in notes:
            print(n, file=sys.stderr)
    for l in (problems, notes, unplanned, held):
        l.clear()
    failed = []  # directories that could not be excluded: what is excluded inside them stays so
    for op, rel, _ in actions:
        path = os.path.join(top, rel)
        if op == "include" and _under(rel, failed):
            continue
        if dry_run:
            print(f"{op} {path}")
            continue
        try:
            err = (mark if op == "exclude" else unmark)(path)
        except OSError as e:
            err = os.strerror(e.errno) if e.errno else str(e)
        if err is None:
            if not quiet:
                print(f"{op}d: {path}")
        else:
            ok = False
            print(f"{datetime.now():%F %T} failed: {path}: {err}", file=sys.stderr)
            if op == "exclude":
                failed.append(rel)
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
        subprocess.Popen([sys.executable, os.path.abspath(__file__), "--add-only", "-q", "-C", top],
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
    sync = True
    d = "."
    args = list(argv)
    while args:
        a = args.pop(0)
        if a in ("-n", "--dry-run"):
            dry_run = True
        elif a in ("-q", "--quiet"):
            quiet = True
        elif a == "--add-only":
            sync = False  # internal, for the hook: only add exclusions, do not look inside what is already excluded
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
        everyone, skipped, results = set(tops), set(), []
        for t in sorted(tops):  # a repository before those inside it
            if ignored_by_another(t, everyone, skipped):
                skipped.add(t)
            else:
                results.append(run(t, dry_run, quiet, sync))
        return 0 if found_all and all(results) else 1
    try:
        top = toplevel(d)
    except GitError as e:
        sys.exit(str(e))
    if top is None:
        sys.exit("not in a git worktree")
    return 0 if run(top, dry_run, quiet, sync) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
