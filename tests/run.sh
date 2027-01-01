#!/usr/bin/env bash
# Offline checks for AgentOps scripts. No network, no credentials.
set -euo pipefail
cd "$(dirname "$0")/.."
pass=0; failn=0
t() { if "$@" >/dev/null 2>&1; then pass=$((pass+1)); else echo "FAIL: $*"; failn=$((failn+1)); fi; }
nt() { if "$@" >/dev/null 2>&1; then echo "FAIL (expected error): $*"; failn=$((failn+1)); else pass=$((pass+1)); fi; }

scripts="bin/agentops bin/agentops-token bin/agentops-pr bin/agentops-executor bin/agentops-watchdog bootstrap.sh tests/run.sh vps-tools/ownergate/desktop.sh vps-tools/ownergate/start-gui.sh vps-tools/ownergate/keep-browser.sh"
for s in $scripts; do t bash -n "$s"; done
if command -v shellcheck >/dev/null; then
  # shellcheck disable=SC2086
  if shellcheck -S warning $scripts; then pass=$((pass+1)); else echo "FAIL: shellcheck"; failn=$((failn+1)); fi
else echo "skip: shellcheck not installed"; fi

tmp=$(mktemp -d); trap 'rm -rf "$tmp"' EXIT
export AGENTOPS_CONFIG="$tmp/config" HOME="$tmp"
: > "$AGENTOPS_CONFIG"

# token: unknown role fails without network
nt bin/agentops-token nosuchrole SomeOwner
# git-credential: ignores other hosts and non-get actions, prints nothing
t test -z "$(printf 'protocol=https\nhost=example.com\npath=o/r.git\n\n' | bin/agentops-token git-credential builder get)"
t test -z "$(printf 'protocol=https\nhost=github.com\npath=o/r.git\n\n' | bin/agentops-token git-credential builder store)"

# gh wrapper: owner from -R, --repo=, and origin remote
export AGENTOPS_DRY_RUN=1
t test "$(bin/agentops gh builder pr list -R Acme/app)" = "role=builder owner=Acme"
t test "$(bin/agentops gh builder pr list --repo=Acme/app)" = "role=builder owner=Acme"
git init -q "$tmp/clone" && git -C "$tmp/clone" remote add origin https://github.com/Other/repo.git
t test "$(cd "$tmp/clone" && "$OLDPWD/bin/agentops" gh coordinator pr view 1)" = "role=coordinator owner=Other"

# git-setup --dir writes an includeIf, not a global helper
t bin/agentops git-setup builder --dir "$tmp/agent-work"
t git config --global --get "includeIf.gitdir:$tmp/agent-work/.path"
nt git config --global --get credential.https://github.com.helper

# doctor: executor role passes with no credentials, fails with a key present
printf 'AGENTOPS_ROLES="executor"\n' > "$AGENTOPS_CONFIG"; chmod 600 "$AGENTOPS_CONFIG"
unset GH_TOKEN GITHUB_TOKEN
t env GH_CONFIG_DIR="$tmp/gh" bin/agentops doctor
mkdir -p "$tmp/.config/agent-apps" && : > "$tmp/.config/agent-apps/x.pem"
nt env GH_CONFIG_DIR="$tmp/gh" bin/agentops doctor

# executor wait: gate options go before the destination, terminal state is reported
cat > "$tmp/fakessh" <<'SH'
#!/usr/bin/env bash
printf '%s\n' "$*" >> "${0%/*}/fakessh.log"
echo '{"state":"done"}'
SH
chmod +x "$tmp/fakessh"
printf 'AGENTOPS_EXECUTOR_SSH="%s -p 1 user@gate"\n' "$tmp/fakessh" > "$AGENTOPS_CONFIG"
t test "$(bin/agentops-executor wait job-1)" = "job-1 done"
t grep -qx -- '-o BatchMode=yes -o ServerAliveInterval=30 -p 1 user@gate status job-1' "$tmp/fakessh.log"
nt bin/agentops-executor run missing-task
nt bin/agentops-pr

