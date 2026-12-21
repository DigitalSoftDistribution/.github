#!/usr/bin/env python3
"""Structure test for the affected-only steps of the `ci` job in .github/workflows/ci-shared.yml (G-218 W17).
usage: bash tests/ci-shared-scope.test.sh    (needs python3 with PyYAML, like ci-shared-routing)

The map logic itself is tested in ci-scope.test.sh. Here: the workflow wires it so that
  1. the `ci` job (the required check) still exists, is not made conditional on the scope, and keeps its name;
  2. checkout and the scratch guard run before the scope and never depend on it;
  3. the scope step is the shared action at @main, is off on a merge group (the full suite), and off with `scope: false`;
  4. the `Plan the checks` step turns the skip list into per-group booleans (run in bash: empty skip = everything runs,
     ' test ' skips test only, all three skipped = no install; ' lint2 ' does not skip lint);
  5. every step that costs time (pnpm setup, node, install, typecheck, lint, test) is gated on that plan, and nothing else is.
Negative control: three mutations of the workflow must each make a check fail."""
import copy
import os
import subprocess
import sys
import tempfile

try:
    import yaml
except ImportError:
    sys.exit("ci-shared scope tests: needs PyYAML (pip install pyyaml)")

HERE = os.path.dirname(os.path.abspath(__file__))
WF = sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "..", ".github", "workflows", "ci-shared.yml")
FAILED = []


def check(name, cond, detail=""):
    print(("ok   " if cond else "FAIL ") + name + ("" if cond else "  -> " + str(detail)))
    if not cond:
        FAILED.append(name)


def steps_of(doc):
    return doc["jobs"]["ci"]["steps"]


def find(steps, pred):
    for i, s in enumerate(steps):
        if pred(s):
            return i, s
    return None, None


def plan(doc, skip):
    _, st = find(steps_of(doc), lambda s: s.get("id") == "need")
    with tempfile.TemporaryDirectory() as d:
        out = os.path.join(d, "out")
        open(out, "w").close()
        env = {"PATH": os.environ["PATH"], "SKIP": skip, "GITHUB_OUTPUT": out}
        subprocess.run(["bash", "-c", st["run"]], env=env, capture_output=True, text=True, check=True)
        return dict(l.split("=", 1) for l in open(out).read().split())


def suite(doc):
    doc_steps = steps_of(doc)
    job = doc["jobs"]["ci"]
    check("job `ci` exists and has no job-level scope condition", "ci" in doc["jobs"] and "scope" not in str(job.get("if", "")), job.get("if"))
    check("job `draft` (the draft skip) is still there", "draft" in doc["jobs"])
    check("input scope defaults to true, scope_map to the conventional path",
          doc[True]["workflow_call"]["inputs"]["scope"]["default"] is True and doc[True]["workflow_call"]["inputs"]["scope_map"]["default"] == ".github/ci-paths.yml")
    ci_, co = find(doc_steps, lambda s: str(s.get("uses", "")).startswith("actions/checkout"))
    sg_, sg = find(doc_steps, lambda s: s.get("name") == "Scratch guard")
    sc_, sc = find(doc_steps, lambda s: s.get("id") == "scope")
    nd_, nd = find(doc_steps, lambda s: s.get("id") == "need")
    check("order: checkout, scratch guard, scope, plan", None not in (ci_, sg_, sc_, nd_) and ci_ < sg_ < sc_ < nd_, (ci_, sg_, sc_, nd_))
    check("checkout and the scratch guard do not depend on the scope", "scope" not in str(co.get("if", "")) and "steps." not in str(sg.get("if", "")))
    check("the scope step is the shared action at @main", sc and sc.get("uses") == "DigitalSoftDistribution/.github/actions/ci-scope@main", sc)
    cond = str(sc.get("if", "")) if sc else ""
    check("the scope step is off on a merge group and with scope: false", "merge_group" in cond and "inputs.scope" in cond and "!=" in cond, cond)
    check("the scope step reads the caller's map path", sc and "inputs.scope_map" in str(sc.get("with")), sc)
    t = plan(doc, "")
    check("plan: empty skip -> everything runs", t == {"typecheck": "true", "lint": "true", "test": "true", "install": "true"}, t)
    t = plan(doc, " test ")
    check("plan: ' test ' skips test only", t == {"typecheck": "true", "lint": "true", "test": "false", "install": "true"}, t)
    t = plan(doc, " typecheck lint test ")
    check("plan: all three skipped -> no install either", t == {"typecheck": "false", "lint": "false", "test": "false", "install": "false"}, t)
    t = plan(doc, " lint2 e2e ")
    check("plan: a longer group name does not skip lint", t["lint"] == "true" and t["install"] == "true", t)
    gated = {
        "pnpm/action-setup": "install", "actions/setup-node": "install", "Install deps": "install",
        "Type check": "typecheck", "Lint": "lint", "Test": "test",
    }
    for key, want in gated.items():
        _, st = find(doc_steps, lambda s, k=key: str(s.get("uses", "")).startswith(k) or s.get("name") == k)
        check("step %r is gated on steps.need.outputs.%s" % (key, want), st is not None and ("steps.need.outputs.%s == 'true'" % want) in str(st.get("if", "")), st and st.get("if"))
    _, tst = find(doc_steps, lambda s: s.get("name") == "Test")
    check("Test keeps its skip-tests input", tst and "inputs.skip-tests" in str(tst.get("if")), tst and tst.get("if"))
    stray = [s.get("name") or s.get("uses") for s in doc_steps if "steps.need" in str(s.get("if", "")) and (s.get("name") or s.get("uses")) not in
             ("Install deps", "Type check", "Lint", "Test") and not str(s.get("uses", "")).startswith(("pnpm/action-setup", "actions/setup-node"))]
    check("nothing else is gated on the plan", stray == [], stray)


def mutate(doc, fn):
    d = copy.deepcopy(doc)
    fn(d)
    return d


def main():
    doc = yaml.safe_load(open(WF))
    suite(doc)
    # negative control: each mutation must make at least one check fail
    for name, fn in [
        ("Lint no longer gated", lambda d: find(steps_of(d), lambda s: s.get("name") == "Lint")[1].pop("if")),
        ("the scope step also runs on a merge group", lambda d: find(steps_of(d), lambda s: s.get("id") == "scope")[1].update({"if": "${{ inputs.scope }}"})),
        ("install ignores the plan", lambda d: find(steps_of(d), lambda s: s.get("name") == "Install deps")[1].pop("if")),
    ]:
        before = len(FAILED)
        sys.stdout = open(os.devnull, "w")
        try:
            suite(mutate(doc, fn))
        finally:
            sys.stdout = sys.__stdout__
        bit = len(FAILED) > before
        del FAILED[before:]
        check("negative control: " + name, bit)
    print("PASS" if not FAILED else "FAIL: " + "; ".join(FAILED))
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
