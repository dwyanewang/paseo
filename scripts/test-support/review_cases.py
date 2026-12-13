"""Public semantic-review and resumable-integration contracts against real Git histories."""
import json
import hashlib
import os
from pathlib import Path
import re
import shutil
import sys
from build_fixture import commit, executable, git, has, lacks, ok, read, run, sandbox, write
from review_fixture import Fixture, Operation, MANIFEST, RESOLUTION, absent, field, fixture, present

CASES = {}


def case(name, **options):
    def register(action):
        CASES[name] = (action, options)
        return action
    return register


def equal(file, expected):
    assert Path(file).read_text() == expected


def dependency(f, source="feature/one", target="feature/two"):
    f.replace(f"{target} # Personal branch", f"{target} # Personal branch # depends-on:{source}")
    f.commit("declare dependency", MANIFEST)


def cache(f, request, branch="feature/one", **options):
    evidence = f.root / ".git" / (branch.replace("/", "-") + "-review.txt")
    evidence.write_text("keep: exact frozen ranges reviewed\n")
    f.sync({"recordReviewResult": [request, branch, "keep", evidence], **options})


def request_text(f, second=False, head=None):
    rows = [("feature/one", f.reviewedMain, f.currentMain, f.reviewedFeatureHead, head or f.featureHead)]
    if second:
        rows += [("feature/two", f.reviewedMain, f.currentMain, f.secondFeatureHead, f.secondFeatureHead)]
    return f"paseo-rw-main-review-request\t1\nmain\t{f.currentMain}\n" + "".join("branch\t" + "\t".join(row) + "\n" for row in rows)


def candidate(result):
    match = re.search(r"^Final candidate: ([0-9a-f]{40})$", result.stdout, re.M)
    assert match, result.stdout + result.stderr
    return match[1]


def remap(f, depends=False):
    f.git("update-ref", "refs/remotes/origin/feature/one", f.featureHead)
    if depends:
        dependency(f)
    request = field(f.sync({"updatePr": ["feature/one", "3"]}, 3), "PASEO_REVIEW_REQUEST_FILE")
    f.accept(request, updatePr=["feature/one", "3"])
    assert f"feature/one # PR #3 # reviewed-main:{f.currentMain} # reviewed-head:{f.featureHead}" in f.manifestPath.read_text()
    if depends:
        assert "depends-on:feature/one" in f.manifestPath.read_text()
    assert f.ghCallLog.read_text() == "call\ncall\n"


@case('explicit PR remapping and semantic acceptance update the manifest once', prState='MERGED', replacementPr={})
def remapped_pr(f):
    remap(f)


@case('manifest rewrites preserve depends-on metadata', prState='CLOSED', replacementPr={}, secondBranch=True)
def dependent_remapped_pr(f):
    remap(f, True)


@case("rejects invalid declared overlay dependency: 'feature/missing'", advanceMain=False, secondBranch=True)
def invalid_dependency_2(f):
    dependency(f, 'feature/missing', "feature/one")
    has(f.sync({"dryRun": True}, 1).stderr, r"missing manifest branch|before dependent")


@case("rejects invalid declared overlay dependency: 'feature/two'", advanceMain=False, secondBranch=True)
def invalid_dependency_3(f):
    dependency(f, 'feature/two', "feature/one")
    has(f.sync({"dryRun": True}, 1).stderr, r"missing manifest branch|before dependent")


@case('removing a dependency forces its retained dependent into review and clears the accepted reference', advanceMain=False, secondBranch=True)
def removed_dependency(f):
    dependency(f)
    request=f.review({"removeBranch": "feature/one"})
    assert "branch\tfeature/one\t" in request.read_text() and "branch\tfeature/two\t" in request.read_text()
    f.accept(request, removeBranch="feature/one")
    assert "feature/one" not in f.manifestPath.read_text() and "depends-on:" not in f.manifestPath.read_text()
    assert "feature/two" in f.manifestPath.read_text()


@case('dependency replacement review is never exempted by an exact cached branch result', advanceMain=False, secondBranch=True, cache=True)
def forced_review_bypasses_cache(f):
    dependency(f)
    request=f.review({"removeBranch": "feature/one"})
    cache(f, request, "feature/two", removeBranch="feature/one")
    f.review({"removeBranch": "feature/one"})
    has(f.last.stdout, r"\nfeature/two\n")
    lacks(f.last.stdout, r"All pending branch conclusions were reused")


@case('PR remapping rejects a different head branch without changing the manifest', prState='CLOSED', replacementPr={'branch': 'feature/someone-else'})
def wrong_replacement_branch(f):
    before=f.manifestPath.read_text()
    has(f.sync({"updatePr": ["feature/one", "3"]}, 1).stderr, r"replacement PR #3")
    equal(f.manifestPath, before)


@case('existing manifest PR identity mismatch is rejected without changing the manifest: {"branch":"feature/renamed","owner":"dwyanewang"}', advanceMain=False, prState='CLOSED', prIdentity={'branch': 'feature/renamed', 'owner': 'dwyanewang'})
def wrong_pr_identity_7(f):
    before=f.manifestPath.read_text()
    has(f.sync({"dryRun": True}, 1).stderr, r"does not belong")
    equal(f.manifestPath, before)


@case('existing manifest PR identity mismatch is rejected without changing the manifest: {"branch":"feature/one","owner":"another-owner"}', advanceMain=False, prState='CLOSED', prIdentity={'branch': 'feature/one', 'owner': 'another-owner'})
def wrong_pr_identity_8(f):
    before=f.manifestPath.read_text()
    has(f.sync({"dryRun": True}, 1).stderr, r"does not belong")
    equal(f.manifestPath, before)


@case('a closed existing PR with matching owner and head remains a valid overlay', advanceMain=False, prState='CLOSED')
def closed_pr_remains(f):
    before=f.manifestPath.read_text()
    f.sync({"dryRun": True})
    equal(f.manifestPath, before)