# pr land: stops before merging on failing checks or reviewer findings; merges a clean PR
mkdir -p "$tmp/prbin" "$tmp/fx"
cp bin/agentops-pr "$tmp/prbin/"
printf '#!/usr/bin/env bash\necho fake-token\n' > "$tmp/prbin/agentops-token"
cat > "$tmp/prbin/gh" <<'SH'
#!/usr/bin/env bash
fx="$FX"; q=""; prev=""
for a in "$@"; do [ "$prev" = --jq ] && q="$a"; prev="$a"; done
out() { if [ -n "$q" ]; then jq -r "$q" "$1"; else cat "$1"; fi; }
case "$1 $2" in
  "pr view") out "$fx/view.json" ;;
  "pr checks") out "$fx/prchecks.json" ;;
  "pr merge"|"pr edit"|"pr comment"|"pr update-branch") echo "$*" >> "$fx/actions.log" ;;
  api*) case "$2" in */merge) echo "merge $*" >> "$fx/actions.log"; [ -f "$fx/refuse-merge" ] && exit 1; echo def1234500000000000000000000000000000000 ;; */git/refs/heads/*) echo "delete $2" >> "$fx/actions.log" ;; *check-runs) out "$fx/checks.json" ;; */status) out "$fx/status.json" ;; */statuses) out "$fx/statuses.json" ;; esac ;;
esac
SH
chmod +x "$tmp/prbin/gh" "$tmp/prbin/agentops-token"
land() { PATH="$tmp/prbin:$PATH" FX="$tmp/fx" AGENTOPS_POLL_SECONDS=0 AGENTOPS_MAX_ROUNDS=2 "$tmp/prbin/agentops-pr" land o/r 1 1; }
fixture() { # mergeState checkConclusion statusJSON
  printf '{"state":"OPEN","mergeStateStatus":"%s","headRefOid":"abc","headRefName":"feat/x","isCrossRepository":false,"labels":[]}' "$1" > "$tmp/fx/view.json"
  printf '{"check_runs":[{"name":"test","conclusion":"%s"}]}' "$2" > "$tmp/fx/checks.json"
  printf '{"statuses":%s}' "$3" > "$tmp/fx/status.json"
  echo '[{"bucket":"pass"}]' > "$tmp/fx/prchecks.json"; : > "$tmp/fx/actions.log"; rm -f "$tmp/fx/refuse-merge"
}
# labels: added once review succeeded, or with no ai-review gate and nothing pending; never while review is pending
fixture BLOCKED success '[{"context":"ai-review","state":"pending","description":"Waiting"}]'
land >/dev/null || true; nt grep -q 'add-label' "$tmp/fx/actions.log"
fixture BLOCKED success '[{"context":"ai-review","state":"success","description":"ok"}]'
land >/dev/null || true; t grep -q 'pr edit 1 -R o/r --add-label agent-approved' "$tmp/fx/actions.log"
fixture BLOCKED success '[]'
land >/dev/null || true; t grep -q 'add-label agent-approved' "$tmp/fx/actions.log"
fixture BLOCKED success '[]'; echo '[{"bucket":"pending"}]' > "$tmp/fx/prchecks.json"
land >/dev/null || true; nt grep -q 'add-label' "$tmp/fx/actions.log"
fixture BLOCKED success '[{"context":"ai-review","state":"success","description":"ok"}]'
sed -i 's/"labels":\[\]/"labels":[{"name":"owner-approved"}]/' "$tmp/fx/view.json"
land >/dev/null || true; nt grep -q 'owner-approved' "$tmp/fx/actions.log"
# wait: settles on a red PR instead of timing out
fixture CLEAN failure '[]'; echo '[{"context":"ai-review","state":"failure","description":"Reviewer reported unresolved findings"}]' > "$tmp/fx/statuses.json"
printf '{"headRefOid":"abc"}' > "$tmp/fx/view.json"
t timeout 20 env PATH="$tmp/prbin:$PATH" FX="$tmp/fx" AGENTOPS_POLL_SECONDS=0 "$tmp/prbin/agentops-pr" wait o/r 1
fixture UNSTABLE success '[{"context":"ai-review","state":"failure","description":"Reviewer reported unresolved findings"}]'
t test "$(land; echo "rc=$?")" = "o/r#1 STOP: ai-review findings
rc=5"
nt grep -q '^merge' "$tmp/fx/actions.log"
fixture CLEAN failure '[]'
t test "$(land; echo "rc=$?")" = "o/r#1 STOP: failing checks: test
rc=3"
nt grep -q '^merge' "$tmp/fx/actions.log"
fixture CLEAN success '[{"context":"ai-review","state":"success","description":"ok"}]'
t test "$(land; echo "rc=$?")" = "o/r#1 merged def12345
rc=0"
t grep -q 'merge api repos/o/r/pulls/1/merge -X PUT -f merge_method=squash -f sha=abc' "$tmp/fx/actions.log"
t grep -q 'delete repos/o/r/git/refs/heads/feat/x' "$tmp/fx/actions.log"
# BLOCKED with a clearing label: merge is attempted (bypass); without a label it is not
fixture BLOCKED success '[{"context":"ai-review","state":"success","description":"ok"}]'
sed -i 's/"labels":\[\]/"labels":[{"name":"agent-approved"}]/' "$tmp/fx/view.json"
t test "$(land; echo "rc=$?")" = "o/r#1 merged def12345
rc=0"
fixture BLOCKED success '[{"context":"ai-review","state":"pending","description":"Waiting"}]'
land >/dev/null || true; nt grep -q '^merge' "$tmp/fx/actions.log"
# a refused merge does not report success
fixture CLEAN success '[{"context":"ai-review","state":"success","description":"ok"}]'; : > "$tmp/fx/refuse-merge"
t test "$(land 2>/dev/null; echo "rc=$?")" = "o/r#1 TIMEOUT after 1 min: mergeState=CLEAN status=ai-review=success=ok
rc=6"
nt grep -q '^delete' "$tmp/fx/actions.log"
# cross-repository head: merged without deleting a branch; look-alike labels do not count
fixture CLEAN success '[{"context":"ai-review","state":"success","description":"ok"}]'
sed -i 's/"isCrossRepository":false/"isCrossRepository":true/' "$tmp/fx/view.json"
land >/dev/null || true; t grep -q '^merge' "$tmp/fx/actions.log"; nt grep -q '^delete' "$tmp/fx/actions.log"
fixture BLOCKED success '[{"context":"ai-review","state":"success","description":"ok"}]'
sed -i 's/"labels":\[\]/"labels":[{"name":"pre-agent-approved"}]/' "$tmp/fx/view.json"
land >/dev/null || true; nt grep -q '^merge' "$tmp/fx/actions.log"

