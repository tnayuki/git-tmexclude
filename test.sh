#!/bin/zsh
# Tests for git-tmexclude. Builds a throwaway repository and checks the results both via the hook and when run directly.
# Outside Time Machine's scope (/tmp, /var/folders) isexcluded reports everything as Excluded, so this runs under this directory.
# To be independent of your ~/.gitconfig and PATH, only the git config and commands set up here are used.
set -u
HERE=${0:A:h}
T=$HERE/tmp-test
[[ -e $T ]] && { print -u2 "$T already exists"; exit 1 }
mkdir -p $T/bin $T/r || exit 1
ln -s $HERE/git-tmexclude.py $T/bin/git-tmexclude
export PATH=$T/bin:$PATH GIT_CONFIG_GLOBAL=$T/gitconfig GIT_CONFIG_NOSYSTEM=1
unset GIT_DIR GIT_WORK_TREE GIT_INDEX_FILE GIT_OBJECT_DIRECTORY GIT_COMMON_DIR GIT_CEILING_DIRECTORIES
cat > $GIT_CONFIG_GLOBAL <<'EOF'
[user]
	name = t
	email = t@t
[hook "tmexclude"]
	event = post-commit
	command = git tmexclude --hook
[tmexclude]
	keep = .env*
	keep = *.key
	keep = *.tfstate
	keep = *.tfvars
	keep = .claude
	keep = keepdir
	keep = apps/*/.env
	keep = cfg/master.key
	keep = [!R]*.md
EOF

cd $T/r || exit 1
git init -q || exit 1
# This directory is itself inside a git repository. Make sure this is the top so nothing is committed to the outer one
[[ $(git rev-parse --show-toplevel) == ${PWD:A} ]] || { print -u2 "not an isolated repository"; exit 1 }
mkdir -p config node_modules/a .terraform/providers sub src .claude/worktrees/w keepdir/inner \
  secretdir apps/api apps/web cfg vendor/other docs locked/inner deep hl
printf '%s\n' node_modules/ .env .env.local config/master.key '*.tfstate' '*.tfvars' '*.log' .DS_Store .terraform/ \
  sub/out.bin .claude/worktrees/ keepdir/ secretdir/ apps/ 'cfg/*' vendor/ docs/ locked/ deep/ hl/ repolink > .gitignore
for f in .env .env.local config/master.key terraform.tfstate prod.tfvars app.log .DS_Store \
  .terraform/terraform.tfstate .terraform/providers/p sub/out.bin node_modules/a/x src/a.log src/ok.txt \
  .claude/worktrees/w/f keepdir/inner/f secretdir/deploy.key secretdir/cache.bin \
  apps/api/.env apps/api/out.js apps/web/out.js cfg/master.key cfg/cache.bin vendor/other/x docs/notes.md\
  locked/inner/x locked/y; do
  : > $f
done
ln -s /etc/hosts linked.log   # must not mark the symlink target (/etc/hosts)
: > ro.log; chmod 444 ro.log  # mark it even though read-only, and restore the mode
git init -q vendor/lib && : > vendor/lib/tracked && git -C vendor/lib add tracked  # another repository inside an ignored place
chmod 000 locked/inner        # a directory we cannot look into may hold something to keep, so it is not excluded whole
: > hl/.env.shared; ln hl/.env.shared hl/debug.log  # do not mark a hard link to a kept .env (they share the inode)
ln -s vendor/lib repolink     # a symlink to another repository: mark the link itself
(cd deep && for i in {1..12}; do d=$(printf 'd%.0s' {1..100}); mkdir $d && cd $d; done; : > leaf)  # deeper than PATH_MAX (1024)

expect_excluded=(ro.log app.log src/a.log .DS_Store node_modules sub/out.bin linked.log
  .terraform/providers secretdir/cache.bin apps/api/out.js apps/web/out.js cfg/cache.bin vendor/other locked/y
  deep repolink)
expect_included=(.env .env.local config config/master.key terraform.tfstate prod.tfvars sub src src/ok.txt
  .claude/worktrees keepdir
  .terraform .terraform/terraform.tfstate  # even in a directly ignored directory, keep matches inside stay
  secretdir secretdir/deploy.key
  apps apps/api apps/api/.env apps/web     # apps/api and apps/web may hold apps/*/.env, so they are not excluded whole
  cfg cfg/master.key                       # despite cfg/*, cfg/master.key in keep stays (cache.bin next to it is excluded)
  vendor vendor/lib vendor/lib/tracked     # another repository is not excluded by the parent's .gitignore
  docs docs/notes.md                       # even in directly ignored docs/, notes.md matching keep [!R]*.md stays
  locked locked/inner
  hl hl/.env.shared hl/debug.log)