@case("a PR merged after the frozen snapshot stays in this run's manifest", advanceMain=False, prState='MERGED')
def merged_after_snapshot(f):
    later=f.git("commit-tree", f.currentMain+"^{tree}", "-p", f.currentMain, "-m", "later merge")
    f.git("update-ref", "refs/remotes/upstream/main", later)
    gh=f.bin/"gh"
    gh.write_text(gh.read_text().replace(f.currentMain,later))
    before=f.manifestPath.read_text()
    f.sync({"frozenMain": f.currentMain})
    equal(f.manifestPath,before)


@case('a fully reviewed manifest does not repeat the temporary mergeability build', advanceMain=False)
def reviewed_manifest_skips_mergeability(f):
    f.git("update-ref", "refs/heads/rw-base", f.featureHead)
    f.sync({"checkMergeability": True})
    lacks(f.last.stdout, r"Mergeability preflight")


@case('keeps existing behavior when main has already been reviewed', advanceMain=False)
def reviewed_main_noop(f):
    before=f.manifestPath.read_text()
    f.sync({"dryRun": True})
    equal(f.manifestPath, before)


@case('queries all manifest PR metadata in one GitHub request', advanceMain=False, prState='OPEN', secondBranch=True, secondPr=True)
def single_pr_batch(f):
    f.sync({"dryRun": True})
    equal(f.ghCallLog,"call\n")


@case('freezes semantic review coordinates for new upstream without overlapping files')
def frozen_review_ranges_14(f):
    equal(f.review({}), request_text(f))


@case('freezes semantic review coordinates for supported overlay conflict', conflictingOverlay=True)
def frozen_review_ranges_15(f):
    equal(f.review({'checkMergeability': True}), request_text(f))


@case('freezes semantic review coordinates for independently reviewed second branch', secondBranch=True)
def frozen_review_ranges_16(f):
    equal(f.review({}), request_text(f))


@case('freezes semantic review coordinates for advanced feature without advanced main', advanceFeature=True, advanceMain=False)
def frozen_review_ranges_17(f):
    equal(f.review({}), request_text(f))


@case('classifies large and empty text conflicts as supported while rejecting binary conflicts', fresh=True)
def text_and_binary_classification(f):
    for options, status in [({"largeConflictingOverlay":True},3),({"emptyConflictingOverlay":True},3),({"binaryConflictingOverlay":True},1)]:
        with fixture(**options) as sample:
            sample.sync({"checkMergeability":True},status)
            has(sample.last.stderr,r"Supported text conflict" if status==3 else r"Unsupported conflict")


@case('rebuild rejects the same unsupported binary conflict on every retry', binaryConflictingOverlay=True)
def binary_conflict_retries(f):
    f.replace("reviewed-main:"+f.reviewedMain,"reviewed-main:"+f.currentMain)
    f.commit("accept binary overlay",MANIFEST)
    for attempt in range(2):
        has(f.rebuild(status=1).stderr,r"unsupported or non-text conflict")
        assert f.git("rev-parse","rw-base")==f.currentMain


@case('freezes the exact sorted set and ranges for multiple pending branches', secondBranch=True, secondPending=True)
def sorted_pending_ranges(f):
    equal(f.review(),request_text(f,True))


@case('reuses one exact per-branch review result while another branch remains pending', secondBranch=True, secondPending=True, cache=True)
def partial_cache_reuse(f):
    cache(f,f.review())
    request=f.review()
    equal(request,request_text(f,True))
    lacks(f.last.stdout,r"\nfeature/one\n")
    has(f.last.stdout,r"\nfeature/two\n")


@case('invalidates a cached review when the branch head advances before full-request acceptance', secondBranch=True, secondPending=True, cache=True)
def advanced_head_invalidates_review_cache(f):
    cache(f,f.review())
    head=f.change("feature/one",{"unreviewed.txt":"new behavior\n"})
    request=f.review()
    equal(request,request_text(f,True,head))
    has(f.last.stdout,r"\nfeature/one\n")
    f.accept(request)
    assert "reviewed-head:"+head in f.manifestPath.read_text()


@case('accepts a complete request when every branch review is cached and re-reviews missing evidence', secondBranch=True, secondPending=True, cache=True)
def complete_cache_requires_evidence(f):
    request=f.review()
    for branch in ("feature/one","feature/two"):
        cache(f,request,branch)
    request=f.review()
    has(f.last.stdout,r"All pending branch conclusions were reused")
    f.accept(request)
    assert f.manifestPath.read_text().count("reviewed-main:"+f.currentMain)==2
    f.commit("accept cached review request",MANIFEST)
    f.manifestPath.write_text(f.manifestPath.read_text().replace("reviewed-main:"+f.currentMain,"reviewed-main:"+f.reviewedMain))
    f.commit("require same ranges",MANIFEST)
    evidence=list((f.root/".git/review-cache").glob("*.evidence"))
    assert len(evidence)==2
    evidence[0].unlink()
    f.review()
    has(f.last.stdout,r"Semantic review required")


@case('accepts the exact current main and removes an absorbed branch atomically')
def explicit_removal(f):
    f.accept(f.review(),removeBranch="feature/one")
    assert "feature/one" not in f.manifestPath.read_text()


@case('dry-run shows an accepted review without changing the manifest')
def dry_acceptance_readonly(f):
    before=f.manifestPath.read_text()
    f.accept(f.review(),dryRun=True)
    equal(f.manifestPath,before)


@case('requires and verifies every expected branch head in explicit coordinate mode')
def explicit_coordinate_heads(f):
    has(f.sync({"dryRun":True,"acceptMainReview":f.currentMain},1).stderr,r"expected current head")
    f.sync({"dryRun":True,"acceptMainReview":f.currentMain,"acceptBranchHead":["feature/one",f.featureHead]})


@case('rejects an accepted request if a reviewed branch ref moved')
def moved_feature_rejects_acceptance(f):
    request=f.review()
    f.git("update-ref","refs/heads/feature/one",f.reviewedMain)
    before=f.manifestPath.read_text()
    has(f.accept(request,status=1).stderr,r"feature/one moved")
    equal(f.manifestPath,before)


