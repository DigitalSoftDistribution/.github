#!/usr/bin/env python3
"""ci-scope: say which job groups of a repository's CI a change can leave out (G-218 W17, affected-only CI).

Called by the composite action next to this file, from any workflow job. Standard library only (a coolify-ci runner has
python3, git, gh and jq, no PyYAML). It NEVER fails the step: whatever goes wrong, every group runs.

THE MAP, `.github/ci-paths.yml` in the calling repository (override with the action input `map`). A small YAML subset:
top-level keys, `- item` lists, `[a, b]` inline lists, # comments, 'quoted' or "quoted" strings; nothing else.

    version: 1                 # required, only 1 exists
    merge_group: all           # all (default) | scoped: a merge-queue entry runs every group, or is judged like a pull request
    push: all                  # all (default) | scoped: a push to the default branch runs every group, or is judged before...after
    unmapped: all              # all (default) | none: a changed path that no group, `ignore` or `always` glob names runs every
                               #   group (all, the safe answer) or hits nothing (none, for a repo that lists everything it cares about)
    max_files: 300             # more changed files than this (and never 300 or more, the API's limit): every group runs
    always:                    # a change to ANY of these runs EVERY group (workflows, lockfile, shared config ...)
      - .github/workflows/**   # the map itself is always in this list, written or not
    ignore:                    # a change made only of these hits no group (prose, docs); always_groups still run
      - docs/**
      - '**/*.md'
    always_groups: [lint]      # groups that run on every scoped run (the cheap checks); they must be declared below
    groups:                    # group name (a-z 0-9 _ -) -> globs. A group runs when a changed path matches one of its globs.
      app:                     # A path can match several groups. Groups are what the repo's jobs ask for:
        - app/**               #   if: ${{ !contains(needs.scope.outputs.skip, ' app ') }}
        - lib/**

GLOBS match the whole repo-relative path. `*` stays inside one directory, `**` crosses directories, `**/` is zero or more
directories, `?` is one character, `dir/**` and `dir/` are the whole tree, everything else is literal. No negation, no classes.

OUTPUTS ($GITHUB_OUTPUT, one line each): skip (groups that may be left out, space-padded: " e2e docs "), run (the groups that
run, padded), all (true when no group may be left out), groups (JSON {"name": true|false}), reason, files (count, or empty),
twin (true when this push to the default branch is a commit a merge-queue run of CI_SCOPE_TWIN_WORKFLOW already passed).
Padded lists make `contains(skip, ' e2e ')` exact. An empty `skip` means "run everything": a caller that tests
`!contains(needs.scope.outputs.skip, ' g ')` therefore runs the group when this step failed, was skipped or the job never ran.

WHAT IS READ: pull_request -> gh api compare base...head of the event (the pull request's own change; no checkout needed; a
rename counts both names; pulls/N/files when the event carries no shas) and its `ci:full` label (live when the token may read
pull requests, else the payload's); merge_group and push -> gh api compare (three dots against the base branch for a group,
before...after for a push). The map comes from the workspace when it is checked out, else from the API at
the event's head sha. The token needs contents: read (the default); pull-requests: read adds the live label read, actions:
read the twin lookup. A read that is refused only costs the saving: every group runs.
"""
import json
import os
import re
import subprocess
import sys

GROUP_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
KNOWN_KEYS = {"version", "merge_group", "push", "unmapped", "max_files", "always", "ignore", "always_groups", "groups"}
API_FILE_CAP = 300  # the pull-request and compare endpoints list at most 300 files
ZERO_SHA = "0" * 40


class MapError(Exception):
    pass


# ---------------------------------------------------------------------------------------------------------------------
# globs
# ---------------------------------------------------------------------------------------------------------------------
_RX = {}


def _compile(pat):
    if pat.endswith("/"):
        pat = pat + "**"
    out = []
    i = 0
    while i < len(pat):
        c = pat[i]
        if c == "*":
            if pat[i:i + 3] == "**/":
                out.append("(?:.*/)?")
                i += 3
            elif pat[i:i + 2] == "**":
                out.append(".*")
                i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif c == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(c))
            i += 1
    return re.compile("^" + "".join(out) + "$", re.DOTALL)


def glob_match(pattern, path):
    rx = _RX.get(pattern)
    if rx is None:
        rx = _RX[pattern] = _compile(pattern)
    return rx.match(path) is not None