# content boundary (the leak rules name documentation ranges and published constants): no IPv4 addresses or private key material in tracked files
nt git grep -nE '([0-9]{1,3}\.){3}[0-9]{1,3}' -- ':!tests/run.sh' ':!.github/' ':!guards/leak_rules.py' ':!tests/test_leak_guard.py'
nt git grep -n 'PRIVATE KEY-----' -- ':!tests/run.sh'

# coordinator evaluator and task tools (Python, stdlib only)
if command -v python3 >/dev/null; then
  if out=$(python3 -m unittest discover -s tests -p 'test_*.py' 2>&1); then pass=$((pass+1)); else echo "$out" | tail -30; echo "FAIL: python tests"; failn=$((failn+1)); fi
  if out=$(python3 -m unittest discover -s watchdog/tests -p 'test_*.py' 2>&1); then pass=$((pass+1)); else echo "$out" | tail -30; echo "FAIL: watchdog tests"; failn=$((failn+1)); fi
else echo "skip: python3 not installed"; fi

# webhook router (Cloudflare Worker) unit tests
if command -v node >/dev/null; then
  if out=$(node --test router/test/*.test.mjs 2>&1); then pass=$((pass+1)); else echo "$out" | tail -30; echo "FAIL: router tests"; failn=$((failn+1)); fi
else echo "skip: node not installed"; fi

echo "tests: $pass passed, $failn failed"
[ "$failn" = 0 ]