@case('rejects an accepted request if main moved')
def moved_main_rejects_acceptance(f):
    request=f.review()
    f.git("update-ref","refs/heads/main",f.reviewedMain)
    has(f.accept(request,status=1,dryRun=True).stderr,r"must equal current main")


@case('rejects accepted requests when a recorded review-range start changes', fresh=True)
def changed_range_start_rejected(f):
    for coordinate in ("reviewed-main","reviewed-head"):
        with fixture(advanceFeature=True) as sample:
            request=sample.review()
            before=sample.reviewedMain if coordinate=="reviewed-main" else sample.reviewedFeatureHead
            after=sample.currentMain if coordinate=="reviewed-main" else sample.featureHead
            sample.replace(coordinate+":"+before,coordinate+":"+after)
            has(sample.accept(request,status=1,dryRun=True).stderr,r"review range for feature/one changed")


@case('rejects an accepted request when the pending manifest set changes', secondBranch=True, secondPending=True)
def changed_pending_set_rejected(f):
    request=f.review()
    f.manifestPath.write_text("\n".join(line for line in f.manifestPath.read_text().splitlines() if not line.startswith("feature/two "))+"\n")
    has(f.accept(request,status=1,dryRun=True).stderr,r"branch that is no longer pending")


@case('rechecks reviewed refs immediately before replacing the manifest')
def last_chance_ref_check(f):
    request=f.review()
    before=f.manifestPath.read_text()
    env=dict(PASEO_TEST_MOVE_REF_ON_DIFF="refs/heads/feature/one",PASEO_TEST_MOVE_REF_TO=f.reviewedMain)
    has(f.sync({"acceptReviewRequest":request},1,env).stderr,r"feature/one moved")
    equal(f.manifestPath,before)


@case('rejects a modified content-addressed review request')
def request_content_address_checked(f):
    request=f.review()
    request.chmod(0o600)
    request.write_text(request.read_text()+"tampered\n")
    has(f.accept(request,status=1).stderr,r"content does not match its token")


@case('validates per-branch review metadata and accepted review SHAs', fresh=True)
def manifest_coordinate_validation(f):
    for mode in range(7):
        with fixture() as sample:
            main,head=sample.reviewedMain,sample.reviewedFeatureHead
            fields=["Personal branch", "reviewed-main:"+main, "reviewed-head:"+head]
            if mode==0: fields=fields[:1]
            if mode==1: fields.append("reviewed-main:"+main)
            if mode==2: fields[1]="reviewed-main:not-a-sha"
            if mode==3: fields[1]="reviewed-main:"+sample.featureHead
            if mode==4: fields=fields[:2]
            if mode==5: fields[2]="reviewed-head:not-a-sha"
            if mode==6: fields.append("reviewed-head:"+head)
            sample.manifestPath.write_text("feature/one # "+" # ".join(fields)+"\n")
            sample.sync({"dryRun":True},1)
    with fixture() as sample:
        has(sample.sync({"dryRun":True,"acceptMainReview":sample.reviewedMain},1).stderr,r"must equal current main")


@case('keeps patch equivalence as review evidence instead of auto-removing', patchEquivalent=True, prState='OPEN')
def patch_equivalence_requires_review(f):
    f.review()
    assert "feature/one" in f.manifestPath.read_text()


@case('still auto-removes a PR whose merge commit is in main', prState='MERGED')
def absorbed_pr_removed(f):
    f.sync()
    assert "feature/one" not in f.manifestPath.read_text()


from contextlib import contextmanager


@contextmanager
def product(f, base="rw-base"):
    previous, env = f.buildRoot, f.env
    f.buildRoot = f.root / ".dev/product"
    f.git("worktree", "add", "-b", "rw-main", f.buildRoot, base)
    f.env = {**env, "PASEO_TEST_BUILD_ROOT": f.buildRoot}
    try:
        yield f
    finally:
        f.git("worktree", "remove", "--force", f.buildRoot)
        f.buildRoot, f.env = previous, env


def publish(f, status=0):
    return f.execute("rebuild-rw-main.sh", {}, status)


def expected_source(f, commit_id, **parents):
    for suffix, head in parents.items():
        assert f.git("rev-parse", commit_id + suffix.replace("p", "^")) == head


def complete(f):
    operation=f.open()
    operation.resolve()
    result=operation.resume()
    absent(f.root/".dev/rw-main-operation")
    return operation,result


@case('rebuild rejects an unreviewed main before merging or running npm')
def unreviewed_main_rejected(f):
    has(f.rebuild(status=1).stderr,r"has not been reviewed against")
    assert not f.npmCallLog.exists()


@case('rebuild rejects a changed branch head before merging or running npm', advanceMain=False, advanceFeature=True)
def unreviewed_head_rejected(f):
    has(f.rebuild(status=1).stderr,r"has not completed semantic review")
    assert not f.npmCallLog.exists()


@case('SHA-pinned rebuild merges retain main and overlay names in product history')
def traceable_pinned_history(f):
    base=f.git("commit-tree",f.reviewedMain+"^{tree}","-p",f.reviewedMain,"-m","persistent base feature")
    f.git("update-ref","refs/heads/rw-base",base)
    f.replace("reviewed-main:"+f.reviewedMain,"reviewed-main:"+f.currentMain)
    f.commit("accept current main",MANIFEST)
    head=candidate(f.rebuild())
    has(f.git("log","-1","--format=%s",head),r"Merge branch 'feature/one'")
    has(f.git("log","-1","--format=%s",head+"^1"),r"Merge branch 'main'")
    expected_source(f,head,p2=f.featureHead,p1p2=f.currentMain)