fails=0
check() {
  local f
  chmod 755 locked/inner  # with mode 000 tmutil isexcluded cannot read it; restore the mode only while checking
  for f in $expect_excluded; do
    [[ -n $(xattr -s -p com.apple.metadata:com_apple_backup_excludeItem $f 2>/dev/null) ]] ||
      { print "NG: $f should be excluded"; ((fails++)) }
  done
  for f in $expect_included; do
    [[ $(tmutil isexcluded $f | awk '{print $1}') == "[Included]" ]] || { print "NG: $f should be included"; ((fails++)) }
  done
  [[ $(stat -f %Lp ro.log) == 444 ]] || { print "NG: ro.log mode changed"; ((fails++)) }
  xattr -p com.apple.metadata:com_apple_backup_excludeItem /etc/hosts >/dev/null 2>&1 &&
    { print "NG: followed the symlink"; ((fails++)) }
  chmod 000 locked/inner
}

print -- "--- -n"
git tmexclude -n | sed "s|$T/r/||"
print -- "--- hook (commit)"
git commit -qm x --allow-empty
for i in {1..25}; do [[ -n $(xattr -s -p com.apple.metadata:com_apple_backup_excludeItem cfg/cache.bin 2>/dev/null) ]] && break; sleep 0.2; done
check
# same value as tmutil writes
mkdir ref && tmutil addexclusion ref >/dev/null
cmp -s <(xattr -px com.apple.metadata:com_apple_backup_excludeItem ref) \
       <(xattr -px com.apple.metadata:com_apple_backup_excludeItem app.log) || { print "NG: value differs from tmutil"; ((fails++)) }