# ---------------------------------------------------------------------------------------------------------------------
# the map: a YAML subset, read without PyYAML
# ---------------------------------------------------------------------------------------------------------------------
def _strip_comment(s):
    out, q = [], None
    for i, ch in enumerate(s):
        if q:
            out.append(ch)
            if ch == q:
                q = None
        elif ch in "'\"":
            q = ch
            out.append(ch)
        elif ch == "#" and (i == 0 or s[i - 1] in " \t"):
            break
        else:
            out.append(ch)
    return "".join(out).rstrip()


def _scalar(s, n):
    s = s.strip()
    if s[:1] in ("'", '"'):
        if len(s) < 2 or s[-1] != s[0]:
            raise MapError("line %d: unterminated quote in %r" % (n, s))
        return s[1:-1]
    if re.fullmatch(r"-?\d+", s):
        return int(s)
    if s == "":
        raise MapError("line %d: empty value" % n)
    return s


def _inline(val, n):
    val = val.strip()
    if not val.startswith("["):
        return _scalar(val, n)
    if not val.endswith("]"):
        raise MapError("line %d: unterminated inline list" % n)
    body, items, cur, q = val[1:-1], [], [], None
    for ch in body:
        if q:
            cur.append(ch)
            if ch == q:
                q = None
        elif ch in "'\"":
            q = ch
            cur.append(ch)
        elif ch == ",":
            items.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    if q:
        raise MapError("line %d: unterminated quote in inline list" % n)
    items.append("".join(cur))
    items = [x for x in (i.strip() for i in items) if x != ""]
    return [_scalar(x, n) for x in items]


def _list_block(rows):
    ind0 = rows[0][1]
    out = []
    for n, ind, t in rows:
        if ind != ind0 or not (t.startswith("- ") or t == "-"):
            raise MapError("line %d: expected a '- item' list line here" % n)
        out.append(_scalar(t[1:].strip() if t != "-" else "", n))
    return out


def _dict_block(rows):
    ind0 = rows[0][1]
    out, i = {}, 0
    while i < len(rows):
        n, ind, t = rows[i]
        if ind != ind0:
            raise MapError("line %d: indentation does not match its siblings" % n)
        m = re.fullmatch(r"([^\s:'\"\[\]#][^:]*?):(?:\s+(.*))?", t)
        if not m:
            raise MapError("line %d: expected 'name:' here, got %r" % (n, t))
        name, val = m.group(1), m.group(2)
        if name in out:
            raise MapError("line %d: %r is declared twice" % (n, name))
        i += 1
        if val is not None and val.strip() != "":
            out[name] = _inline(val, n)
            continue
        sub = []
        while i < len(rows) and rows[i][1] > ind0:
            sub.append(rows[i])
            i += 1
        if not sub:
            raise MapError("line %d: %r has no globs" % (n, name))
        out[name] = _list_block(sub)
    return out


def parse_map(text):
    rows = []
    for n, raw in enumerate(text.splitlines(), 1):
        lead = raw[: len(raw) - len(raw.lstrip(" \t"))]
        if "\t" in lead:
            raise MapError("line %d: a tab in the indentation" % n)
        line = _strip_comment(raw)
        if line.strip() == "":
            continue
        rows.append((n, len(line) - len(line.lstrip(" ")), line.strip()))
    top, i = {}, 0
    while i < len(rows):
        n, ind, t = rows[i]
        if ind != 0:
            raise MapError("line %d: unexpected indentation" % n)
        m = re.fullmatch(r"([A-Za-z_][A-Za-z0-9_]*):(?:\s+(.*))?", t)
        if not m:
            raise MapError("line %d: expected 'key: value', got %r" % (n, t))
        key, val = m.group(1), m.group(2)
        if key in top:
            raise MapError("line %d: %r is declared twice" % (n, key))
        i += 1
        if val is not None and val.strip() != "":
            top[key] = _inline(val, n)
            continue
        block = []
        while i < len(rows) and rows[i][1] > 0:
            block.append(rows[i])
            i += 1
        if not block:
            raise MapError("line %d: %r has no value" % (n, key))
        first = block[0][2]
        top[key] = _list_block(block) if (first.startswith("- ") or first == "-") else _dict_block(block)
    return _validate(top)