@case('rebuild preserves a supported overlay conflict and resumes the same operation', conflictingOverlay=True)
def managed_rerere_and_hooks(f):
    operation=f.open()
    hook=f.root/".git/pre-commit-called"
    executable(f.root/".git/hooks/pre-commit",f"#!/usr/bin/env bash\ntouch '{hook}'\nexit 97\n")
    assert "<<<<<<<" in operation.read("shared.txt")
    operation.resolve().resume()
    absent(hook,f.root/".dev/rw-main-operation")
    assert f.git("config","--local","--get","rerere.enabled")=="false"
    unmanaged=f.root/".dev/unmanaged"
    f.git("worktree","add","--detach",unmanaged,f.currentMain)
    ok(run(unmanaged,"git","-c","core.hooksPath=/dev/null","merge","--no-ff",f.featureHead),1)
    assert "<<<<<<<" in read(unmanaged,"shared.txt")
    git(unmanaged,"merge","--abort")
    f.git("worktree","remove","--force",unmanaged)
    f.git("gc","--prune=now")
    repeated=Operation(f,f.rebuild(status=6))
    assert repeated.read("shared.txt")==RESOLUTION
    has(f.last.stderr,r"Maintenance suggestion")
    corrected=RESOLUTION+"corrected cached resolution\n"
    repeated.resolve(corrected).resume()
    repeated=Operation(f,f.rebuild(status=6))
    assert repeated.read("shared.txt")==corrected
    f.rebuild({"abortOperation":repeated.request})
    shutil.rmtree(f.root/f.git("rev-parse","--git-path","rr-cache"),ignore_errors=True)
    assert "<<<<<<<" in Operation(f,f.rebuild(status=6)).read("shared.txt")


@case('managed conflicts preserve an explicitly enabled repository rerere setting', conflictingOverlay=True)
def user_rerere_preserved(f):
    f.git("config","--local","rerere.enabled","true")
    operation=f.open()
    assert f.git("config","--local","--get","rerere.enabled")=="true"
    assert "<<<<<<<" in operation.read("shared.txt")


@case('reuses an unchanged published rw-main without opening a new conflict operation', conflictingOverlay=True)
def published_conflict_result_reused(f):
    f.replace("reviewed-main:"+f.reviewedMain,"reviewed-main:"+f.currentMain)
    f.commit("accept conflict",MANIFEST)
    with product(f):
        operation=Operation(f,publish(f,6))
        operation.resolve()
        publish(f)
        head=f.git("rev-parse","rw-main")
        has(publish(f).stdout,r"No-op: rw-base and rw-main")
        assert f.git("rev-parse","rw-main")==head
        absent(f.buildRoot/".dev/rw-main-operation")


@case('records a later overlay already contained by the legal prefix and reuses the published result', advanceMain=False)
def contained_later_overlay_reused(f):
    second=f.branch("feature/two",{"feature-two.txt":"feature two\n"})
    f.git("switch","feature/one")
    f.git("merge","--no-ff","--no-edit","-m","merge feature two","feature/two")
    first=f.git("rev-parse","HEAD")
    f.git("switch","chore/build-paseo")
    f.manifest([f"feature/one # Personal branch # reviewed-main:{f.currentMain} # reviewed-head:{first}",f"feature/two # Personal branch # reviewed-main:{f.currentMain} # reviewed-head:{second}"])
    with product(f):
        publish(f)
        head=f.git("rev-parse","rw-main")
        expected_source(f,head,p2=first)
        ok(run(f.root,"git","merge-base","--is-ancestor",second,head))
        has(publish(f).stdout,r"No-op: rw-base and rw-main")
        assert f.git("rev-parse","rw-main")==head


@case('reuses a published base merge that already contains an overlay without peeling base history', advanceMain=False)
def contained_base_not_peeled(f):
    f.git("switch","rw-base")
    f.git("merge","--no-ff","--no-edit","-m","base includes overlay","feature/one")
    base=f.git("rev-parse","HEAD")
    f.git("switch","chore/build-paseo")
    with product(f,"main"):
        publish(f)
        assert f.git("rev-parse","rw-main")==base
        has(publish(f).stdout,r"PASEO_RW_MAIN_REBUILT=0")
        assert f.git("rev-parse","rw-main")==base


@case('baseline preflight permits review and rebuild resumes sync before the overlay', conflictingOverlay=True)
def sync_then_overlay_conflicts(f):
    f.git("switch","rw-base")
    f.git("reset","--hard",f.reviewedMain)
    f.write("shared.txt","baseline implementation\n")
    f.commit("baseline implementation","shared.txt")
    base=f.git("rev-parse","HEAD")
    f.git("switch","chore/build-paseo")
    f.accept(f.review({"checkMergeability":True}))
    f.commit("accept review",MANIFEST)
    operation=Operation(f,f.rebuild(status=6))
    has(f.last.stdout,r"PASEO_RW_MAIN_CONFLICT_PHASE=sync")
    operation.resolve("baseline implementation\nupstream implementation\n")
    operation.resume(6)
    has(f.last.stdout,r"PASEO_RW_MAIN_CONFLICT_PHASE=overlay")
    assert field(f.last,"PASEO_RW_MAIN_OPERATION")==operation.request
    synced=operation.git("rev-parse","HEAD")
    assert operation.git("show","-s","--format=%P",synced)==base+" "+f.currentMain
    content="baseline implementation\nupstream implementation\nfeature implementation\n"
    operation.resolve(content)
    head=candidate(operation.resume())
    expected_source(f,head,p1=synced)
    assert f.git("show",head+":shared.txt")==content.strip()
    assert f.calls().count("run build:server-deps")==1


