#!/usr/bin/env python3
"""Offline checks for actions/ci-scope/scope.py (G-218 W17, affected-only CI).
usage: bash tests/ci-scope.test.sh      (needs python3; no PyYAML, no network, no token, no runner)

scope.py reads a per-repo map (.github/ci-paths.yml), lists what a pull request / merge group changes through `gh api`, and
says which job groups may be skipped. Here `gh` is a shim that answers from a fixture, so every case runs offline. Checked:
  1. glob semantics (*, **, ?, dir/**, **/x), 2. the map reader (comments, quotes, inline lists, every refusal),
  3. scoping on pull_request (docs-only, one group, several groups, always paths, the map itself, unmapped paths, ignore,
     renames count their old path, ci:full label, 300-file cap, empty list),
  4. events (merge_group all by default and scoped on request, push all, schedule and dispatch all),
  5. fail-open: no map, a broken map, a failing API, a crashing script -> every group runs and the step exits 0,
  6. the merge-queue twin lookup on a push to the default branch,
  7. output format: `skip` and `run` are space-padded so `contains(skip, ' e2e ')` cannot hit a longer name."""
import json
import os
import re
import stat
import subprocess
import sys
import tempfile

sys.dont_write_bytecode = True  # importing scope.py must not leave a __pycache__ in the repository
HERE = os.path.dirname(os.path.abspath(__file__))
SCRIPT = os.environ.get("CI_SCOPE_SCRIPT") or os.path.join(HERE, "..", "actions", "ci-scope", "scope.py")
sys.path.insert(0, os.path.dirname(SCRIPT))

FAILED = []
PASSED = []


def check(name, cond, detail=""):
    (PASSED if cond else FAILED).append(name)
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  -> " + str(detail)))


GH_SHIM = """#!/usr/bin/env python3
import json, os, sys
fx = json.load(open(os.environ["GH_FIXTURE"]))
args = sys.argv[1:]
if args[:1] != ["api"]:
    sys.stderr.write("shim: only gh api\\n"); sys.exit(2)
rest, skip = [], False
for a in args[1:]:
    if skip:
        skip = False
    elif a == "-H":
        skip = True
    else:
        rest.append(a)
path = rest[0]
with open(os.environ["GH_LOG"], "a") as f:
    f.write(path + "\\n")
v = fx["paths"].get(path)
if v is None or v == "FAIL":
    sys.stderr.write("gh: HTTP 404 / 500 for " + path + "\\n"); sys.exit(1)
sys.stdout.write(v if isinstance(v, str) else json.dumps(v))
"""

MAP = """\
# a comment
version: 1
merge_group: all
unmapped: all
max_files: 300
always:
  - .github/workflows/**
  - pnpm-lock.yaml
ignore:
  - docs/**
  - '**/*.md'
  - openspec/**
always_groups: [lint]
groups:
  lint:
    - '**/*.ts'
    - '**/*.tsx'
  app:
    - app/**
    - lib/**
  admin:
    - apps/admin/**
    - packages/admin-*/**
  e2e:
    - tests/e2e/**
    - app/**
"""


def files(*names):
    out = []
    for n in names:
        if isinstance(n, tuple):
            out.append({"filename": n[0], "status": "renamed", "previous_filename": n[1]})
        else:
            out.append({"filename": n, "status": "modified"})
    return out