print -- "--- a second run does nothing"
out=$(git tmexclude); [[ -z $out ]] || { print "NG: second run did: $out"; ((fails++)) }
print -- "--- inherited git environment variables have no effect"
out=$(GIT_INDEX_FILE=$T/no-index GIT_LITERAL_PATHSPECS=1 GIT_CONFIG=/dev/null git tmexclude -n 2>/dev/null)
[[ -z $out ]] || { print "NG: inherited git variables changed the plan: $out"; ((fails++)) }
print -- "--- failures are reported as failures"
git tmexclude --all $T/no-such-dir 2>/dev/null && { print "NG: --all on a missing dir succeeded"; ((fails++)) }
mv .git/index .git/index.bak; print garbage > .git/index
git tmexclude -n >/dev/null 2>&1 && { print "NG: a broken index was reported as success"; ((fails++)) }
mv -f .git/index.bak .git/index
print -- "--- --install / --uninstall"
git tmexclude --install -n 2>/dev/null && { print "NG: --install -n was accepted"; ((fails++)) }
git tmexclude --hook -n 2>/dev/null && { print "NG: --hook -n was accepted"; ((fails++)) }
git tmexclude --uninstall >/dev/null && git tmexclude --uninstall >/dev/null || { print "NG: uninstall failed"; ((fails++)) }
git tmexclude --install >/dev/null && git tmexclude --install >/dev/null || { print "NG: install failed"; ((fails++)) }
[[ $(git config --global --get-all hook.tmexclude.event | wc -l) -eq 4 ]] || { print "NG: hook events not registered once each"; ((fails++)) }
cmd=$(git config --global hook.tmexclude.command)
[[ ( $cmd == /* || $cmd == "'/"* ) && $cmd == *"/bin/git-tmexclude"*" --hook || true" ]] ||
  { print "NG: hook command is not an absolute path: $cmd"; ((fails++)) }
PATH=/usr/bin:/bin git commit -qm y --allow-empty || { print "NG: commit failed with a minimal PATH"; ((fails++)) }
wait_marked() { local i; for i in {1..25}; do [[ -n $(xattr -s -p com.apple.metadata:com_apple_backup_excludeItem $1 2>/dev/null) ]] && return 0; sleep 0.2; done; return 1 }
settle() {  # wait for background runs to finish (pgrep: 1 = none left, anything else but 0 = error)
  local i rc
  for i in {1..50}; do
    pgrep -qf -- "-C $T/r"; rc=$?
    (( rc == 1 )) && return 0
    (( rc != 0 )) && { print "NG: pgrep failed ($rc)"; ((fails++)); return 1 }
    sleep 0.2
  done
  print "NG: background runs did not finish"; ((fails++)); return 1
}
print -- "--- hook (checkout, amend: git passes arguments)"
git config --global hook.tmexclude.command "git tmexclude --hook"  # a hand-written form, without || true to swallow them
settle; : > via-checkout.log
git checkout -q -b via-hook
wait_marked via-checkout.log || { print "NG: the post-checkout hook did not mark"; ((fails++)) }
settle; : > via-amend.log
git hook run post-rewrite -- amend </dev/null  # alone: --amend would also run the argument-free post-commit
wait_marked via-amend.log || { print "NG: the post-rewrite hook did not mark"; ((fails++)) }
git config --global hook.tmexclude.command "/no/such/git-tmexclude --hook || true"
git checkout -q -b other 2>/dev/null || { print "NG: a missing hook executable made checkout fail"; ((fails++)) }
PATH=/usr/bin:/bin $HERE/git-tmexclude.py --install 2>/dev/null && { print "NG: install without git-tmexclude on PATH succeeded"; ((fails++)) }

print -- "--- a run after keep changed brings exclusions in line"
settle
excluded() { [[ -n $(xattr -s -p com.apple.metadata:com_apple_backup_excludeItem $1 2>/dev/null) ]] }
: > tracked.bin && git add tracked.bin && tmutil addexclusion tracked.bin  # set by hand on a tracked file
ln tracked.bin tracked-link.log         # an ignored name for that same inode: the run must not take the mark off
tmutil addexclusion config              # by hand, on a directory git lists only because master.key in it is ignored
tmutil addexclusion hl/debug.log        # a hard link to a kept .env: the mark comes off (through .env.shared)
: > new.log                                                               # ignored, not marked yet
git config tmexclude.keep app.log --add
git config tmexclude.keep node_modules/a/x --add
git config tmexclude.keep sub --add
git tmexclude --add-only -q   # what the hook runs: it only adds
excluded app.log || { print "NG: the hook's run took an exclusion off"; ((fails++)) }
excluded new.log || { print "NG: the hook's run did not exclude new.log"; ((fails++)) }
tmutil removeexclusion new.log
out=$(git tmexclude -n | sed "s|$T/r/||" | sort)
# node_modules was excluded whole; now it holds a kept path, so it is included and split (x is all it has)
exp=$(printf '%s\n' 'exclude new.log' 'include app.log' 'include hl/.env.shared' 'include node_modules' 'include sub/out.bin' | sort)
[[ $out == $exp ]] || { print "NG: -n planned:\n$out"; ((fails++)) }
excluded app.log || { print "NG: -n changed something"; ((fails++)) }
git tmexclude -q
for f in app.log sub/out.bin node_modules node_modules/a node_modules/a/x; do
  excluded $f && { print "NG: the run left $f excluded"; ((fails++)) }
done
excluded new.log || { print "NG: the run did not exclude new.log"; ((fails++)) }
excluded tracked.bin || { print "NG: the run removed an exclusion set by hand on a tracked file"; ((fails++)) }
excluded config || { print "NG: the run removed an exclusion set by hand on a directory git does not ignore"; ((fails++)) }
excluded hl/.env.shared && { print "NG: the run left a kept .env excluded through its hard link"; ((fails++)) }
excluded src/a.log || { print "NG: the run removed an exclusion the rules still want"; ((fails++)) }
out=$(git tmexclude); [[ -z $out ]] || { print "NG: second run did: $out"; ((fails++)) }
print -- "--- a directory split by keep, then excluded whole when keep goes"
mkdir bld && : > bld/k && : > bld/out && print bld/ >> .gitignore
git config tmexclude.keep bld/k --add
git tmexclude -q 2>/dev/null
excluded bld/out && ! excluded bld || { print "NG: bld was not split around bld/k"; ((fails++)) }
git config --unset tmexclude.keep '^bld/k$'
out=$(git tmexclude -n 2>/dev/null | sed "s|$T/r/||" | sort)
[[ $out == $'exclude bld\ninclude bld/out' ]] || { print "NG: after keep went, planned:\n$out"; ((fails++)) }
git tmexclude -q 2>/dev/null
excluded bld && ! excluded bld/out || { print "NG: bld/out kept its own exclusion inside excluded bld"; ((fails++)) }
print -- "--- keep on a tree deeper than the path limit"
git config tmexclude.keep deep --add
err=$(git tmexclude -q 2>&1 >/dev/null | grep deep)
[[ -z $err ]] || { print "NG: deep tree: $err"; ((fails++)) }
excluded deep && { print "NG: kept deep stayed excluded"; ((fails++)) }

chmod 755 $T/r/locked/inner; cd / && rm -r $T
(( fails )) && { print "$fails failures"; exit 1 }
print "all ok"