@case('continues through multiple overlay conflicts without rebuilding the completed prefix', conflictingOverlay=True)
def multiple_conflicts_keep_prefix(f):
    second=f.branch("feature/two",{"chain.txt":"feature two\n"})
    third=f.branch("feature/three",{"chain.txt":"feature three\n"})
    f.manifest([f"{name} # Personal branch # reviewed-main:{f.currentMain} # reviewed-head:{head}" for name,head in [("feature/one",f.featureHead),("feature/two",second),("feature/three",third)]])
    operation=Operation(f,f.rebuild(status=6))
    operation.resolve()
    operation.resume(6)
    assert field(f.last,"PASEO_RW_MAIN_OPERATION")==operation.request
    assert sum("feature/one" in line for line in operation.git("log","--format=%s").splitlines())==1
    operation.resolve("feature two\nfeature three\n","chain.txt")
    head=candidate(operation.resume())
    assert f.git("show",head+":chain.txt")=="feature two\nfeature three"


@case('rebuild rejects unstaged, untracked, and non-conflict edits while preserving the operation', conflictingOverlay=True)
def illegal_resolution_edits_rejected(f):
    operation=f.open()
    operation.resolve("resolved\n")
    write(operation.worktree,"unrelated.txt","not allowed\n")
    has(operation.resume(1).stderr,r"untracked files")
    assert (f.root/".dev/rw-main-operation").exists()
    (operation.worktree/"unrelated.txt").unlink()
    has(f.rebuild({"operationStatus":operation.request}).stdout,r"PASEO_RW_MAIN_OPERATION_PHASE=conflict")
    f.rebuild({"abortOperation":operation.request})
    absent(f.root/".dev/rw-main-operation")


@case('rebuild rejects empty conflict explanations and review records for an older staged tree', conflictingOverlay=True)
def resolution_evidence_and_tree_checked(f):
    operation=f.open()
    review=operation.directory/"conflict-review.tsv"
    template=review.read_text()
    write(operation.worktree,"shared.txt","first reviewed resolution\n")
    operation.git("add","shared.txt")
    review.write_text(template.replace("resolution-tree\tTODO\tTODO",f"resolution-tree\t{operation.git('write-tree')}\treviewed tree").replace("\tTODO","\t"))
    has(operation.resume(1).stderr,r"empty explanation")
    review.write_text(template)
    operation.resolve("first reviewed resolution\n")
    write(operation.worktree,"shared.txt","new staged resolution\n")
    operation.git("add","shared.txt")
    has(operation.resume(1).stderr,r"conflict review was recorded for staged tree")


@case("rebuild rejects an add/add patch resolution that drops either parent's targets", patchConflictingOverlay=True)
def patch_parent_targets_preserved(f):
    operation=f.open()
    path,content=f.variant(True)
    operation.resolve(content,path)
    has(operation.resume(1).stderr,r"drops patch target from stage 3",r"node_modules/example/src/feature\.ts")


@case('candidate test selection runs the complete affected set in audited batches of eight', conflictingOverlay=True, extraRelatedTests=8, modifyExtraRelatedTests=True)
def complete_candidate_batches(f):
    operation,result=complete(f)
    assert operation.selected()==sorted(["shared.test.ts"]+[f"shared.variant-{index}.test.ts" for index in range(8)])
    assert len(f.calls("exec -- vitest run "))==2


@case('candidate test selection keeps an audited in-operation path above the total bound', conflictingOverlay=True, extraRelatedTests=32, modifyExtraRelatedTests=True)
def reviewed_selection_above_limit(f):
    operation=f.open()
    operation.resolve()
    has(operation.resume(1).stderr,r"33 applicable candidate tests exceed")
    selection=operation.directory/"capability-test-selection.tsv"
    text=selection.read_text()
    assert len(re.findall(r"^test\t",text,re.M))==33
    selection.write_text(re.sub(r"^test\t([^\t]+)\tTODO\tTODO$",lambda m:f"test\t{m[1]}\t"+("skip\tredundant extended variant reviewed against direct regression" if m[1]=="shared.variant-31.test.ts" else "run\trequired candidate regression"),text,flags=re.M))
    operation.resume()
    assert len(operation.selected())==32 and "shared.variant-31.test.ts" not in operation.selected()
    assert len(f.calls("exec -- vitest run "))==4


@case('unmodified same-prefix and unsafe neighboring tests do not overflow the candidate set', conflictingOverlay=True, excludedRelatedTests=True, extraRelatedTests=33)
def selected_candidates_51(f):
    f.env["PASEO_TEST_PLATFORM"]="Linux"
    operation,result=complete(f)
    assert operation.selected()==['shared.test.ts']
    present(operation.directory/"capability-tests.tsv")


@case('candidate test selection excludes unrelated tests from conflict source ranges', conflictingOverlay=True, unrelatedTests=9)
def selected_candidates_52(f):
    f.env["PASEO_TEST_PLATFORM"]="Linux"
    operation,result=complete(f)
    assert operation.selected()==['shared.test.ts']
    present(operation.directory/"capability-tests.tsv")


@case('candidate test selection records platform applicability and runs only applicable variants', conflictingOverlay=True, platformRelatedTests=True)
def selected_candidates_53(f):
    f.env["PASEO_TEST_PLATFORM"]="Linux"
    operation,result=complete(f)
    assert operation.selected()==['shared.posix.test.ts', 'shared.test.ts']
    present(operation.directory/"capability-tests.tsv")


@case('candidate capability checks record a coverage gap when no related test exists', conflictingOverlay=True, withoutRelatedTest=True)
def selected_candidates_54(f):
    f.env["PASEO_TEST_PLATFORM"]="Linux"
    operation,result=complete(f)
    assert operation.selected()==[]
    present(operation.directory/"capability-tests.tsv")


@case("candidate tests use each workspace's actual Vitest configuration", fresh=True)
def workspace_vitest_runners(f):
    for path, expected in [("packages/app/src/command-center/registry.ts",r"/packages/app\|exec -- vitest run --project unit src/command-center/registry\.test\.ts --bail=1"),("packages/server/src/runtime/session.ts",r"/packages/server\|exec -- vitest run src/runtime/session\.test\.ts --bail=1"),("packages/protocol/src/messages.ts",r"\|exec -- vitest run packages/protocol/src/messages\.test\.ts --bail=1")]:
        with fixture(conflictingOverlay=True,conflictPath=path) as sample:
            complete(sample)
            has(sample.npmCwdCallLog.read_text(),expected)
            lacks(sample.npmCwdCallLog.read_text(),r"browser|e2e|real|local")