def _globs(name, v):
    if not isinstance(v, list) or not v:
        raise MapError("%s must be a non-empty list of globs" % name)
    for g in v:
        if not isinstance(g, str) or g == "":
            raise MapError("%s: a glob must be a non-empty string, got %r" % (name, g))
        if g.startswith("!") or g.startswith("/") or ".." in g.split("/"):
            raise MapError("%s: %r is not allowed (no negation, no leading slash, no ..)" % (name, g))
    return v


def _validate(top):
    for k in top:
        if k not in KNOWN_KEYS:
            raise MapError("unknown key %r (known: %s)" % (k, ", ".join(sorted(KNOWN_KEYS))))
    if top.get("version") != 1:
        raise MapError("version must be 1")
    groups = top.get("groups")
    if not isinstance(groups, dict) or not groups:
        raise MapError("groups: needs at least one group")
    for name, g in groups.items():
        if not GROUP_NAME.match(name):
            raise MapError("group name %r must match %s" % (name, GROUP_NAME.pattern))
        _globs("group " + name, g)
    cfg = {"groups": groups}
    for k, allowed, default in (("merge_group", ("all", "scoped"), "all"), ("push", ("all", "scoped"), "all"), ("unmapped", ("all", "none"), "all")):
        v = top.get(k, default)
        if v not in allowed:
            raise MapError("%s must be one of %s, got %r" % (k, "/".join(allowed), v))
        cfg[k] = v
    mf = top.get("max_files", API_FILE_CAP)
    if not isinstance(mf, int) or isinstance(mf, bool) or not 1 <= mf <= API_FILE_CAP:
        raise MapError("max_files must be a number from 1 to %d" % API_FILE_CAP)
    cfg["max_files"] = mf
    for k in ("always", "ignore"):
        v = top.get(k, [])
        cfg[k] = _globs(k, v) if v != [] else []
    ag = top.get("always_groups", [])
    if not isinstance(ag, list) or any(not isinstance(x, str) for x in ag):
        raise MapError("always_groups must be a list of group names")
    for x in ag:
        if x not in groups:
            raise MapError("always_groups names %r, which is not a declared group" % x)
    cfg["always_groups"] = ag
    return cfg


# ---------------------------------------------------------------------------------------------------------------------
# the decision
# ---------------------------------------------------------------------------------------------------------------------
def decide(cfg, paths, map_path):
    """paths: every changed path (a rename's old path too). Returns (run_groups or None for all, reason)."""
    always = list(cfg["always"]) + [map_path]
    for p in paths:
        for g in always:
            if glob_match(g, p):
                return None, "%s is in always" % p
    hits, unmapped = {}, []
    for p in paths:
        matched = False
        for name, globs in cfg["groups"].items():
            if any(glob_match(g, p) for g in globs):
                hits.setdefault(name, p)
                matched = True
        if matched:
            continue
        if any(glob_match(g, p) for g in cfg["ignore"]):
            continue
        unmapped.append(p)
    if unmapped and cfg["unmapped"] == "all":
        return None, "%d path(s) no group names, for example %s" % (len(unmapped), unmapped[0])
    run = [g for g in cfg["groups"] if g in hits or g in cfg["always_groups"]]
    why = ", ".join("%s (%s)" % (g, hits[g]) for g in cfg["groups"] if g in hits) or "only ignored paths (prose, docs)"
    return run, "%d changed path(s): %s" % (len(paths), why)


# ---------------------------------------------------------------------------------------------------------------------
# GitHub reads and the step's outputs
# ---------------------------------------------------------------------------------------------------------------------
class ReadFailed(Exception):
    pass


def gh_api(path, raw=False):
    cmd = ["gh", "api"] + (["-H", "Accept: application/vnd.github.raw"] if raw else []) + [path]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        raise ReadFailed("gh api %s: %s" % (path.split("?")[0], e))
    if p.returncode != 0:
        tail = (p.stderr or "").strip().splitlines()
        raise ReadFailed("gh api %s failed (%s)" % (path.split("?")[0], tail[-1] if tail else "no message"))
    return p.stdout if raw else json.loads(p.stdout or "null")