def run_case(event, payload, api, map_text=MAP, workspace_map=True, extra_env=None, script=SCRIPT):
    """returns (rc, outputs dict, stdout+stderr, gh calls)"""
    with tempfile.TemporaryDirectory() as d:
        ws = os.path.join(d, "ws")
        os.makedirs(os.path.join(ws, ".github"))
        if workspace_map and map_text is not None:
            open(os.path.join(ws, ".github", "ci-paths.yml"), "w").write(map_text)
        shim_dir = os.path.join(d, "bin")
        os.makedirs(shim_dir)
        shim = os.path.join(shim_dir, "gh")
        open(shim, "w").write(GH_SHIM)
        os.chmod(shim, os.stat(shim).st_mode | stat.S_IEXEC)
        fx = os.path.join(d, "fx.json")
        json.dump({"paths": api}, open(fx, "w"))
        ev = os.path.join(d, "event.json")
        json.dump(payload, open(ev, "w"))
        out = os.path.join(d, "out")
        open(out, "w").close()
        log = os.path.join(d, "calls")
        open(log, "w").close()
        env = {
            "PATH": shim_dir + os.pathsep + os.environ["PATH"],
            "GH_FIXTURE": fx, "GH_LOG": log, "GH_TOKEN": "x",
            "GITHUB_EVENT_NAME": event, "GITHUB_EVENT_PATH": ev, "GITHUB_OUTPUT": out,
            "GITHUB_REPOSITORY": "o/r", "GITHUB_WORKSPACE": ws, "GITHUB_SHA": "f" * 40,
            "GITHUB_STEP_SUMMARY": os.path.join(d, "summary"),
            "CI_SCOPE_MAP": ".github/ci-paths.yml",
        }
        env.update(extra_env or {})
        p = subprocess.run([sys.executable, "-I", script], env=env, capture_output=True, text=True, timeout=60)
        outputs = {}
        for line in open(out).read().splitlines():
            if "=" in line:
                k, v = line.split("=", 1)
                outputs[k] = v
        return p.returncode, outputs, p.stdout + p.stderr, open(log).read().split()


PR = {"pull_request": {"number": 7, "draft": False, "head": {"sha": "a" * 40}, "base": {"sha": "9" * 40}, "labels": []},
      "repository": {"default_branch": "main"}}
CMP = "repos/o/r/compare/%s...%s" % ("9" * 40, "a" * 40)


def pr_api(*names, label=False, pages=None):
    lst = files(*names)
    api = {
        CMP + "?per_page=100&page=1": {"files": lst[:100]},
        "repos/o/r/pulls/7": {"labels": [{"name": "ci:full"}] if label else []},
    }
    if pages:
        for i, chunk in enumerate(pages, 1):
            api[CMP + "?per_page=100&page=%d" % i] = {"files": chunk}
    return api


def pr(*names, **kw):
    return run_case("pull_request", PR, pr_api(*names, **kw))


def skipped(outputs):
    return outputs.get("skip", "NONE").split()


def ran(outputs):
    return outputs.get("run", "NONE").split()