@case('candidate test batches use C locale across workspace runners without changing readiness locale', fresh=True)
def candidate_locale_isolation(f):
    for path in ("shared.ts","packages/app/src/registry.ts","packages/server/src/session.ts"):
        with fixture(conflictingOverlay=True,conflictPath=path,extraRelatedTests=8,modifyExtraRelatedTests=True) as sample:
            sample.env.update(LC_ALL="C.UTF-8",LANG="C.UTF-8",LANGUAGE="zh_CN")
            complete(sample)
            calls=sample.npmLocaleCallLog.read_text().splitlines()
            tests=[line for line in calls if "|exec -- vitest run " in line]
            assert len(tests)==2 and all(line.startswith("C|C|C|") for line in tests)
            assert "C.UTF-8|C.UTF-8|zh_CN|run typecheck" in calls


@case('changed declared dependencies trigger candidate tests and block on a regression', advanceMain=False, secondBranch=True, extraRelatedTests=33)
def dependent_regression_blocks(f):
    f.change("feature/two",{"feature-two.test.ts":"// dependent regression changed\n"},True)
    dependency(f)
    f.env["PASEO_TEST_CAPABILITY_EXIT"]="23"
    has(f.rebuild(status=1).stderr,r"candidate capability tests failed with exit 23")
    has(f.npmCallLog.read_text(),r"exec -- vitest run .*feature-two\.test\.ts")
    lacks(f.npmCallLog.read_text(),r"shared\.test\.ts|shared\.variant-")
    present(f.root/".dev/rw-main-operation")


@case('reviewed selection can retain more than 32 mandatory direct tests without aborting', advanceMain=False, secondBranch=True)
def mandatory_selection_cannot_skip(f):
    files={}
    for index in range(33):
        files[f"dependency-{index}.ts"]=f"// source {index}\n"
        files[f"dependency-{index}.test.ts"]=f"// regression {index}\n"
    f.change("feature/two",files,True)
    dependency(f)
    has(f.rebuild(status=1).stderr,r"33 applicable candidate tests exceed")
    operation=Operation(f,request=f.read(".dev/rw-main-operation").strip())
    selection=operation.directory/"capability-test-selection.tsv"
    template=selection.read_text()
    selection.write_text(re.sub(r"^test\t([^\t]+)\tTODO\tTODO$",r"test\t\1\tskip\tclaimed redundant direct coverage",template,flags=re.M))
    has(operation.resume(1).stderr,r"direct capability test cannot be skipped")
    selection.write_text(re.sub(r"^test\t([^\t]+)\tTODO\tTODO$",r"test\t\1\trun\tnecessary direct regression",template,flags=re.M))
    operation.resume()
    assert len(operation.selected())==33 and len(f.calls("exec -- vitest run "))==5
    assert f.calls().count("run build:server-deps")==1


@case('capability tests cannot publish a dirty candidate or cache it as passing', conflictingOverlay=True)
def dirty_candidate_not_published(f):
    f.env["PASEO_TEST_CAPABILITY_DIRTY"]="1"
    operation=f.open()
    operation.resolve()
    has(operation.resume(1).stderr,r"candidate capability tests left tracked or untracked changes")
    absent(operation.directory/"capability-tests.pass")
    ok(run(f.root,"git","show-ref","--verify","refs/heads/rw-main"),128)
    assert "test changed a tracked file" in f.read("seed.txt")


def publication_failure(f):
    origin=f.root/".git/origin.git"
    f.git("init","--bare",origin)
    f.git("remote","add","origin",origin)
    f.git("branch","rw-main","rw-base")
    f.git("push","origin","main","rw-base","rw-main")
    operation=f.open({"push":True})
    operation.resolve()
    f.env["PASEO_TEST_INTERRUPT_AFTER_PUSH"]="1"
    f.execute("rebuild-rw-main.sh",{"push":True},92)
    remote=git(origin,"rev-parse","rw-main")
    progress=operation.journal("progress.env")
    del f.env["PASEO_TEST_INTERRUPT_AFTER_PUSH"]
    f.env.update(PASEO_TEST_PLATFORM="Darwin",PASEO_TEST_CAPABILITY_EXIT="23")
    has(f.execute("rebuild-rw-main.sh",{"push":True},1).stderr,r"candidate capability tests failed with exit 23")
    assert operation.journal("progress.env")==progress
    assert f.git("rev-parse","rw-main")==f.currentMain and git(origin,"rev-parse","rw-main")==remote
    has(f.rebuild({"abortOperation":operation.request},1).stderr,r"publication may have started")
    present(operation.worktree)
    del f.env["PASEO_TEST_CAPABILITY_EXIT"]
    f.execute("rebuild-rw-main.sh",{"push":True})
    assert f.git("rev-parse","rw-main")==remote==git(origin,"rev-parse","rw-main")


@case('publishing capability failure preserves abort protection with 1 tests', conflictingOverlay=True, extraRelatedTests=0, modifyExtraRelatedTests=True)
def published_failure_60(f):
    publication_failure(f)


@case('publishing capability failure preserves abort protection with 8 tests', conflictingOverlay=True, extraRelatedTests=7, modifyExtraRelatedTests=True)
def published_failure_61(f):
    publication_failure(f)


@case('candidate selection excludes non-unit runner paths: packages/cli/tests/command.ts', conflictingOverlay=True, conflictPath='packages/cli/tests/command.ts')
def unsupported_runner_62(f):
    operation,result=complete(f)
    assert operation.selected()==[]
    present(operation.directory/"capability-tests.tsv")


@case('candidate selection excludes non-unit runner paths: packages/app/plugins/with-paste-input.ts', conflictingOverlay=True, conflictPath='packages/app/plugins/with-paste-input.ts')
def unsupported_runner_63(f):
    operation,result=complete(f)
    assert operation.selected()==[]
    present(operation.directory/"capability-tests.tsv")