def list_files(path_base, key=None):
    """All changed files behind a paged endpoint; returns the entries (at most API_FILE_CAP)."""
    out = []
    for page in range(1, API_FILE_CAP // 100 + 1):
        data = gh_api("%s%sper_page=100&page=%d" % (path_base, "&" if "?" in path_base else "?", page))
        chunk = data[key] if key else data
        if not isinstance(chunk, list):
            raise ReadFailed("unexpected answer from %s" % path_base)
        out.extend(chunk)
        if len(chunk) < 100:
            break
    return out


def clean(v):
    return re.sub(r"[\r\n\x00-\x1f]+", " ", str(v)).strip()[:400]


class Out:
    def __init__(self):
        self.v = {"skip": "", "run": "", "all": "true", "groups": "{}", "reason": "", "files": "", "twin": "false"}

    def set_all(self, reason, cfg=None, files=""):
        names = list(cfg["groups"]) if cfg else []
        self.v.update(skip="", run=(" " + " ".join(names) + " ") if names else "", all="true",
                      groups=json.dumps({n: True for n in names}), reason=clean(reason), files=str(files))

    def set_scoped(self, cfg, run, reason, files):
        names = list(cfg["groups"])
        skip = [n for n in names if n not in run]
        self.v.update(skip=(" " + " ".join(skip) + " ") if skip else "", run=(" " + " ".join(run) + " ") if run else "",
                      all="false" if skip else "true", groups=json.dumps({n: n in run for n in names}),
                      reason=clean(reason), files=str(files))

    def write(self):
        path = os.environ.get("GITHUB_OUTPUT")
        # skip, run and groups are built from validated group names and keep their padding; the rest is free text
        lines = ["%s=%s" % (k, v if k in ("skip", "run", "groups") else clean(v)) for k, v in self.v.items()]
        if path:
            with open(path, "a") as f:
                f.write("\n".join(lines) + "\n")
        else:
            print("\n".join(lines))
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            try:
                with open(summary, "a") as f:
                    f.write("### ci-scope\n\n- decision: %s\n- skip: `%s`\n- run: `%s`\n- twin: `%s`\n\n" % (
                        self.v["reason"], self.v["skip"].strip() or "(nothing)", self.v["run"].strip() or "(everything)", self.v["twin"]))
            except OSError:
                pass


def warn(msg):
    print("::warning title=ci-scope::%s" % clean(msg))


def load_map(map_path, repo, sha, need_api):
    ws = os.environ.get("GITHUB_WORKSPACE", "")
    local = os.path.join(ws, map_path) if ws else ""
    if local and os.path.isfile(local):
        return open(local, encoding="utf-8").read()
    if not need_api:
        return None
    try:
        return gh_api("repos/%s/contents/%s?ref=%s" % (repo, map_path, sha), raw=True)
    except ReadFailed:
        return None


def twin_lookup(repo, workflow, sha):
    if not re.fullmatch(r"[A-Za-z0-9._-]+\.ya?ml", workflow or ""):
        return False
    try:
        d = gh_api("repos/%s/actions/workflows/%s/runs?head_sha=%s&event=merge_group&status=success&per_page=1" % (repo, workflow, sha))
        n = d.get("total_count") if isinstance(d, dict) else None
        return isinstance(n, int) and n > 0
    except ReadFailed as e:
        warn("twin lookup failed, the full suite runs: %s" % e)
        return False


def run():
    out = Out()
    ev = os.environ.get("GITHUB_EVENT_NAME", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    map_path = os.environ.get("CI_SCOPE_MAP") or ".github/ci-paths.yml"
    full_label = os.environ.get("CI_SCOPE_FULL_LABEL") or "ci:full"
    twin_wf = os.environ.get("CI_SCOPE_TWIN_WORKFLOW", "")
    try:
        payload = json.load(open(os.environ["GITHUB_EVENT_PATH"]))
    except (KeyError, OSError, ValueError) as e:
        out.set_all("the event payload is unreadable (%s): every group runs" % e)
        return out
    default_branch = (payload.get("repository") or {}).get("default_branch") or "main"

    # the merge-queue twin: a push to the default branch whose exact commit a merge_group run already passed
    if ev == "push" and twin_wf and payload.get("ref") == "refs/heads/" + default_branch:
        out.v["twin"] = "true" if twin_lookup(repo, twin_wf, payload.get("after") or os.environ.get("GITHUB_SHA", "")) else "false"

    base = head = None  # what to list
    sha = os.environ.get("GITHUB_SHA", "")
    pr = None
    if ev in ("pull_request", "pull_request_target"):
        pr = payload.get("pull_request") or {}
        if not isinstance(pr.get("number"), int):
            out.set_all("the event names no pull request number: every group runs")
            return out
        sha = (pr.get("head") or {}).get("sha") or sha
    elif ev == "merge_group":
        mg = payload.get("merge_group") or {}
        sha = mg.get("head_sha") or sha
        ref = mg.get("base_ref") or ""
        if not re.fullmatch(r"refs/heads/[A-Za-z0-9._][A-Za-z0-9._/-]*", ref):
            base = None
        else:
            base = ref[len("refs/heads/"):]
        head = mg.get("head_sha")
    elif ev == "push":
        sha = payload.get("after") or sha
        base, head = payload.get("before"), payload.get("after")

    # the map (needs the API only for the events that are judged by their files)
    judged = ev in ("pull_request", "pull_request_target", "merge_group", "push")
    text = load_map(map_path, repo, sha, need_api=judged)
    if text is None:
        out.set_all("no map (%s not found): every group runs" % map_path)
        return out
    try:
        cfg = parse_map(text)
    except MapError as e:
        warn("%s is not a valid map, every group runs: %s" % (map_path, e))
        out.set_all("the map %s is invalid (%s): every group runs" % (map_path, e))
        return out

    if not judged:
        out.set_all("a %s run is never scoped: every group runs" % (ev or "unknown"), cfg)
        return out
    if ev == "merge_group" and cfg["merge_group"] == "all":
        out.set_all("merge_group: every group runs (the queue judges the whole change)", cfg)
        return out
    if ev == "push" and (cfg["push"] == "all" or payload.get("ref") != "refs/heads/" + default_branch):
        out.set_all("push: every group runs", cfg)
        return out

    try:
        if pr is not None:
            number = pr["number"]
            labels = [l.get("name") for l in (pr.get("labels") or []) if isinstance(l, dict)]
            try:
                live = gh_api("repos/%s/pulls/%d" % (repo, number))
                labels = [l.get("name") for l in (live.get("labels") or [])]
            except ReadFailed as e:
                warn("could not read the labels live, using the event's: %s" % e)
            if full_label in labels:
                out.set_all("label %s: every group runs" % full_label, cfg)
                return out
            # compare needs only contents: read (a job's default token has it; pulls/N/files wants pull-requests: read too),
            # and base...head with three dots is the pull request's own change, the same list the files endpoint gives
            b, h = (pr.get("base") or {}).get("sha") or "", (pr.get("head") or {}).get("sha") or ""
            if re.fullmatch(r"[0-9a-f]{40}", b) and re.fullmatch(r"[0-9a-f]{40}", h):
                entries = list_files("repos/%s/compare/%s...%s" % (repo, b, h), key="files")
            else:
                entries = list_files("repos/%s/pulls/%d/files" % (repo, number))
        else:
            if not base or not head or head == ZERO_SHA or base == ZERO_SHA:
                out.set_all("%s: no usable base to compare with: every group runs" % ev, cfg)
                return out
            entries = list_files("repos/%s/compare/%s...%s" % (repo, base, head), key="files")
    except (ReadFailed, ValueError) as e:
        warn("could not list the changed files, every group runs: %s" % e)
        out.set_all("the changed files could not be read (%s): every group runs" % e, cfg)
        return out

    n = len(entries)
    if n == 0:
        out.set_all("the file list is empty: every group runs", cfg, files=0)
        return out
    if n >= API_FILE_CAP or n > cfg["max_files"]:
        out.set_all("%d changed files (the list is not trusted at 300 or above max_files %d): every group runs" % (n, cfg["max_files"]), cfg, files=n)
        return out
    paths = []
    for e in entries:
        for k in ("filename", "previous_filename"):
            if isinstance(e, dict) and e.get(k):
                paths.append(e[k])
    run_groups, why = decide(cfg, paths, map_path)
    if run_groups is None:
        out.set_all(why + ": every group runs", cfg, files=n)
    else:
        out.set_scoped(cfg, run_groups, why, n)
    return out


def main():
    try:
        out = run()
    except Exception as e:  # fail open: a bug in this script must never turn a pull request red or skip a check
        out = Out()
        out.set_all("ci-scope failed (%s: %s): every group runs" % (type(e).__name__, e))
        warn(out.v["reason"])
    out.write()
    print("ci-scope: skip=%r all=%s twin=%s -- %s" % (out.v["skip"], out.v["all"], out.v["twin"], out.v["reason"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