def main():
    # 1 glob semantics ------------------------------------------------------------------------------------------------
    try:
        import scope
    except Exception as e:  # red phase: the script does not exist yet
        check("scope.py imports", False, e)
        return finish()
    g = scope.glob_match
    check("glob: * stays inside one directory", g("app/*.ts", "app/a.ts") and not g("app/*.ts", "app/x/a.ts"))
    check("glob: dir/** takes every depth", g("app/**", "app/a.ts") and g("app/**", "app/x/y/z.ts") and not g("app/**", "apps/a.ts"))
    check("glob: **/x.md takes the root and any depth", g("**/*.md", "a.md") and g("**/*.md", "docs/a/b.md") and not g("**/*.md", "a.mdx"))
    check("glob: ? is one non-slash char", g("a?c", "abc") and not g("a?c", "a/c") and not g("a?c", "ac"))
    check("glob: a trailing slash is the whole directory", g("docs/", "docs/a/b.md") and not g("docs/", "docs"))
    check("glob: dots and brackets are literal", g("a.b", "a.b") and not g("a.b", "axb") and g("[x]", "[x]"))
    check("glob: no leading-slash tolerance, the path is repo relative", not g("/app/**", "app/a.ts"))
    check("glob: package glob in the middle", g("packages/admin-*/**", "packages/admin-ui/src/a.ts") and not g("packages/admin-*/**", "packages/core/a.ts"))

    # 2 the map reader ------------------------------------------------------------------------------------------------
    cfg = scope.parse_map(MAP)
    check("map: groups, always, ignore, always_groups read", sorted(cfg["groups"]) == ["admin", "app", "e2e", "lint"] and cfg["always_groups"] == ["lint"]
          and "docs/**" in cfg["ignore"] and cfg["max_files"] == 300, cfg)
    check("map: quotes and comments", scope.parse_map("version: 1\nalways:\n  - 'a # b' # c\n  - \"d\"\ngroups:\n  x:\n    - y\n")["always"] == ["a # b", "d"])
    for name, bad in [
        ("an unknown key", "version: 1\nbogus: 1\ngroups:\n  a:\n    - x\n"),
        ("version 2", "version: 2\ngroups:\n  a:\n    - x\n"),
        ("no groups", "version: 1\n"),
        ("a tab", "version: 1\ngroups:\n\ta:\n\t\t- x\n"),
        ("an empty group", "version: 1\ngroups:\n  a: []\n"),
        ("a bad group name", "version: 1\ngroups:\n  A b:\n    - x\n"),
        ("an always_groups name that is no group", "version: 1\nalways_groups: [nope]\ngroups:\n  a:\n    - x\n"),
        ("merge_group: maybe", "version: 1\nmerge_group: maybe\ngroups:\n  a:\n    - x\n"),
        ("a negated glob", "version: 1\ngroups:\n  a:\n    - '!x'\n"),
        ("a list under a scalar", "version: 1\nmax_files: 3\n  - x\ngroups:\n  a:\n    - x\n"),
    ]:
        try:
            scope.parse_map(bad)
            check("map refused: " + name, False, "accepted")
        except scope.MapError:
            check("map refused: " + name, True)

    # 3 pull_request scoping ------------------------------------------------------------------------------------------
    rc, o, log, calls = pr("docs/a.md", "openspec/changes/x/proposal.md")
    check("docs + openspec only: only always_groups run", rc == 0 and ran(o) == ["lint"] and sorted(skipped(o)) == ["admin", "app", "e2e"] and o["all"] == "false", (rc, o, log))
    rc, o, log, calls = pr("lib/a.ts")
    check("one code group (lib/): app and lint run, admin and e2e skip", sorted(ran(o)) == ["app", "lint"] and sorted(skipped(o)) == ["admin", "e2e"], (o, log))
    rc, o, log, calls = pr("app/page.tsx")
    check("a path two groups name (app/**): both run", sorted(ran(o)) == ["app", "e2e", "lint"] and skipped(o) == ["admin"], (o, log))
    rc, o, log, calls = pr("apps/admin/x.tsx")
    check("admin only: app and e2e skipped, admin and lint run", sorted(ran(o)) == ["admin", "lint"] and sorted(skipped(o)) == ["app", "e2e"], (o, log))
    rc, o, log, calls = pr("apps/admin/x.tsx", "lib/y.ts")
    check("two groups: union", sorted(ran(o)) == ["admin", "app", "lint"] and skipped(o) == ["e2e"], (o, log))
    rc, o, log, calls = pr("apps/admin/x.tsx", "app/y.ts")
    check("two groups that together hit all: nothing skipped, all=true", sorted(ran(o)) == ["admin", "app", "e2e", "lint"] and skipped(o) == [] and o["all"] == "true", (o, log))
    rc, o, log, calls = pr(".github/workflows/ci.yml")
    check("always path: every group runs", o["all"] == "true" and skipped(o) == [], (o, log))
    rc, o, log, calls = run_case("pull_request", PR, pr_api(".github/ci-paths.yml"), map_text=MAP.replace("unmapped: all", "unmapped: none"))
    check("the map itself always runs every group (even when the map does not list it)", o["all"] == "true" and skipped(o) == [], (o, log))
    rc, o, log, calls = pr("docs/a.md", "weird/unknown.bin")
    check("unmapped path: fail safe, every group runs", o["all"] == "true" and skipped(o) == [] and "unknown.bin" in o["reason"], (o, log))
    rc, o, log, calls = run_case("pull_request", PR, pr_api("docs/a.md", "weird/unknown.bin"), map_text=MAP.replace("unmapped: all", "unmapped: none"))
    check("unmapped: none lets such a path hit nothing", o["all"] == "false" and ran(o) == ["lint"], (o, log))
    rc, o, log, calls = pr(("docs/moved.md", "app/old.ts"))
    check("a rename counts its OLD path: app/old.ts -> docs/moved.md runs app", "app" in ran(o), (o, log))
    rc, o, log, calls = pr("docs/a.md", label=True)
    check("label ci:full (read live): every group runs", o["all"] == "true" and "ci:full" in o["reason"], (o, log))
    rc, o, log, calls = run_case("pull_request", dict(PR, pull_request=dict(PR["pull_request"], labels=[{"name": "ci:full"}])), {**pr_api("docs/a.md"), "repos/o/r/pulls/7": "FAIL"})
    check("label ci:full from the payload when the live read fails", o["all"] == "true", (o, log))
    page = [{"filename": "docs/f%d.md" % i, "status": "modified"} for i in range(100)]
    rc, o, log, calls = run_case("pull_request", PR, pr_api(pages=[page, page, page]))
    check("300 changed files: the list is not trusted, every group runs", o["all"] == "true" and "300" in o["reason"], (o, log))
    rc, o, log, calls = run_case("pull_request", PR, pr_api(pages=[page, page[:40]]))
    check("140 doc files over two pages are read in full and skipped", o["all"] == "false" and ran(o) == ["lint"], (o, log))
    rc, o, log, calls = pr()
    check("an empty file list: every group runs", o["all"] == "true", (o, log))
    rc, o, log, calls = run_case("pull_request", PR, {CMP + "?per_page=100&page=1": "FAIL", "repos/o/r/pulls/7": {"labels": []}})
    check("the API fails: every group runs and the step still exits 0", rc == 0 and o["all"] == "true" and skipped(o) == [], (rc, o, log))
    rc, o, log, calls = pr("lib/a.ts")
    check("a pull request is judged by compare base...head of the event (contents: read is enough)", any(c.startswith(CMP) for c in calls) and not any("/files" in c for c in calls), calls)
    nosha = {"pull_request": {"number": 7, "head": {}, "base": {}, "labels": []}, "repository": {"default_branch": "main"}}
    rc, o, log, calls = run_case("pull_request", nosha, {"repos/o/r/pulls/7/files?per_page=100&page=1": files("docs/a.md"), "repos/o/r/pulls/7": {"labels": []}})
    check("an event without shas falls back to pulls/N/files", o["all"] == "false" and ran(o) == ["lint"] and any("/files" in c for c in calls), (o, log, calls))
    rc, o, log, calls = run_case("pull_request", PR, {**pr_api("docs/a.md"), "repos/o/r/pulls/7": "FAIL"})
    check("a refused live label read is not fatal: payload labels are used, files still scoped", rc == 0 and o["all"] == "false" and ran(o) == ["lint"], (rc, o, log))

    # 4 other events --------------------------------------------------------------------------------------------------
    mg = {"merge_group": {"head_sha": "b" * 40, "base_ref": "refs/heads/main", "base_sha": "c" * 40}, "repository": {"default_branch": "main"}}
    mg_api = {"repos/o/r/compare/main...%s?per_page=100&page=1" % ("b" * 40): {"files": files("docs/a.md")}}
    rc, o, log, calls = run_case("merge_group", mg, mg_api)
    check("merge_group: every group runs by default (the full suite is the queue's job)", o["all"] == "true" and skipped(o) == [], (o, log))
    rc, o, log, calls = run_case("merge_group", mg, mg_api, map_text=MAP.replace("merge_group: all", "merge_group: scoped"))
    check("merge_group: scoped when the map says so, against the base branch with three dots", o["all"] == "false" and ran(o) == ["lint"], (o, log))
    check("merge_group scoped: the compare call used the base BRANCH, not base_sha", any("compare/main..." in c for c in calls), calls)
    rc, o, log, calls = run_case("merge_group", dict(mg, merge_group=dict(mg["merge_group"], base_ref="refs/heads/bad name;rm")), mg_api, map_text=MAP.replace("merge_group: all", "merge_group: scoped"))
    check("merge_group scoped with an odd base ref: every group runs", o["all"] == "true", (o, log))
    push = {"ref": "refs/heads/main", "before": "1" * 40, "after": "2" * 40, "repository": {"default_branch": "main"}}
    rc, o, log, calls = run_case("push", push, {})
    check("push to the default branch: every group runs by default", o["all"] == "true" and skipped(o) == [], (o, log))
    rc, o, log, calls = run_case("push", push, {"repos/o/r/compare/%s...%s?per_page=100&page=1" % ("1" * 40, "2" * 40): {"files": files("docs/a.md")}}, map_text=MAP.replace("merge_group: all", "push: scoped"))
    check("push scoped: the diff before...after", o["all"] == "false" and ran(o) == ["lint"], (o, log))
    rc, o, log, calls = run_case("push", dict(push, before="0" * 40), {}, map_text=MAP.replace("merge_group: all", "push: scoped"))
    check("push scoped, new branch (before is zeros): every group runs", o["all"] == "true", (o, log))
    rc, o, log, calls = run_case("push", dict(push, ref="refs/heads/feat"), {}, map_text=MAP.replace("merge_group: all", "push: scoped"))
    check("push scoped to another branch: every group runs", o["all"] == "true", (o, log))
    for ev in ("schedule", "workflow_dispatch", "workflow_run"):
        rc, o, log, calls = run_case(ev, {"repository": {"default_branch": "main"}}, {})
        check(ev + ": every group runs, no API call", o["all"] == "true" and skipped(o) == [] and calls == [], (o, calls))

    # 5 fail-open -----------------------------------------------------------------------------------------------------
    rc, o, log, calls = run_case("pull_request", PR, pr_api("docs/a.md"), map_text=None)
    check("no map file and none in the repo at that sha: every group runs", rc == 0 and o["all"] == "true" and skipped(o) == [] and "no map" in o["reason"], (rc, o, log))
    rc, o, log, calls = run_case("pull_request", PR, {**pr_api("docs/a.md"), "repos/o/r/contents/.github/ci-paths.yml?ref=%s" % ("a" * 40): "version: 1\nalways:\n  - x\ngroups:\n  only:\n    - docs/**\n"}, map_text=None)
    check("no checkout: the map is read through the contents API at the head sha", rc == 0 and ran(o) == ["only"], (rc, o, log))
    rc, o, log, calls = run_case("pull_request", PR, pr_api("docs/a.md"), map_text="not: [valid\n")
    check("a broken map: every group runs, a warning names it, exit 0", rc == 0 and o["all"] == "true" and "::warning" in log, (rc, o, log))
    rc, o, log, calls = run_case("pull_request", {"pull_request": {}}, pr_api("docs/a.md"))
    check("an event payload without a PR number: every group runs", rc == 0 and o["all"] == "true", (rc, o, log))
    rc, o, log, calls = run_case("pull_request", PR, pr_api("docs/a.md"), extra_env={"GITHUB_EVENT_PATH": "/nonexistent"})
    check("an unreadable event payload: every group runs, exit 0", rc == 0 and o["all"] == "true", (rc, o, log))

    # 6 twin ----------------------------------------------------------------------------------------------------------
    tw_path = "repos/o/r/actions/workflows/ci.yml/runs?head_sha=%s&event=merge_group&status=success&per_page=1" % ("2" * 40)
    rc, o, log, calls = run_case("push", push, {tw_path: {"total_count": 1}}, extra_env={"CI_SCOPE_TWIN_WORKFLOW": "ci.yml"})
    check("twin: a passed merge_group run of this sha on a push to the default branch", o["twin"] == "true" and o["all"] == "true", (o, log))
    rc, o, log, calls = run_case("push", push, {tw_path: {"total_count": 0}}, extra_env={"CI_SCOPE_TWIN_WORKFLOW": "ci.yml"})
    check("twin: none found -> false", o["twin"] == "false", (o, log))
    rc, o, log, calls = run_case("push", push, {tw_path: "FAIL"}, extra_env={"CI_SCOPE_TWIN_WORKFLOW": "ci.yml"})
    check("twin: the lookup fails -> false (the full suite runs)", rc == 0 and o["twin"] == "false", (rc, o, log))
    rc, o, log, calls = run_case("push", dict(push, ref="refs/heads/feat"), {tw_path: {"total_count": 1}}, extra_env={"CI_SCOPE_TWIN_WORKFLOW": "ci.yml"})
    check("twin: never on a branch that is not the default branch", o["twin"] == "false", (o, log))
    rc, o, log, calls = run_case("pull_request", PR, {**pr_api("docs/a.md"), tw_path: {"total_count": 1}}, extra_env={"CI_SCOPE_TWIN_WORKFLOW": "ci.yml"})
    check("twin: never on a pull request", o["twin"] == "false", (o, log))
    rc, o, log, calls = run_case("push", push, {}, extra_env={"CI_SCOPE_TWIN_WORKFLOW": "../../evil.yml"})
    check("twin: a workflow name with a slash is refused, no API call", o["twin"] == "false" and calls == [], (o, calls))
    rc, o, log, calls = run_case("push", push, {tw_path: {"total_count": 1}})
    check("twin: off unless the caller names the workflow", o["twin"] == "false" and calls == [], (o, calls))

    # 7 output format -------------------------------------------------------------------------------------------------
    rc, o, log, calls = pr("docs/a.md")
    check("skip and run are space-padded", re.fullmatch(r" ([a-z0-9_-]+ )+", o["skip"]) and re.fullmatch(r" ([a-z0-9_-]+ )+", o["run"]), o)
    check("contains(skip, ' e2e ') cannot hit e2e-long", " e2e " in o["skip"] and " e2e-long " not in o["skip"])
    check("groups is JSON with a boolean per declared group", json.loads(o["groups"]) == {"lint": True, "app": False, "admin": False, "e2e": False}, o["groups"])
    check("outputs are single-line (no newline can inject a second output)", all("\n" not in v for v in o.values()))
    rc, o, log, calls = pr("lib/a.ts")
    check("a reason string says what decided", "app" in o["reason"] and "lib/a.ts" in o["reason"], o["reason"])
    return finish()