@case('candidate selection excludes non-unit runner paths: packages/app/e2e/support/helpers/stream-smoothness.ts', conflictingOverlay=True, conflictPath='packages/app/e2e/support/helpers/stream-smoothness.ts')
def unsupported_runner_64(f):
    operation,result=complete(f)
    assert operation.selected()==[]
    present(operation.directory/"capability-tests.tsv")


@case('candidate selection excludes Node test runner files and retains related Vitest tests', conflictingOverlay=True, conflictPath='scripts/release-version-utils.mjs')
def node_and_vitest_selection(f):
    files={"scripts/release-version-utils.test.mjs":'import test from "node:test";\n',"scripts/release-version-utils.posix.test.mjs":'import {\n test,\n} from "node:test";\n',"scripts/release-version-utils.commonjs.test.cjs":"const {test}=require('node:test');\n","scripts/release-version-utils.test.ts":'import {test,expect} from "vitest"; test("runner label",()=>expect("node:test").toBeTruthy());\n'}
    f.change("feature/one",files,True)
    operation,result=complete(f)
    assert operation.selected()==["scripts/release-version-utils.test.ts"]


@case('candidate selection retains the app native release version unit include', conflictingOverlay=True, conflictPath='packages/app/native-release-version.ts')
def native_release_unit_include(f):
    f.change("feature/one",{"packages/app/vitest.config.ts":'export default {test:{projects:[{test:{name:"unit",include:["src/**/*.{test,spec}.{ts,tsx}","native-release-version.test.ts"]}}]}};\n'},True)
    complete(f)
    has(f.npmCwdCallLog.read_text(),r"/packages/app\|exec -- vitest run --project unit native-release-version\.test\.ts --bail=1")
    assert len(f.calls("exec -- vitest run "))==1


@case('candidate selection excludes a same-name non-Vitest test asset', conflictingOverlay=True, conflictPath='pkg/source.ts', withoutRelatedTest=True)
def test_assets_not_executed(f):
    f.change("feature/one",{"pkg/source.test.json":'{"fixture":true}\n'},True)
    operation,result=complete(f)
    assert operation.selected()==[]


@case('capability failure reuses completed readiness and PASS invalidates on platform input', conflictingOverlay=True)
def capability_cache_and_readiness(f):
    operation=f.open()
    operation.resolve()
    f.env["PASEO_TEST_CAPABILITY_EXIT"]="23"
    has(operation.resume(1).stderr,r"candidate capability tests failed with exit 23")
    count=f.calls().count("run build:server-deps")
    assert len(f.calls("exec -- vitest run "))==1
    del f.env["PASEO_TEST_CAPABILITY_EXIT"]
    f.env["PASEO_TEST_INTERRUPT_AFTER_CAPABILITY_CHECKS"]="1"
    operation.resume(97)
    assert f.calls().count("run build:server-deps")==count and len(f.calls("exec -- vitest run "))==2
    del f.env["PASEO_TEST_INTERRUPT_AFTER_CAPABILITY_CHECKS"]
    f.env["PASEO_TEST_PLATFORM"]="MINGW64_NT"
    operation.resume()
    assert f.calls().count("run build:server-deps")==count and len(f.calls("exec -- vitest run "))==3


@case('operation status and abort remain available after an overlay source head advances', conflictingOverlay=True)
def paused_operation_controls_survive_head_move(f):
    operation=f.open()
    f.change("feature/one",{"advanced.txt":"source advanced during pause\n"})
    has(f.rebuild({"operationStatus":operation.request}).stdout,r"PASEO_RW_MAIN_OPERATION_ACTIVE=1")
    f.rebuild({"abortOperation":operation.request})
    absent(f.root/".dev/rw-main-operation")


@case('aborting a completed old request cannot remove a newer active operation index', conflictingOverlay=True)
def old_abort_keeps_new_operation(f):
    old,result=complete(f)
    active=Operation(f,f.rebuild(status=6))
    has(f.rebuild({"abortOperation":old.request},1).stderr,r"completed operation cannot be aborted")
    assert f.read(".dev/rw-main-operation").strip()==str(active.request)
    present(active.worktree)


def interrupted_merge(f,event,status,*,committed=False,tamper=False,conflict=False):
    if conflict:
        f.open().resolve()
    f.env[event]="overlay:0"
    f.rebuild(status=status)
    del f.env[event]
    worktree=(f.root/".dev/rw-main-operation").read_text().strip()
    worktree=Path(worktree).parent/"worktree"
    head,tree,count=[git(worktree,*args) for args in [("rev-parse","HEAD"),("write-tree",),("rev-list","--count","HEAD")]]
    if tamper:
        write(worktree,"feature.txt","tampered after automatic merge\n")
        git(worktree,"add","feature.txt")
        has(f.rebuild(status=1).stderr,r"merge intent tree mismatch")
        assert git(worktree,"rev-parse","HEAD")==f.currentMain and git(worktree,"rev-parse","MERGE_HEAD")==f.featureHead
    else:
        final=candidate(f.rebuild())
        assert f.git("rev-parse",final+"^{tree}")==tree
        expected_source(f,final,p1=f.currentMain,p2=f.featureHead)
        if committed:
            assert final==head and f.git("rev-list","--count",final)==count
        absent(f.root/".dev/rw-main-operation")


def corrupt_commit(f,corruption):
    event="PASEO_TEST_INTERRUPT_AFTER_MERGE_COMMIT_BEFORE_RECORD"
    f.env[event]="overlay:0"
    f.rebuild(status=91)
    del f.env[event]
    worktree=Path(f.read(".dev/rw-main-operation").strip()).parent/"worktree"
    head=git(worktree,"rev-parse","HEAD")
    parents=git(worktree,"rev-list","--parents","-n","1",head).split()[1:]
    tree=head+"^{tree}"
    if corruption=="parents": parents[1]=f.git("rev-parse","HEAD")
    else: tree=f.git("rev-parse","HEAD^{tree}")
    replacement=git(worktree,"commit-tree",tree,"-p",parents[0],"-p",parents[1],"-m","corrupt commit")
    git(worktree,"reset","--hard",replacement)
    has(f.rebuild(status=1).stderr,"merge intent parent mismatch" if corruption=="parents" else "merge intent tree mismatch")
    present(worktree)


def archived_conflict(f,event):
    second=f.branch("feature/two",{"shared.txt":"second feature\n"},f.reviewedMain)
    f.manifestPath.write_text(f.manifestPath.read_text()+f"feature/two # Personal branch # reviewed-main:{f.currentMain} # reviewed-head:{second}\n")
    f.env[event]="overlay:0"
    operation=f.open()
    operation.resolve()
    operation.resume(98 if event.endswith("ARCHIVE") else 99)
    first=operation.git("rev-parse","HEAD")
    review=operation.journal("conflict-review-overlay-0.tsv")
    del f.env[event]
    operation.resume(6)
    assert operation.git("rev-parse","HEAD")==first and operation.journal("conflict-review-overlay-0.tsv")==review
    operation.resolve(RESOLUTION+"second feature\n")
    final=candidate(operation.resume())
    assert operation.journal("conflict-review-overlay-0.tsv")==review
    expected_source(f,final,p1=first)
    has(f.npmCallLog.read_text(),r"exec -- vitest run shared\.test\.ts --bail=1")


@case("recovers merge interruption 'PASEO_TEST_INTERRUPT_AFTER_MERGE_COMM…' (tamper=undefined, conflict=undefined)", advanceMain=False, conflictingOverlay=False)
def merge_recovery_71(f):
    interrupted_merge(f,'PASEO_TEST_INTERRUPT_AFTER_MERGE_COMMIT_BEFORE_RECORD',91, committed=True)


@case("recovers merge interruption 'PASEO_TEST_INTERRUPT_AFTER_MERGE_BEFO…' (tamper=undefined, conflict=undefined)", advanceMain=False, conflictingOverlay=False)
def merge_recovery_72(f):
    interrupted_merge(f,'PASEO_TEST_INTERRUPT_AFTER_MERGE_BEFORE_TREE_INTENT',90)


@case("recovers merge interruption 'PASEO_TEST_INTERRUPT_AFTER_MERGE_BEFO…' (tamper=true, conflict=undefined)", advanceMain=False, conflictingOverlay=False)
def merge_recovery_73(f):
    interrupted_merge(f,'PASEO_TEST_INTERRUPT_AFTER_MERGE_BEFORE_TREE_INTENT',90, tamper=True)


@case("recovers merge interruption 'PASEO_TEST_INTERRUPT_AFTER_CONFLICT_C…' (tamper=undefined, conflict=true)", advanceMain=True, conflictingOverlay=True)
def merge_recovery_74(f):
    interrupted_merge(f,'PASEO_TEST_INTERRUPT_AFTER_CONFLICT_COMMIT',93, conflict=True, committed=True)


@case("rebuild rejects a completed clean merge with unexpected 'parents'", advanceMain=False)
def corrupt_merge_75(f):
    corrupt_commit(f,'parents')


@case("rebuild rejects a completed clean merge with unexpected 'tree'", advanceMain=False)
def corrupt_merge_76(f):
    corrupt_commit(f,'tree')


@case('conflict evidence survives PASEO_TEST_INTERRUPT_DURING_CONFLICT_ARCHIVE before a later overlay conflict', conflictingOverlay=True)
def archive_recovery_77(f):
    archived_conflict(f,'PASEO_TEST_INTERRUPT_DURING_CONFLICT_ARCHIVE')


@case('conflict evidence survives PASEO_TEST_INTERRUPT_AFTER_CONFLICT_PROGRESS before a later overlay conflict', conflictingOverlay=True)
def archive_recovery_78(f):
    archived_conflict(f,'PASEO_TEST_INTERRUPT_AFTER_CONFLICT_PROGRESS')


READINESS=["install","config list --json","--version","run format:check","run lint","run build:server-deps","run build --workspace=@getpaseo/expo-two-way-audio","run typecheck --workspace=@getpaseo/app","run build --workspace=@getpaseo/server","run build --workspace=@getpaseo/cli","run typecheck","--version"]


@case("'rebuild runs format and lint before b…'", advanceMain=False)
def readiness_order_79(f):
    f.rebuild(status=0,env={})
    assert f.calls()==READINESS[:12]


@case("'rebuild fails lint before starting an…'", advanceMain=False)
def readiness_order_80(f):
    f.rebuild(status=9,env={'PASEO_TEST_LINT_EXIT': '9'})
    assert f.calls()==READINESS[:5]


@case("'rebuild fails app typecheck before st…'", advanceMain=False)
def readiness_order_81(f):
    f.rebuild(status=7,env={'PASEO_TEST_APP_TYPECHECK_EXIT': '7'})
    assert f.calls()==READINESS[:8]


@case('rebuild reuses readiness checks when a later candidate has the same tree', advanceMain=False)
def trusted_tree_readiness_reused(f):
    has(f.rebuild().stdout,r"PASEO_RW_MAIN_VALIDATION_MODE=full")
    f.npmCallLog.write_text("")
    has(f.rebuild().stdout,r"PASEO_RW_MAIN_VALIDATION_MODE=trusted-tree-reuse")
    lacks(f.npmCallLog.read_text(),r"run build:server|run format:check|run typecheck|run lint")


if __name__=="__main__":
    assert len(CASES)==83, len(CASES)
    if sys.argv[1]=="--list":
        print(json.dumps(list(CASES)))
    else:
        action,configuration=CASES[sys.argv[1]]
        configuration=dict(configuration)
        fresh=configuration.pop("fresh",False)
        with sandbox("paseo-review-contract-") as root:
            action(root if fresh else Fixture(root,**configuration))