# Negative control: each mutation of scope.py must make a NAMED check fail, so a green run proves the checks bite.
MUTATIONS = [
    ("unmapped paths no longer fail safe", 'if unmapped and cfg["unmapped"] == "all":', "if False:",
     "unmapped path: fail safe, every group runs"),
    ("the map is no longer in always", 'always = list(cfg["always"]) + [map_path]', 'always = list(cfg["always"])',
     "the map itself always runs every group (even when the map does not list it)"),
    ("a rename no longer counts its old path", 'for k in ("filename", "previous_filename"):', 'for k in ("filename",):',
     "a rename counts its OLD path: app/old.ts -> docs/moved.md runs app"),
    ("merge_group is scoped by default", 'cfg["merge_group"] == "all"', 'cfg["merge_group"] == "never"',
     "merge_group: every group runs by default (the full suite is the queue's job)"),
    ("skip loses its padding", 'skip=(" " + " ".join(skip) + " ") if skip else ""', 'skip=" ".join(skip)',
     "skip and run are space-padded"),
    ("the 300-file cap is gone", 'if n >= API_FILE_CAP or n > cfg["max_files"]:', "if False:",
     "300 changed files: the list is not trusted, every group runs"),
    ("the ci:full label is ignored", "if full_label in labels:", "if False:", "label ci:full (read live): every group runs"),
    ("a failing file list no longer runs everything", 'out.set_all("the changed files could not be read (%s): every group runs" % e, cfg)',
     'out.set_scoped(cfg, [], "x", 0)', "the API fails: every group runs and the step still exits 0"),
    ("twin accepts a path-like workflow name", 'if not re.fullmatch(r"[A-Za-z0-9._-]+\\.ya?ml", workflow or ""):', "if not workflow:",
     "twin: a workflow name with a slash is refused, no API call"),
]


def mutation_control():
    src = open(SCRIPT).read()
    for name, old, new, must_fail in MUTATIONS:
        if old not in src:
            check("mutation applies: " + name, False, "pattern not found in scope.py: " + old)
            continue
        with tempfile.TemporaryDirectory() as d:
            m = os.path.join(d, "scope.py")
            open(m, "w").write(src.replace(old, new, 1))
            p = subprocess.run([sys.executable, "-I", os.path.abspath(__file__)], capture_output=True, text=True, timeout=300,
                               env={**os.environ, "CI_SCOPE_SCRIPT": m, "CI_SCOPE_NO_MUTATION": "1"})
        check("negative control: '%s' makes '%s' fail" % (name, must_fail),
              p.returncode != 0 and ("FAIL " + must_fail) in p.stdout, p.stdout[-300:])


def finish():
    if not FAILED and not os.environ.get("CI_SCOPE_NO_MUTATION"):
        mutation_control()
    print("\n%d passed, %d failed" % (len(PASSED), len(FAILED)))
    if FAILED:
        print("FAILED: " + "; ".join(FAILED))
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
